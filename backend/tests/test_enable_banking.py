"""Synthetic UK AIS contract. No bank secrets or external calls."""

import json
from datetime import date
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select

from app.api.schemas import BankConnectIn
from app.api.v1 import banks as routes
from app.core import scheduler
from app.core.settings import Settings
from app.domain import banks, discovery, sync, vault
from app.integrations import enable_banking as eb
from app.integrations.starling import UpstreamError, starling_fetch
from app.persistence.models import (
    Account,
    BankConnection,
    BankProvider,
    ConnStatus,
    MappingStatus,
    MergeCandidate,
    SyncCursor,
    Transaction,
    TransactionSource,
    TransactionStatus,
    VaultEntry,
)


@pytest.fixture(scope="module")
def token():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return json.dumps({"application": str(uuid4()), "session": str(uuid4()), "key": pem.decode()})


@pytest.fixture()
def provider(monkeypatch):
    uid = str(uuid4())
    record = dict(
        entry_reference="ref",
        credit_debit_indicator="DBIT",
        booking_date="2026-03-02",
        status="BOOK",
        creditor={"name": "Shop"},
        transaction_amount={"currency": "GBP", "amount": "1.05"},
    )
    data = {
        "application": {"active": True, "services": ["AIS"]},
        "session": {
            "status": "AUTHORIZED",
            "access": {"valid_until": "2099-01-01T00:00:00Z"},
            "aspsp": {"country": "GB", "name": "Test Bank"},
            "accounts": [uid],
            "accounts_data": [{"identification_hash": "abc", "uid": uid}],
        },
        "details": {"currency": "GBP", "name": "Current"},
        "balances": {
            "balances": [
                {"balance_type": "ITBD", "balance_amount": {"currency": "GBP", "amount": "-2.15"}}
            ]
        },
        "page": {"transactions": [record], "continuation_key": "second/+"},
        "last": {
            "transactions": [
                dict(
                    record,
                    entry_reference="ref2",
                    credit_debit_indicator="CRDT",
                    debtor={"name": "Other"},
                )
            ]
        },
    }

    def get(bearer, path):
        assert len(bearer.split(".")) == 3
        if path == "application":
            return data["application"]
        if path.startswith("sessions/"):
            return data["session"]
        assert path.startswith("accounts/" + data["session"]["accounts"][0] + "/")
        if "/transactions?" in path:
            assert "transaction_status=BOOK" in path
            if "continuation_key" in path:
                assert "second%2F%2B" in path
                return data["last"]
            return data["page"]
        return data[path.split("/")[-1]]

    monkeypatch.setattr(eb, "_get", get)
    return data


def test_connect_refresh_renew_and_disconnect(provider, token, session, household, tmp_path):
    ring = vault.keyring(Settings.load({"FF_DATA_DIR": str(tmp_path)}))

    def wrong_provider(*args):
        pytest.fail("UK credentials reached the Starling validator")

    body = BankConnectIn(provider="enable_banking", token=token)
    out = routes.connect(body, household, session, "test", wrong_provider, ring)
    assert "PRIVATE" not in out.model_dump_json()
    conn = session.get(BankConnection, out.id)
    assert banks.token(session, conn, ring) == token
    provider["balances"]["balances"][0].update(
        balance_type="CLBD", reference_date="2026-03-01", last_committed_transaction="older"
    )
    account = Account(
        household_id=household.id,
        name="Local",
        type="personal",
        opening_date=date(2026, 3, 3),
        opening_balance_pence=12500,
    )
    session.add(account)
    session.flush()
    client = eb.EnableBankingClient()
    (mapping,) = discovery.discover(session, conn, client, token)
    discovery.link(session, mapping, account)
    assert (
        scheduler.sync_tick(
            session, client=object(), token_for=lambda s, c: banks.token(s, c, ring)
        )
        == 1
    )
    assert mapping.balance_pence == -215
    assert mapping.balance_at.date() == date(2026, 3, 1)
    discovery.sync_balances(session, conn, client, token, reconcile_opening=True)
    assert account.opening_balance_pence == 12500
    duplicate = routes.connect(body, household, session, "test", wrong_provider, ring)
    another = session.get(BankConnection, duplicate.id)
    (proposal,) = discovery.discover(session, another, client, token)
    with pytest.raises(discovery.DiscoveryError):
        discovery.link(session, proposal, account)
    banks.disconnect(session, another, ring)
    original = list(session.scalars(select(Transaction).order_by(Transaction.id)))
    assert [(t.amount_pence, t.payee) for t in original] == [(-105, "Shop"), (105, "Other")]
    assert all(t.source == TransactionSource.enable_banking for t in original)
    assert session.scalar(select(SyncCursor)).source == TransactionSource.enable_banking
    uid = str(uuid4())
    provider["session"]["accounts"] = [uid]
    provider["session"]["accounts_data"][0]["uid"] = uid
    renewed = json.dumps(dict(json.loads(token), session=str(uuid4())))
    routes.rotate(
        conn.id,
        BankConnectIn(provider="enable_banking", token=renewed),
        household,
        session,
        "test",
        wrong_provider,
        ring,
    )
    (same,) = discovery.discover(session, conn, client, renewed)
    assert same.id == mapping.id and same.account_id == account.id
    fetch = starling_fetch(client, renewed, same.external_uid, "booked")
    assert sync.sync_account(session, account, TransactionSource.enable_banking, fetch).deduped == 2
    banks.record_api_error(session, conn, 429, "Limited", 3600)
    assert banks.connection_retry_at(session, conn)
    assert scheduler.sync_tick(session, client=object(), token_for=wrong_provider) == 0
    banks.disconnect(session, conn, ring)
    session.commit()
    assert conn.status == ConnStatus.revoked
    assert session.scalar(select(VaultEntry)) is None
    assert session.get(Account, account.id).name == "Local"
    assert list(session.scalars(select(Transaction).order_by(Transaction.id))) == original


