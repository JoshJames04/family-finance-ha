"""Synthetic contract for the UK directory, bank consent, account and card feeds."""

from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.api.v1 import uk_banks as routes
from app.core import scheduler
from app.core.settings import Settings
from app.domain import banks, discovery, vault
from app.integrations import truelayer as tl
from app.persistence.models import (
    Account,
    BankAccountMapping,
    BankConnection,
    Transaction,
    TransactionSource,
)


def test_uk_directory_and_scopes_for_each_product():
    directory = tl.directory()
    assert len(directory) == len({b.id for b in directory}) >= 34
    assert next(b.products for b in directory if b.id == "ob-amex") == ["cards"]
    for bank in directory:
        for product in bank.products:
            url = urlsplit(tl.auth_url("client", bank.id, product, "test"))
            assert url.netloc == "auth.truelayer.com" and url.scheme == "https"
            params = parse_qs(url.query)
            assert params["provider_id"] == params["providers"] == [bank.id]
            assert set(params["scope"][0].split()) == {
                product,
                "balance",
                "transactions",
                "offline_access",
            }
            assert params["redirect_uri"] == [tl.REDIRECT]


@pytest.fixture
def provider(monkeypatch):
    data = {
        "account": {
            "account_id": "abc",
            "provider": {"provider_id": "ob-monzo"},
            "display_name": "Test",
            "currency": "GBP",
        },
        "transactions": [
            {
                "normalised_provider_transaction_id": "stable",
                "transaction_id": "changing",
                "timestamp": date.today().isoformat(),
                "currency": "GBP",
                "amount": Decimal("-2.52"),
                "description": "Shop",
            }
        ],
        "grant": {"access_token": "test-access", "refresh_token": "test-refresh"},
        "requests": [],
    }

    def request(req):
        data["requests"].append(req.full_url)
        if req.full_url.startswith(tl.AUTH + "/api/providers?"):
            assert parse_qs(urlsplit(req.full_url).query)["clientId"] == ["sample"]
            scopes = ["balance", "transactions", "accounts", "cards", "offline_access"]
            row = dict(country="uk", display_name="Monzo", provider_id="ob-monzo", scopes=scopes)
            return [
                row,
                dict(row, country="de"),
                dict(row, provider_id="mock"),
                dict(row, scopes=["accounts"], provider_id="ob-insufficient"),
            ]
        if req.full_url == tl.AUTH + "/connect/token":
            form = parse_qs(req.data.decode())
            assert form["client_secret"] == ["test-secret"]
            if "code" in form:
                assert form["code"] == ["sample-code"]
                assert form["redirect_uri"] == [tl.REDIRECT]
            else:
                assert form["refresh_token"] == ["test-refresh"]
            return data["grant"]
        assert req.full_url.startswith(tl.DATA)
        assert req.headers["Authorization"] == "Bearer test-access"
        if "/transactions?" in req.full_url:
            assert set(parse_qs(urlsplit(req.full_url).query)) == {"from", "to"}
            return {"results": data["transactions"]}
        if req.full_url.endswith("/balance"):
            return {
                "results": [
                    dict(
                        current=Decimal("22.11"),
                        currency="GBP",
                        **(
                            {"update_timestamp": "2026-04-01T12:00:00Z"}
                            if "/cards/" in req.full_url
                            else {}
                        ),
                    )
                ]
            }
        return {"results": [data["account"]]}

    monkeypatch.setattr(tl, "_request", request)
    return data


@pytest.fixture
def ring(provider, session, household, tmp_path):
    keys = vault.keyring(Settings.load({"FF_DATA_DIR": str(tmp_path)}))
    assert not routes.directory(session, household, keys).configured
    config = routes.Setup(client_id="sample", client_secret="test-secret")
    result = routes.setup(config, household, session, keys, "test")
    assert result.verified and [b.id for b in result.institutions] == ["ob-monzo"]
    assert "ob-amex" in {b.id for b in result.statement_only}
    assert "ob-monzo" not in {b.id for b in result.statement_only}
    return keys


