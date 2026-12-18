"""Bank selection and single-use, admin-bound UK Open Banking consent."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from contextlib import nullcontext
from typing import Annotated, Literal
from urllib.parse import parse_qs

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.audit import emit
from app.api.deps import ActorDep, HouseholdDep, ProfileDep, SessionDep, require_admin
from app.api.schemas import BankConnectionOut
from app.domain import banks, vault
from app.domain.sync_lock import claim
from app.integrations import truelayer as tl
from app.persistence.models import BankConnection, BankProvider, VaultEntry

router = APIRouter(prefix="/uk")
_APP = "truelayer:app"


class Directory(BaseModel):
    configured: bool
    verified: bool
    institutions: list[tl.Institution]
    statement_only: list[tl.Institution] = Field(default_factory=list)

    @classmethod
    def verified_banks(cls, available: list[tl.Institution]) -> Directory:
        enabled = {bank.id for bank in available}
        return cls(
            configured=True,
            verified=True,
            institutions=available,
            statement_only=[bank for bank in tl.directory() if bank.id not in enabled],
        )


class Setup(BaseModel):
    client_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,150}$")
    client_secret: SecretStr = Field(min_length=1, max_length=512)


class Selection(BaseModel):
    bank: str = Field(pattern=r"^ob-[a-z0-9-]{1,100}$")
    product: Literal["accounts", "cards"]
    connection_id: int | None = None


class ConsentLink(BaseModel):
    url: str


class ConsentReturn(BaseModel):
    redirect: SecretStr = Field(max_length=8192)
    state: str = Field(pattern=r"^[a-zA-Z0-9_-]{43}$")


def _ring(request: Request) -> vault.Keyring:
    return vault.keyring(request.app.state.settings)


Ring = Annotated[vault.Keyring, Depends(_ring)]


def _entry(session: Session, hid: int, ref: str) -> VaultEntry | None:
    return session.scalar(
        select(VaultEntry).where(VaultEntry.household_id == hid, VaultEntry.ref == ref)
    )


def _read(session: Session, hid: int, ref: str, ring: vault.Keyring) -> dict[str, str]:
    try:
        data: dict[str, str] = json.loads(vault.retrieve(session, hid, ref, ring))
        return data
    except (vault.VaultError, InvalidTag, ValueError):
        raise HTTPException(409, "Restart bank setup") from None


@router.get("/banks")
def directory(session: SessionDep, household: HouseholdDep, ring: Ring) -> Directory:
    configured = _entry(session, household.id, _APP) is not None
    if configured:
        try:
            config = _read(session, household.id, _APP, ring)
            return Directory.verified_banks(tl.directory(config["client_id"]))
        except (banks.ConnError, HTTPException):
            pass
    return Directory(configured=configured, verified=False, institutions=tl.directory())


@router.post("/setup", dependencies=[Depends(require_admin)])
def setup(
    body: Setup, household: HouseholdDep, session: SessionDep, ring: Ring, actor: ActorDep
) -> Directory:
    try:
        available = tl.directory(body.client_id)
    except banks.ConnError:
        raise HTTPException(
            502, "Could not check TrueLayer access. Check your client ID."
        ) from None
    if not available:
        raise HTTPException(422, "No supported UK banks enabled for this TrueLayer client")
    config = {
        "client_id": body.client_id,
        "client_secret": body.client_secret.get_secret_value(),
        "generation": secrets.token_hex(16),
    }
    vault.store(session, household.id, _APP, json.dumps(config).encode(), ring)
    emit(session, household.id, actor, "bank_directory_setup", "household", household.id)
    session.commit()
    return Directory.verified_banks(available)


def _renew(session: Session, hid: int, choice: Selection) -> BankConnection | None:
    if choice.connection_id is None:
        return None
    conn = session.get(BankConnection, choice.connection_id)
    if (
        conn is None
        or conn.household_id != hid
        or conn.provider != BankProvider.truelayer
        or conn.bank_route != f"{choice.bank}/{choice.product}"
    ):
        raise HTTPException(422, "Renew the original bank and product")
    return conn


def _pending(profile_id: int | None) -> str:
    return f"truelayer:pending:{profile_id or 'admin'}"


@router.post("/start", dependencies=[Depends(require_admin)])
def start(
    body: Selection, household: HouseholdDep, session: SessionDep, ring: Ring, profile: ProfileDep
) -> ConsentLink:
    hid = household.id
    config = _read(session, hid, _APP, ring)
    conn = _renew(session, hid, body)
    try:
        available = tl.directory(config["client_id"])
    except banks.ConnError:
        raise HTTPException(502, "Could not check UK bank availability") from None
    bank = next((b for b in available if b.id == body.bank and body.product in b.products), None)
    if bank is None:
        raise HTTPException(422, "This bank or product is unavailable. Try importing a statement.")
    state = secrets.token_urlsafe(32)
    ref = _pending(profile.id if profile else None)
    flow = {
        "bank": bank.id,
        "product": body.product,
        "name": bank.name,
        "generation": config["generation"],
        "digest": hashlib.sha256(state.encode()).hexdigest(),
        "expires": str(int(time.time()) + 600),
        "renew": str(body.connection_id or ""),
        "version": str(conn.updated_at) if conn else "",
    }
    with claim(session, f"{hid}:{ref}") as locked:
        if not locked:
            raise HTTPException(409, "Consent in progress")
        vault.store(session, hid, ref, json.dumps(flow).encode(), ring)
        session.commit()
    return ConsentLink(url=tl.auth_url(config["client_id"], bank.id, body.product, state))


def _code(body: ConsentReturn) -> str:
    url = body.redirect.get_secret_value().strip()
    if not url.startswith(tl.REDIRECT + "?") or "#" in url:
        raise HTTPException(422, "Paste the full TrueLayer return address")
    query = parse_qs(url.split("?", 1)[1], keep_blank_values=True)
    codes = query.get("code", [])
    if (
        "error" in query
        or query.get("state") != [body.state]
        or len(codes) != 1
        or not codes[0].strip()
    ):
        raise HTTPException(422, "Bank consent cancelled or return address does not match")
    return codes[0]


@router.post("/finish", dependencies=[Depends(require_admin)])
def finish(
    body: ConsentReturn,
    household: HouseholdDep,
    session: SessionDep,
    ring: Ring,
    profile: ProfileDep,
    actor: ActorDep,
) -> BankConnectionOut:
    hid = household.id
    ref = _pending(profile.id if profile else None)
    code = _code(body)
    with claim(session, f"{hid}:{ref}") as locked:
        if not locked:
            raise HTTPException(409, "Consent in progress")
        pending = _entry(session, hid, ref)
        if pending is None:
            raise HTTPException(409, "Restart bank consent")
        flow = _read(session, hid, ref, ring)
        config = _read(session, hid, _APP, ring)
        if (
            not secrets.compare_digest(
                flow["digest"], hashlib.sha256(body.state.encode()).hexdigest()
            )
            or config["generation"] != flow["generation"]
            or int(flow["expires"]) <= time.time()
        ):
            raise HTTPException(409, "Expired or superseded consent. Start again.")
        vault.delete(session, pending)
        session.commit()
    choice = Selection.model_validate(
        {"bank": flow["bank"], "product": flow["product"], "connection_id": flow["renew"] or None}
    )
    lock = (
        claim(session, f"connection:{choice.connection_id}")
        if choice.connection_id is not None
        else nullcontext(True)
    )
    with lock as acquired:
        if not acquired:
            raise HTTPException(409, "Sync in progress. Restart consent after sync.")
        existing = _renew(session, hid, choice)
        if existing and str(existing.updated_at) != flow["version"]:
            raise HTTPException(409, "Connection changed. Start again.")
        config.update(bank=choice.bank, name=flow["name"], product=choice.product)
        try:
            token = tl.credentials(config, code)
            conn = banks.connect(
                session,
                hid,
                BankProvider.truelayer,
                token,
                tl.TrueLayerClient().validate_token,
                ring,
                existing=existing,
            )
        except banks.TokenRejected as exc:
            raise HTTPException(422, str(exc)) from None
        except banks.ConnError:
            raise HTTPException(
                422, "Bank access failed. Check setup and restart consent."
            ) from None
        conn.bank_route = f"{choice.bank}/{choice.product}"
        emit(
            session,
            hid,
            actor,
            "bank_rotate" if existing else "bank_connect",
            "bank_connection",
            conn.id,
        )
        session.commit()
        return BankConnectionOut.model_validate(conn)
