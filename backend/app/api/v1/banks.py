"""Bank connections (issue #65): connect/rotate/disconnect flows +
status listing. Tokens are write-only input — the response model
has no field capable of carrying them. The token validator is
resolvable from ``app.state`` so the live Starling client (#66)
can replace the stdlib default transparently."""

from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import date, datetime
from functools import partial
from typing import Annotated, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api import schemas
from app.api.audit import emit
from app.api.deps import ActorDep, HouseholdDep, SessionDep, require_admin
from app.api.v1 import uk_banks
from app.domain import appconfig, banks, discovery, settle, vault
from app.domain import sync as sync_domain
from app.domain.banks import (
    ConnError,
    TokenInvalid,
    TokenRejected,
    Validator,
)
from app.domain.discovery import BankClient, DiscoveryError
from app.domain.sync_lock import claim
from app.domain.vault import Keyring
from app.integrations.enable_banking import EnableBankingClient, client_for
from app.integrations.starling import StarlingClient, starling_fetch
from app.persistence.models import (
    Account,
    BankAccountMapping,
    BankConnection,
    BankProvider,
    ConnStatus,
    MappingStatus,
    SyncCursor,
    SyncStatus,
    TransactionSource,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/banking", tags=["banking"])
router.include_router(uk_banks.router)


def _client(request: Request) -> BankClient:
    return getattr(request.app.state, "bank_client",
                   StarlingClient())


def _validator(request: Request) -> Validator:
    return getattr(request.app.state, "token_validator",
                   StarlingClient().validate_token)


def _keyring(request: Request) -> Keyring:
    return vault.keyring(request.app.state.settings)


ValidatorDep = Annotated[Validator, Depends(_validator)]
RingDep = Annotated[Keyring, Depends(_keyring)]
ClientDep = Annotated[BankClient, Depends(_client)]


@router.get("/connections",
            response_model=list[schemas.BankConnectionOut])
def list_connections(
    household: HouseholdDep, session: SessionDep,
) -> list[schemas.BankConnectionOut]:
    rows = session.scalars(select(BankConnection).where(
        BankConnection.household_id == household.id))
    return [schemas.BankConnectionOut.model_validate(c)
            for c in rows]


@router.post("/connections",
             response_model=schemas.BankConnectionOut, status_code=201)
def connect(
    body: schemas.BankConnectIn, household: HouseholdDep,
    session: SessionDep, actor: ActorDep,
    validate: ValidatorDep, ring: RingDep,
) -> schemas.BankConnectionOut:
    # Multiple live links per provider are allowed (e.g. a personal
    # PAT plus a joint-account PAT). A dead row for the same provider
    # is revived instead of minting a duplicate.
    if body.provider == BankProvider.enable_banking.value:
        validate = EnableBankingClient().validate_token
    elif body.token.get_secret_value().lstrip().startswith("{"):
        raise HTTPException(422, "Check the selected provider")
    existing = session.scalar(select(BankConnection).where(
        BankConnection.household_id == household.id,
        BankConnection.provider == BankProvider(body.provider),
        BankConnection.status.in_(
            [ConnStatus.revoked, ConnStatus.pending])))
    ownership = (claim(session, f"connection:{existing.id}")
                 if existing is not None else nullcontext(True))
    with ownership as acquired:
        if not acquired:
            raise HTTPException(409, "sync already running; retry reauthentication later")
        if existing is not None:
            session.refresh(existing)
            if existing.status not in (ConnStatus.revoked, ConnStatus.pending):
                raise HTTPException(409, "connection state changed; retry connection later")
        try:
            c = banks.connect(
                session, household.id, BankProvider(body.provider),
                body.token.get_secret_value(), validate, ring,
                existing=existing, label=body.label)
        except TokenInvalid as e:
            raise HTTPException(401, "token rejected by provider") from e
        except TokenRejected as e:
            raise HTTPException(422, str(e)) from e
        except ConnError as e:
            raise HTTPException(502, f"provider unreachable: {e}") from e
        emit(session, household.id, actor, "bank_connect",
             "bank_connection", c.id)
        session.commit()
        return schemas.BankConnectionOut.model_validate(c)


def _conn(session: Session, household_id: int,
          cid: int) -> BankConnection:
    c = session.get(BankConnection, cid)
    if c is None or c.household_id != household_id:
        raise HTTPException(404, f"connection {cid} not found")
    return c


def _read_token(session: Session, conn: BankConnection, ring: Keyring) -> str:
    if not banks.syncable(conn):
        raise HTTPException(422, "connection is revoked — re-authenticate first")
    retry_at = banks.connection_retry_at(session, conn)
    if retry_at is not None:
        raise HTTPException(429, f"provider rate limited until {retry_at}")
    try:
        return banks.token(session, conn, ring)
    except ConnError as e:
        raise HTTPException(422, str(e)) from e


def _raise_provider_error(session: Session, conn: BankConnection, error: ConnError) -> NoReturn:
    status = getattr(error, "status", 401 if isinstance(error, TokenInvalid) else None)
    banks.record_api_error(session, conn, status, str(error), getattr(error, "retry_after", None))
    session.commit()  # persist provider state even though the request fails
    raise HTTPException(422 if status in (401, 403) else 429 if status == 429 else 502,
                        conn.last_error) from error


@router.post("/connections/{cid}/rotate",
             response_model=schemas.BankConnectionOut)
def rotate(
    cid: int, body: schemas.BankConnectIn, household: HouseholdDep,
    session: SessionDep, actor: ActorDep,
    validate: ValidatorDep, ring: RingDep,
) -> schemas.BankConnectionOut:
    c = _conn(session, household.id, cid)
    with claim(session, f"connection:{c.id}") as acquired:
        if not acquired:
            raise HTTPException(409, "sync already running; retry reauthentication later")
        session.refresh(c)
        try:
            if body.provider != c.provider.value:
                raise HTTPException(422, "Choose the original provider")
            if c.provider == BankProvider.enable_banking:
                validate = EnableBankingClient().validate_token
            elif body.token.get_secret_value().lstrip().startswith("{"):
                raise HTTPException(422, "Check the selected provider")
            banks.rotate(session, c, body.token.get_secret_value(),
                         validate, ring)
        except TokenInvalid as e:
            raise HTTPException(401, "token rejected by provider") from e
        except TokenRejected as e:
            raise HTTPException(422, str(e)) from e
        except ConnError as e:
            raise HTTPException(502, f"provider unreachable: {e}") from e
        emit(session, household.id, actor, "bank_rotate",
             "bank_connection", c.id)
        session.commit()
        return schemas.BankConnectionOut.model_validate(c)


@router.post("/connections/{cid}/disconnect",
             response_model=schemas.BankConnectionOut)
def disconnect(
    cid: int, household: HouseholdDep, session: SessionDep,
    actor: ActorDep, ring: RingDep,
) -> schemas.BankConnectionOut:
    c = _conn(session, household.id, cid)
    with claim(session, f"connection:{c.id}") as acquired:
        if not acquired:
            raise HTTPException(409, "sync already running; retry disconnect later")
        session.refresh(c)
        banks.disconnect(session, c, ring)
        emit(session, household.id, actor, "bank_disconnect",
             "bank_connection", c.id)
        session.commit()
        return schemas.BankConnectionOut.model_validate(c)


@router.post("/connections/{cid}/discover",
             response_model=list[schemas.BankMappingOut])
def discover(
    cid: int, household: HouseholdDep, session: SessionDep,
    actor: ActorDep, ring: RingDep, client: ClientDep,
) -> list[schemas.BankMappingOut]:
    """Re-runnable, idempotent discovery — proposes/renames/closes
    mappings from the provider's account list."""
    c = _conn(session, household.id, cid)
    with claim(session, f"connection:{c.id}") as acquired:
        if not acquired:
            raise HTTPException(409, "sync already running; retry discovery later")
        session.refresh(c)
        token = _read_token(session, c, ring)
        client = client_for(c.provider, client)
        try:
            rows = discovery.discover(session, c, client, token)
        except ConnError as e:
            _raise_provider_error(session, c, e)
        emit(session, household.id, actor, "bank_discover",
             "bank_connection", c.id)
        session.commit()
        return [schemas.BankMappingOut.model_validate(m) for m in rows]


def _mapping(session: Session, household_id: int,
             mid: int) -> BankAccountMapping:
    m = session.get(BankAccountMapping, mid)
    if m is None or m.household_id != household_id:
        raise HTTPException(404, f"mapping {mid} not found")
    return m


@router.get("/mappings",
            response_model=list[schemas.BankMappingOut])
def list_mappings(
    household: HouseholdDep, session: SessionDep,
) -> list[schemas.BankMappingOut]:
    rows = session.scalars(select(BankAccountMapping).where(
        BankAccountMapping.household_id == household.id))
    return [schemas.BankMappingOut.model_validate(m) for m in rows]


@router.post("/mappings/{mid}/link",
             response_model=schemas.BankMappingOut)
def link(
    mid: int, body: schemas.MappingLinkIn, household: HouseholdDep,
    session: SessionDep, actor: ActorDep,
) -> schemas.BankMappingOut:
    """Confirm a proposal — link an existing internal account or
    mint one when create_account is set."""
    m = _mapping(session, household.id, mid)
    if body.create_account:
        from datetime import date
        acct_type = body.account_type or "personal"
        if acct_type not in ("personal", "joint"):
            raise HTTPException(
                422, "account_type must be personal or joint")
        provider = _conn(session, household.id, m.connection_id).provider
        opening = (m.balance_pence or 0) if provider == BankProvider.starling else 0
        acct = Account(household_id=household.id,
                       name=m.external_label, type=acct_type,
                       opening_balance_pence=opening,
                       opening_date=date.today())
        session.add(acct)
        session.flush()
    else:
        if body.account_id is None:
            raise HTTPException(
                422, "account_id or create_account required")
        found = session.get(Account, body.account_id)
        if found is None or found.household_id != household.id:
            raise HTTPException(404, "account not found")
        acct = found
    try:
        discovery.link(session, m, acct)
    except DiscoveryError as e:
        raise HTTPException(422, str(e)) from e
    emit(session, household.id, actor, "bank_mapping_link",
         "bank_account_mapping", m.id)
    return schemas.BankMappingOut.model_validate(m)


@router.post("/mappings/{mid}/ignore",
             response_model=schemas.BankMappingOut)
def ignore(
    mid: int, household: HouseholdDep, session: SessionDep,
    actor: ActorDep,
) -> schemas.BankMappingOut:
    m = _mapping(session, household.id, mid)
    try:
        discovery.ignore(session, m)
    except DiscoveryError as e:
        raise HTTPException(422, str(e)) from e
    emit(session, household.id, actor, "bank_mapping_ignore",
         "bank_account_mapping", m.id)
    return schemas.BankMappingOut.model_validate(m)


@router.post("/mappings/{mid}/unignore",
             response_model=schemas.BankMappingOut)
def unignore(
    mid: int, household: HouseholdDep, session: SessionDep,
    actor: ActorDep,
) -> schemas.BankMappingOut:
    """Return an ignored mapping to proposed so it can be linked —
    reversible counterpart to ignore (issue #316)."""
    m = _mapping(session, household.id, mid)
    try:
        discovery.unignore(session, m)
    except DiscoveryError as e:
        raise HTTPException(422, str(e)) from e
    emit(session, household.id, actor, "bank_mapping_unignore",
         "bank_account_mapping", m.id)
    return schemas.BankMappingOut.model_validate(m)


@router.post("/connections/{cid}/sync-balances")
def sync_balances(
    cid: int, household: HouseholdDep, session: SessionDep,
    actor: ActorDep, ring: RingDep, client: ClientDep,
) -> dict[str, int]:
    """Point-in-time balance refresh on linked mappings — never
    writes to the ledger."""
    c = _conn(session, household.id, cid)
    with claim(session, f"connection:{c.id}") as acquired:
        if not acquired:
            raise HTTPException(409, "sync already running; retry balance refresh later")
        session.refresh(c)
        token = _read_token(session, c, ring)
        client = client_for(c.provider, client)
        try:
            n = discovery.sync_balances(session, c, client, token)
        except ConnError as e:
            _raise_provider_error(session, c, e)
        emit(session, household.id, actor, "bank_balance_sync",
             "bank_connection", c.id)
        session.commit()
        return {"synced": n}


def _require_queue_worker(request: Request, *, retry_at: datetime | None = None) -> None:
    settings = request.app.state.settings
    if not bool(getattr(request.app.state, "scheduler_enabled",
                        settings.scheduler_tick_seconds > 0)):
        if retry_at is not None:
            raise HTTPException(
                409, "automatic sync is disabled; refresh was not queued. "
                f"Retry after {retry_at.isoformat()}")
        raise HTTPException(
            409, "sync already running; automatic sync is disabled, "
            "so retry after the active sync finishes")


@router.post("/connections/{cid}/sync")
def sync_transactions(
    cid: int, household: HouseholdDep, session: SessionDep,
    actor: ActorDep, ring: RingDep, client: ClientDep, request: Request,
    historical_since: date | None = None,
) -> dict[str, object]:
    """Refresh linked feeds, queueing a request when another trigger owns them."""
    if historical_since is not None:
        require_admin(request, session)
        if historical_since > date.today():
            raise HTTPException(422, "historical_since must not be in the future")
    c = _conn(session, household.id, cid)
    with claim(session, f"connection:{c.id}") as acquired:
        if acquired:
            session.refresh(c)
            result = _sync_transactions(cid, household, session, actor, ring, client,
                                        request, historical_since)
            session.commit()
            return result
        if not banks.syncable(c):
            raise HTTPException(422, "connection is revoked — re-authenticate first")
        if historical_since is not None:
            raise HTTPException(409, "sync already running; retry historical refresh later")
        _require_queue_worker(request)
        results = []
        for mapping in session.scalars(select(BankAccountMapping).where(
                BankAccountMapping.connection_id == c.id,
                BankAccountMapping.status == MappingStatus.linked,
                BankAccountMapping.account_id.is_not(None))):
            assert mapping.account_id is not None
            cursor = sync_domain.cursor_for(session, mapping.account_id,
                                            TransactionSource(c.provider.value))
            cursor.refresh_requested = True
            results.append({"mapping_id": mapping.id, "status": "queued",
                            "inserted": 0, "deduped": 0, "merge_candidates": 0,
                            "error": None})
        session.commit()
        return {"runs": results, "balances_refreshed": 0,
                "auto_matched": 0, "review_queued": 0}


def _sync_transactions(
    cid: int, household: HouseholdDep, session: SessionDep,
    actor: ActorDep, ring: RingDep, client: ClientDep, request: Request,
    historical_since: date | None = None,
) -> dict[str, object]:
    """Manual refresh — runs the incremental feed sync for every
    linked mapping. A revoked connection 422s (re-auth first);
    rate-limit/network failures surface per-account, resumable."""
    c = _conn(session, household.id, cid)
    if not banks.syncable(c):
        raise HTTPException(
            422, "connection is revoked — re-authenticate first")
    blocked = session.scalar(select(SyncCursor).join(
        BankAccountMapping, BankAccountMapping.account_id == SyncCursor.account_id
    ).where(
        BankAccountMapping.connection_id == c.id,
        BankAccountMapping.status == MappingStatus.linked,
        SyncCursor.source == TransactionSource(c.provider.value),
        SyncCursor.retry_at > datetime.now()).limit(1))
    provider_retry = banks.connection_retry_at(session, c)
    retry_at = provider_retry or (blocked.retry_at if blocked else None)
    if historical_since is not None and retry_at is not None:
        raise HTTPException(
            409, f"historical refresh was not queued; retry with historical_since "
            f"after {retry_at}")
    if retry_at is not None:
        _require_queue_worker(request, retry_at=retry_at)
    try:
        token = banks.token(session, c, ring)
        client = client_for(c.provider, client)
    except ConnError as e:
        raise HTTPException(422, str(e)) from e
    # Reconcile provider state first — account renames/closures and
    # live balances at the bank propagate on every sync, not just
    # manual rediscovery (issue #316).
    # A connection-wide refresh would still call the provider for
    # mappings whose feeds are backing off. Leave those phases until
    # the window lifts; eligible sibling feeds can still run below.
    refreshed = 0
    denied_spaces: set[str] = set()
    metadata_ready = blocked is None and provider_retry is None
    if metadata_ready:
        try:
            discovery.discover(session, c, client, token)
            refreshed = discovery.sync_balances(
                session, c, client, token, reconcile_opening=False)
            denied_spaces = discovery.unavailable_spaces(client)
            if denied_spaces:
                interval = appconfig.effective_sync_interval_minutes(
                    session, request.app.state.settings)[0]
                discovery.defer_unavailable_spaces(session, c, denied_spaces, interval * 60)
        except ConnError as e:
            _raise_provider_error(session, c, e)
    mappings = session.scalars(
        select(BankAccountMapping).where(
            BankAccountMapping.connection_id == c.id,
            BankAccountMapping.status == MappingStatus.linked,
            BankAccountMapping.account_id.is_not(None),
            BankAccountMapping.external_category_uid != "")
    ).all()
    results: list[dict[str, object]] = []
    completed_accounts: set[int] = set()
    for m in mappings:
        if not banks.syncable(c):
            break
        if m.external_kind == "space" and m.external_uid in denied_spaces:
            continue
        acct = session.get(Account, m.account_id)
        if acct is None:
            continue
        provider_retry = banks.connection_retry_at(session, c)
        if provider_retry is not None:
            cursor = sync_domain.cursor_for(session, acct.id, TransactionSource(c.provider.value))
            cursor.retry_at = (max(cursor.retry_at, provider_retry)
                               if cursor.retry_at else provider_retry)
        # issue #70: a refresh during an active backoff window is
        # queued on the cursor, not bypassed — the scheduler drains
        # it once the window lifts.
        if sync_domain.request_refresh(
                session, acct.id, TransactionSource(c.provider.value)):
            cursor = sync_domain.cursor_for(
                session, acct.id, TransactionSource(c.provider.value))
            _require_queue_worker(request, retry_at=cursor.retry_at)
            results.append({"mapping_id": m.id, "status": "queued",
                            "inserted": 0, "deduped": 0,
                            "merge_candidates": 0,
                            "error": f"backoff until {cursor.retry_at}"})
            continue
        try:
            run = sync_domain.sync_account(
                session, acct, TransactionSource(c.provider.value),
                starling_fetch(client, token, m.external_uid,
                               str(m.external_category_uid),
                               historical_since=historical_since,
                               on_error=partial(banks.record_api_error, session, c)))
        except sync_domain.SyncBusy:
            if historical_since is not None:
                raise HTTPException(
                    409, "sync already running; retry historical refresh later") from None
            _require_queue_worker(request)
            sync_domain.cursor_for(session, acct.id,
                                   TransactionSource(c.provider.value)).refresh_requested = True
            session.commit()
            results.append({"mapping_id": m.id, "status": "queued", "inserted": 0,
                            "deduped": 0, "merge_candidates": 0, "error": None})
            continue
        if run.status == SyncStatus.completed:
            completed_accounts.add(acct.id)
        results.append({"mapping_id": m.id,
                        "status": run.status.value,
                        "inserted": run.inserted,
                        "deduped": run.deduped,
                        "merge_candidates": run.merge_candidates,
                        "error": run.error})
    if (metadata_ready and completed_accounts and banks.syncable(c)
            and banks.connection_retry_at(session, c) is None):
        try:
            interval = appconfig.effective_sync_interval_minutes(
                session, request.app.state.settings)[0]
            discovery.reconcile_synced_balances(
                session, c, client, token, completed_accounts, interval_seconds=interval * 60)
            denied_spaces |= discovery.unavailable_spaces(client)
        except ConnError as exc:
            banks.record_api_error(
                session, c, getattr(exc, "status", 401 if isinstance(exc, TokenInvalid) else None),
                str(exc), getattr(exc, "retry_after", None))
            metadata_ready = False
    if (metadata_ready and not denied_spaces
            and all(r["status"] == "completed" for r in results)):
        c.status = ConnStatus.connected
        c.last_error = None
    # Post-ingest settlement (issue #429): the manual Sync button
    # reconciles the same way scheduled/webhook syncs do — pairs
    # transfers, links refunds, matches expected movements. A
    # settlement fault must not fail the request or roll back the
    # ingested feed rows.
    auto_matched = review_queued = 0
    try:
        settled = settle.post_sync(session, household.id)
        auto_matched, review_queued = settled.matched, settled.queued
    except Exception:
        log.exception("post-sync settlement failed for household %d",
                      household.id)
    emit(session, household.id, actor, "bank_sync",
         "bank_connection", c.id)
    return {"runs": results, "balances_refreshed": refreshed,
            "auto_matched": auto_matched,
            "review_queued": review_queued}