def begin(household, session, ring, product="accounts", cid=None):
    choice = routes.Selection(bank="ob-monzo", product=product, connection_id=cid)
    link = routes.start(choice, household, session, ring, None)
    state = parse_qs(urlsplit(link.url).query)["state"][0]
    assert "test-secret" not in link.url
    return routes.ConsentReturn(
        state=state, redirect=f"{tl.REDIRECT}?code=sample-code&state={state}"
    )


@pytest.mark.parametrize("product", ["accounts", "cards"])
def test_connect_sync_renew_disconnect(product, household, session, ring, provider):
    consent = begin(household, session, ring, product)
    card = product == "cards"
    if card:
        item = provider["transactions"][0]
        item.pop("normalised_provider_transaction_id")
        item["amount"] = Decimal("2.52")
        provider["transactions"].append(dict(item, amount=-1, description="Refund"))
    out = routes.finish(consent, household, session, ring, None, "test")
    assert out.bank_route == "ob-monzo/" + product
    assert out.label == "Monzo"
    assert all(
        s not in out.model_dump_json() for s in ("test-secret", "test-access", "test-refresh")
    )
    with pytest.raises(HTTPException):
        routes.finish(consent, household, session, ring, None, "test")
    conn = session.get(BankConnection, out.id)
    token = banks.token(session, conn, ring)
    client = tl.TrueLayerClient()
    (mapping,) = discovery.discover(session, conn, client, token)
    acct = Account(
        household_id=household.id,
        name="Local",
        type="personal",
        opening_date=date.today(),
        opening_balance_pence=123,
    )
    session.add(acct)
    session.flush()
    discovery.link(session, mapping, acct)
    assert (
        scheduler.sync_tick(
            session, client=object(), token_for=lambda s, c: banks.token(s, c, ring)
        )
        == 1
    )
    assert mapping.balance_pence == (-2211 if card else 2211)
    assert (mapping.balance_at is None) == (not card)
    rows = list(session.scalars(select(Transaction).order_by(Transaction.id)))
    assert [t.amount_pence for t in rows] == ([-252, 100] if card else [-252])
    assert all(t.source == TransactionSource.truelayer for t in rows)
    provider["transactions"][0]["transaction_id"] = "different"
    again = client.feed_items(token, mapping.external_uid, product, date.today().isoformat())
    assert [t.external_ref for t in rows] == [t.external_ref for t in again]
    if card:
        provider["transactions"].append(dict(provider["transactions"][0]))
        repeated = client.feed_items(token, mapping.external_uid, product, date.today().isoformat())
        assert len({i.external_ref for i in repeated}) == 3
    with pytest.raises(HTTPException):
        begin(household, session, ring, "accounts" if card else "cards", conn.id)
    banks.disconnect(session, conn, ring)
    with pytest.raises(banks.ConnError):
        banks.token(session, conn, ring)
    renew = begin(household, session, ring, product, conn.id)
    provider["account"]["account_id"] = "changed-by-bank"
    provider["transactions"] = provider["transactions"][: len(rows)]
    assert routes.finish(renew, household, session, ring, None, "test").id == out.id
    token = banks.token(session, conn, ring)
    discovery.discover(session, conn, client, token)
    replacement = session.scalar(
        select(BankAccountMapping).where(
            BankAccountMapping.connection_id == conn.id, BankAccountMapping.id != mapping.id
        )
    )
    assert replacement.external_uid != mapping.external_uid
    discovery.link(session, replacement, acct)
    imported = client.feed_items(token, replacement.external_uid, product, date.today().isoformat())
    assert [t.external_ref for t in imported] == [t.external_ref for t in rows]
    from app.domain.sync import sync_account
    from app.integrations.starling import starling_fetch

    run = sync_account(
        session,
        acct,
        TransactionSource.truelayer,
        starling_fetch(client, token, replacement.external_uid, product),
    )
    assert run.inserted == 0 and run.deduped == len(rows)