def test_import_overlap_remains_in_review(provider, token, session, household):
    client = eb.EnableBankingClient()
    (entry,) = client.accounts(token)
    account = Account(
        household_id=household.id, name="Import", type="personal", opening_date=date(2026, 1, 1)
    )
    session.add(account)
    session.flush()
    session.add(
        Transaction(
            account_id=account.id,
            amount_pence=-105,
            date=date(2026, 3, 2),
            payee="Shop",
            source=TransactionSource.file_import,
            status=TransactionStatus.cleared,
        )
    )
    session.flush()
    fetch = starling_fetch(client, token, entry.external_uid, "booked")
    run = sync.sync_account(session, account, TransactionSource.enable_banking, fetch)
    assert run.merge_candidates == run.inserted == 1
    assert session.scalar(select(MergeCandidate)).incoming["source"] == "enable_banking"
    assert sync.sync_account(session, account, TransactionSource.enable_banking, fetch).deduped == 2


@pytest.mark.parametrize("case", ["write", "expired", "non_uk", "duplicate", "currency", "invalid"])
def test_reject_ineligible_session(provider, token, case):
    if case == "write":
        provider["application"]["services"].append("PIS")
    if case == "expired":
        provider["session"]["access"]["valid_until"] = "2020-01-01T00:00:00Z"
    if case == "non_uk":
        provider["session"]["aspsp"]["country"] = "FI"
    if case == "duplicate":
        provider["session"]["accounts_data"] *= 2
    if case == "currency":
        provider["details"]["currency"] = "EUR"
    if case == "invalid":
        token = "synthetic-invalid"
    with pytest.raises(banks.ConnError) as exc:
        eb.EnableBankingClient().validate_token(token)
    assert token not in str(exc.value)


@pytest.mark.parametrize(
    "case", ["reference", "truncated", "currency", "pending", "loop", "conflict"]
)
def test_incomplete_or_ambiguous_feed_never_returns_partial_page(provider, token, case):
    client = eb.EnableBankingClient()
    (entry,) = client.accounts(token)
    row = provider["last"]["transactions"][0]
    if case == "reference":
        del row["entry_reference"]
    if case == "truncated":
        provider["last"] = {}
    if case == "currency":
        row["transaction_amount"] = {"currency": "USD", "amount": "9"}
    if case == "pending":
        row["status"] = "PDNG"
    if case == "loop":
        provider["last"] = provider["page"]
    if case == "conflict":
        row["entry_reference"] = "ref"
    with pytest.raises(banks.ValidatorUnavailable):
        client.feed_items(token, entry.external_uid, "booked", "2026-03-03")


def test_http_rate_limit_redacted(monkeypatch):
    def fail(*args, **kwargs):
        raise eb.HTTPError("sensitive-url", 429, "sensitive", {"Retry-After": "300"}, None)

    monkeypatch.setattr(eb, "build_opener", lambda *args: type("Fake", (), {"open": fail})())
    with pytest.raises(UpstreamError) as exc:
        eb._get("private", "application")
    assert exc.value.retry_after == 300
    assert str(exc.value) == "HTTP 429"


@pytest.mark.parametrize("old_provider", list(BankProvider))
@pytest.mark.parametrize("reopen", ["rotate", "discover"])
def test_replacement_feed_prevents_automatic_relink(
    old_provider, reopen, session, household, tmp_path
):
    ring = vault.keyring(Settings.load({"FF_DATA_DIR": str(tmp_path)}))
    account = Account(
        household_id=household.id, name="Current", type="personal", opening_date=date(2026, 3, 1)
    )
    session.add(account)
    session.flush()

    def validate(_):
        return banks.TokenInfo(banks.REQUIRED_SCOPES)

    class Client:
        def accounts(self, token):
            return [discovery.DiscoveredAccount(token, token)]

    def attach(provider):
        key = provider.value
        conn = banks.connect(session, household.id, provider, key, validate, ring)
        (mapping,) = discovery.discover(session, conn, Client(), key)
        discovery.link(session, mapping, account)
        return conn, mapping

    old, mapping = attach(old_provider)
    if reopen == "rotate":
        banks.disconnect(session, old, ring)
    else:
        mapping.status = MappingStatus.closed
    _, replacement = attach(next(p for p in BankProvider if p != old_provider))
    if reopen == "rotate":
        banks.rotate(session, old, "new", validate, ring)
    else:
        discovery.discover(session, old, Client(), old_provider.value)
    assert mapping.status == MappingStatus.proposed and mapping.account_id is None
    assert replacement.status == MappingStatus.linked and replacement.account_id == account.id
    with pytest.raises(discovery.DiscoveryError):
        discovery.link(session, mapping, account)
