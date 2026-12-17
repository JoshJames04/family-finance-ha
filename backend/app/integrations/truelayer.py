"""UK Open Banking via TrueLayer Data v1. Never accept a caller-supplied API host."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from pydantic import BaseModel

from app.domain.banks import (
    REQUIRED_SCOPES,
    TokenInfo,
    TokenInvalid,
    TokenRejected,
    ValidatorUnavailable,
)
from app.domain.discovery import DiscoveredAccount
from app.domain.sync import FeedItem
from app.integrations.enable_banking import _NoRedirect
from app.integrations.starling import TokenHttpError, UpstreamError
from app.persistence.models import TransactionStatus

AUTH = "https://auth.truelayer.com"
DATA = "https://api.truelayer.com/data/v1/"
REDIRECT = "https://console.truelayer.com/redirect-page"
_REQUIRED = {"balance", "transactions", "offline_access"}


class Institution(BaseModel):
    id: str
    name: str
    products: list[str]


def _request(request: Request) -> Any:
    try:
        with build_opener(_NoRedirect()).open(request, timeout=15) as response:
            raw = response.read(8_388_609)
            if response.status != 200 or len(raw) > 8_388_608:
                raise ValidatorUnavailable("Incomplete bank response")
            return json.loads(raw, parse_float=Decimal)
    except HTTPError as exc:
        if exc.code in (401, 403) or (exc.code == 400 and request.data is not None):
            raise TokenHttpError(401 if exc.code == 400 else exc.code) from None
        delay = exc.headers.get("Retry-After", "")
        retry = float(delay) if re.fullmatch(r"[0-9]{1,7}", delay) else None
        raise UpstreamError(exc.code, retry_after=retry) from None
    except (OSError, HTTPException, UnicodeError, json.JSONDecodeError):
        raise ValidatorUnavailable("TrueLayer is unavailable") from None


def directory(client_id: str | None = None) -> list[Institution]:
    # Offline snapshot is for browsing only. Always re-check the configured
    # application before issuing an authorisation link.
    if client_id is None:
        rows = json.loads(Path(__file__).with_name("uk_banks.json").read_text(encoding="utf-8"))
    else:
        query = urlencode({"country": "uk", "clientId": client_id})
        rows = _request(Request(f"{AUTH}/api/providers?{query}"))
    if not isinstance(rows, list):
        raise ValidatorUnavailable("Invalid bank directory")
    banks: dict[str, Institution] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("country") != "uk":
            continue
        key, name, scopes = row.get("provider_id"), row.get("display_name"), row.get("scopes")
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"ob-[a-z0-9-]{1,100}", key)
            or not isinstance(name, str)
            or not name.strip()
            or not isinstance(scopes, list)
            or not _REQUIRED.issubset(s for s in scopes if isinstance(s, str))
        ):
            continue
        products = [p for p in ("accounts", "cards") if p in scopes]
        if products:
            banks[key] = Institution(id=key, name=name.strip()[:120], products=products)
    return sorted(banks.values(), key=lambda b: b.name.casefold())


def auth_url(client_id: str, bank: str, product: str, state: str) -> str:
    return (
        AUTH
        + "/?"
        + urlencode(
            {
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": REDIRECT,
                "providers": bank,
                "provider_id": bank,
                "state": state,
                "scope": f"{product} balance transactions offline_access",
            }
        )
    )


def _exchange(config: dict[str, str], grant: dict[str, str]) -> dict[str, Any]:
    form = {"client_id": config["client_id"], "client_secret": config["client_secret"], **grant}
    result = _request(Request(AUTH + "/connect/token", data=urlencode(form).encode()))
    if not isinstance(result, dict) or not isinstance(result.get("access_token"), str):
        raise TokenInvalid("Renew bank consent")
    if not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", result["access_token"]):
        raise TokenInvalid("Invalid bank access")
    if "scope" in result:
        allowed = _REQUIRED | {config["product"]}
        if not isinstance(result["scope"], str) or set(result["scope"].split()) - allowed:
            raise TokenRejected("Unexpected bank permissions")
    return result


def credentials(config: dict[str, str], code: str) -> str:
    grant = _exchange(
        config,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
        },
    )
    refresh = grant.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        raise TokenRejected("The bank did not grant ongoing read access")
    return json.dumps({**config, "refresh_token": refresh})


def _money(row: dict[str, Any], field: str, card: bool) -> int:
    value = row.get(field)
    if row.get("currency") != "GBP" or (
        isinstance(value, bool) or not isinstance(value, (int, Decimal))
    ):
        raise ValidatorUnavailable("Expected a GBP amount")
    if not Decimal(value).is_finite() or abs(Decimal(value)) > 10**13:
        raise ValidatorUnavailable("Invalid bank amount")
    pence = value * 100
    if int(pence) != pence:
        raise ValidatorUnavailable("Invalid bank precision")
    return -int(pence) if card else int(pence)


def _timestamp(row: dict[str, Any], field: str) -> datetime:
    try:
        value = datetime.fromisoformat(row[field])
        return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value
    except (KeyError, ValueError, TypeError):
        raise ValidatorUnavailable("Missing bank date") from None


def _hash(*fields: object) -> str:
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


class TrueLayerClient:
    """One read-only connection per sync pass, with one access-token exchange."""

    def __init__(self) -> None:
        self.balance_dates: dict[str, datetime | None] = {}
        self._paths: dict[str, str] = {}
        self._fingerprint = ""
        self._access = ""
        self._product = ""
        self._bank = ""

    def _rows(self, path: str) -> list[dict[str, Any]]:
        response = _request(
            Request(DATA + path, headers={"Authorization": "Bearer " + self._access})
        )
        if (
            not isinstance(response, dict)
            or response.get("next")
            or not isinstance(response.get("results"), list)
            or any(not isinstance(r, dict) for r in response["results"])
        ):
            raise ValidatorUnavailable("Incomplete bank data")
        rows: list[dict[str, Any]] = response["results"]
        return rows

    def validate_token(self, token: str) -> TokenInfo:
        if not self.accounts(token):
            raise TokenRejected("No eligible GBP accounts or cards")
        return TokenInfo(REQUIRED_SCOPES, json.loads(token)["name"])

    def accounts(self, token: str) -> list[DiscoveredAccount]:
        config = json.loads(token)
        product = config["product"]
        if product not in ("accounts", "cards"):
            raise TokenRejected("Unknown product")
        self._fingerprint = ""
        self._access = _exchange(
            config,
            {
                "grant_type": "refresh_token",
                "refresh_token": config["refresh_token"],
            },
        )["access_token"]
        paths: dict[str, str] = {}
        accounts = []
        for row in self._rows(product):
            provider = row.get("provider")
            bank = config["bank"]
            if not isinstance(provider, dict) or provider.get("provider_id") not in (
                bank,
                bank.removeprefix("ob-"),
            ):
                raise TokenRejected("The authorised bank does not match your selection")
            uid = row.get("account_id")
            if (
                not isinstance(uid, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", uid)
                or not row.get("currency")
            ):
                raise ValidatorUnavailable("Missing bank account identity")
            if row["currency"] != "GBP":
                continue
            key = _hash(bank, product, uid)
            if key in paths:
                raise ValidatorUnavailable("Duplicate bank account")
            paths[key] = f"{product}/{uid}"
            label = str(row.get("display_name") or config["name"])[:100]
            accounts.append(DiscoveredAccount(key, f"{label} - {key[:6]}", category_uid=product))
        self._bank = config["bank"]
        self._paths, self._product, self._fingerprint = paths, product, _hash(token)
        return accounts

    def _path(self, token: str, external_uid: str) -> str:
        if self._fingerprint != _hash(token):
            self.accounts(token)
        if external_uid not in self._paths:
            raise TokenRejected("Rediscover after bank access changes")
        return self._paths[external_uid]

    def balance(self, token: str, external_uid: str, category_uid: str | None = None) -> int:
        rows = self._rows(self._path(token, external_uid) + "/balance")
        if len(rows) != 1:
            raise ValidatorUnavailable("Missing bank balance")
        self.balance_dates[external_uid] = (
            _timestamp(rows[0], "update_timestamp")
            if rows[0].get("update_timestamp") is not None
            else None
        )
        return _money(rows[0], "current", self._product == "cards")

    def feed_items(
        self, token: str, external_uid: str, category_uid: str, since: str
    ) -> list[FeedItem]:
        path = self._path(token, external_uid)
        # The ledger already scopes references by internal account and source.
        # Bank account IDs can change on renewal, even for the same ledger.
        route = (self._bank, self._product)
        card = self._product == "cards"
        first = date.fromisoformat(since[:10]) - timedelta(days=3)
        today = datetime.now(UTC).date()
        items: dict[str, FeedItem] = {}
        while first <= today:
            last = min(first + timedelta(days=89), today)
            query = urlencode({"from": first.isoformat(), "to": last.isoformat()})
            occurrences: Counter[str] = Counter()
            for row in self._rows(path + "/transactions?" + query):
                _timestamp(row, "timestamp")
                day = date.fromisoformat(row["timestamp"][:10])
                amount = _money(row, "amount", card)
                payee = str(
                    row.get("merchant_name") or row.get("description") or "Bank transaction"
                )
                ref = row.get("normalised_provider_transaction_id")
                if isinstance(ref, str) and ref:
                    key = _hash(route, ref)
                elif card and row.get("description"):
                    # Cards have request-specific IDs. Count identical purchases
                    # within a complete day so an overlapping read is repeatable.
                    signature = _hash(route, row["timestamp"], amount, row["description"])
                    occurrences[signature] += 1
                    key = _hash(signature, occurrences[signature])
                else:
                    raise ValidatorUnavailable("Missing stable bank reference")
                item = FeedItem(key, day, amount, payee[:200], TransactionStatus.cleared)
                if items.setdefault(key, item) != item:
                    raise ValidatorUnavailable("Conflicting bank references")
            first = last + timedelta(days=1)
        return list(items.values())