@pytest.mark.parametrize(
    "failure",
    [
        "expired",
        "revoked",
        "wrong-bank",
        "wrong-state",
        "spoof",
        "scope",
        "replayed",
        "disallowed",
        "duplicate",
        "missing-refresh",
        "cancelled",
    ],
)
def test_no_unsafe_consent(failure, household, session, ring, provider, monkeypatch):
    consent = begin(household, session, ring)
    url = consent.redirect.get_secret_value()
    if failure == "expired":
        monkeypatch.setattr(routes.time, "time", lambda: 9999999999)
    elif failure == "revoked":
        routes.setup(
            routes.Setup(client_id="sample", client_secret="new"), household, session, ring, "x"
        )
    elif failure == "wrong-bank":
        provider["account"]["provider"]["provider_id"] = "ob-barclays"
    elif failure == "wrong-state":
        url += "z"
    elif failure == "spoof":
        url = url.replace("console.truelayer.com", "console.truelayer.com.invalid")
    elif failure == "scope":
        provider["grant"]["scope"] = "payments"
    elif failure == "replayed":
        begin(household, session, ring)
    elif failure == "disallowed":
        with pytest.raises(HTTPException):
            routes.start(
                routes.Selection(bank="ob-unlisted", product="accounts"),
                household,
                session,
                ring,
                None,
            )
        return
    elif failure == "duplicate":
        url += "&code=another"
    elif failure == "missing-refresh":
        del provider["grant"]["refresh_token"]
    else:
        url += "&error=access_denied"
    with pytest.raises(HTTPException):
        routes.finish(
            routes.ConsentReturn(state=consent.state, redirect=url),
            household,
            session,
            ring,
            None,
            "test",
        )
    assert session.scalar(select(BankConnection)) is None


@pytest.mark.parametrize(
    "bad",
    [
        {"amount": Decimal("1.001")},
        {"currency": "EUR"},
        {"normalised_provider_transaction_id": None},
    ],
)
def test_feed_fails_closed(bad, household, session, ring, provider):
    consent = begin(household, session, ring)
    out = routes.finish(consent, household, session, ring, None, "test")
    token = banks.token(session, session.get(BankConnection, out.id), ring)
    client = tl.TrueLayerClient()
    (account,) = client.accounts(token)
    provider["transactions"].append({**provider["transactions"][0], **bad})
    with pytest.raises(banks.ValidatorUnavailable):
        client.feed_items(token, account.external_uid, "accounts", date.today().isoformat())


def test_admin_only_and_no_sensitive_validation_errors(tmp_path, provider):
    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app(Settings.load({"FF_DATA_DIR": str(tmp_path), "FF_ADMIN_TOKEN": "test-admin"}))
    with TestClient(app) as client:
        hid = client.post("/api/v1/households", json={"name": "H"}).json()["id"]
        headers = {"X-Household-Id": str(hid)}
        root = "/api/v1/banking/uk/"
        response = client.get(root + "banks", headers=headers)
        assert response.status_code == 200 and not response.json()["configured"]
        data = {"client_id": "sample", "client_secret": "test-secret"}
        for action in ("setup", "start", "finish"):
            assert client.post(root + action, json=data, headers=headers).status_code in (401, 403)
        headers["X-Admin-Token"] = "test-admin"
        saved = client.post(root + "setup", json=data, headers=headers)
        assert saved.status_code == 200 and "test-secret" not in saved.text
        invalid = client.post(root + "finish", json={"redirect": "do-not-return"}, headers=headers)
        assert invalid.status_code == 422 and "do-not-return" not in invalid.text
        link = client.post(
            root + "start", json={"bank": "ob-monzo", "product": "accounts"}, headers=headers
        )
        state = parse_qs(urlsplit(link.json()["url"]).query)["state"][0]
        result = client.post(
            root + "finish",
            json={"state": state, "redirect": f"{tl.REDIRECT}?code=sample-code&state={state}"},
            headers=headers,
        )
        assert result.status_code == 200 and result.json()["label"] == "Monzo"
        assert all(s not in result.text for s in ("sample-code", "test-secret", "test-access"))
