"""Read-only UK Enable Banking AIS adapter. Consent is granted outside the add-on."""

from __future__ import annotations

import hashlib
import json
import re
import time
from base64 import urlsafe_b64encode
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.domain.banks import (
    REQUIRED_SCOPES,
    ConnError,
    TokenInfo,
    TokenInvalid,
    TokenRejected,
    ValidatorUnavailable,
)
from app.domain.discovery import BankClient, DiscoveredAccount
from app.domain.sync import FeedItem
from app.integrations.starling import TokenHttpError, UpstreamError
from app.persistence.models import BankProvider, TransactionStatus


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _encode(data: bytes) -> str:
    return urlsafe_b64encode(data).decode().rstrip("=")


def _credentials(token: str) -> tuple[str, str]:
    try:
        if len(token) > 16384:
            raise ValueError
        data = json.loads(token)
        app_id = str(UUID(data["application"]))
        session_id = str(UUID(data["session"]))
        key = serialization.load_pem_private_key(data["key"].encode(), password=None)
        if not isinstance(key, rsa.RSAPrivateKey) or not 2048 <= key.key_size <= 4096:
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError, UnsupportedAlgorithm, RecursionError):
        raise TokenRejected("Check the application ID, session ID and RSA key") from None
    now = int(time.time())
    header = {"typ": "JWT", "alg": "RS256", "kid": app_id}
    claims = {
        "iss": "enablebanking.com",
        "aud": "api.enablebanking.com",
        "iat": now,
        "exp": now + 300,
    }
    payload = ".".join(_encode(json.dumps(part).encode()) for part in (header, claims))
    signature = key.sign(payload.encode(), padding.PKCS1v15(), hashes.SHA256())
    return session_id, payload + "." + _encode(signature)


def _get(bearer: str, path: str) -> dict[str, Any]:
    request = Request(
        "https://api.enablebanking.com/" + path, headers={"Authorization": "Bearer " + bearer}
    )
    try:
        with build_opener(_NoRedirect()).open(request, timeout=15) as response:
            raw = response.read(4_194_305)
            if len(raw) > 4_194_304:
                raise ValueError
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError
            return data
    except HTTPError as error:
        if error.code == 404 and path.startswith("sessions/"):
            raise TokenInvalid("Session unavailable. Renew consent.") from None
        if error.code in (401, 403):
            raise TokenHttpError(error.code) from None
        retry = error.headers.get("Retry-After", "") if error.headers else ""
        raise UpstreamError(
            error.code, retry_after=float(retry) if retry.isdigit() and len(retry) < 9 else None
        ) from None
    except (URLError, OSError, ValueError, RecursionError):
        raise ValidatorUnavailable("Enable Banking unavailable or invalid response") from None


def _money(value: Any) -> int:
    if not isinstance(value, dict) or value.get("currency") != "GBP":
        raise ValidatorUnavailable("Only GBP accounts are supported")
    amount = str(value.get("amount"))
    if not re.fullmatch(r"-?\d{1,13}(?:\.\d{1,2})?", amount):
        raise ValidatorUnavailable("Invalid provider amount")
    return int(Decimal(amount) * 100)


def _item(row: dict[str, Any]) -> FeedItem:
    reference = row.get("entry_reference")
    direction = row.get("credit_debit_indicator")
    if not isinstance(reference, str) or not reference.strip() or direction not in ("DBIT", "CRDT"):
        raise ValidatorUnavailable("Missing stable booking reference or direction")
    try:
        day = date.fromisoformat(row["booking_date"])
    except (KeyError, TypeError, ValueError):
        raise ValidatorUnavailable("Missing booking date") from None
    amount = abs(_money(row.get("transaction_amount")))
    party = row.get("creditor" if direction == "DBIT" else "debtor")
    name = party.get("name") if isinstance(party, dict) else None
    memo = row.get("remittance_information")
    if not name and isinstance(memo, list) and memo:
        name = memo[0]
    return FeedItem(
        hashlib.sha256(str(reference).encode()).hexdigest(),
        day,
        -amount if direction == "DBIT" else amount,
        str(name or "Bank transaction")[:200],
        TransactionStatus.cleared,
    )


class EnableBankingClient:
    """One instance per connection and sync pass. Session UIDs never become ledger identity."""

    def __init__(self) -> None:
        self._ids: dict[str, str] = {}
        self.balance_dates: dict[str, datetime | None] = {}
        self._bearer = ""
        self._fingerprint = ""
        self._bank_name = "Enable Banking"

    def validate_token(self, token: str) -> TokenInfo:
        accounts = self.accounts(token)
        if not accounts:
            raise TokenRejected("No eligible GBP accounts")
        return TokenInfo(REQUIRED_SCOPES, self._bank_name)

    def accounts(self, token: str) -> list[DiscoveredAccount]:
        session_id, bearer = _credentials(token)
        application = _get(bearer, "application")
        if application.get("services") != ["AIS"] or application.get("active") is not True:
            raise TokenRejected("An active account-information-only application is required")
        session = _get(bearer, "sessions/" + session_id)
        try:
            bank = session["aspsp"]
            if session["status"] != "AUTHORIZED" or datetime.fromisoformat(
                session["access"]["valid_until"]
            ) <= datetime.now(UTC):
                raise TokenInvalid("Renew bank consent before syncing")
            if bank["country"] != "GB":
                raise TokenRejected("Choose a UK bank")
            ids: dict[str, str] = {}
            result = []
            if not isinstance(session["accounts"], list) or len(session["accounts"]) > 32:
                raise ValueError
            for account in session["accounts_data"]:
                stable = account["identification_hash"]
                uid = str(UUID(account["uid"]))
                if not stable or uid not in session["accounts"]:
                    raise ValueError
                ref = hashlib.sha256((bank["name"] + ":" + stable).encode()).hexdigest()
                if ref in ids or uid in ids.values():
                    raise ValueError
                ids[ref] = uid
                info = _get(bearer, f"accounts/{uid}/details")
                if info.get("uid", uid) != uid or info.get("identification_hash", stable) != stable:
                    raise ValueError
                if not info.get("currency"):
                    raise ValidatorUnavailable("Missing account currency")
                if info["currency"] != "GBP":
                    continue
                name = info.get("name") or info.get("product") or bank["name"]
                result.append(
                    DiscoveredAccount(ref, f"{str(name)[:100]} - {ref[:6]}", category_uid="booked")
                )
            if not ids or len(ids) != len(session["accounts"]):
                raise ValueError
        except ConnError:
            raise
        except (KeyError, TypeError, AttributeError, ValueError):
            raise ValidatorUnavailable("Incomplete bank account identities or consent") from None
        self._ids = {row.external_uid: ids[row.external_uid] for row in result}
        self._bank_name = str(bank["name"])[:200]
        self._bearer = bearer
        self._fingerprint = hashlib.sha256(token.encode()).hexdigest()
        return result

    def _account_path(self, token: str, external_uid: str) -> str:
        if self._fingerprint != hashlib.sha256(token.encode()).hexdigest():
            self.accounts(token)
        if external_uid not in self._ids:
            raise ValidatorUnavailable("Account no longer included in consent")
        return "accounts/" + self._ids[external_uid]

    def balance(self, token: str, external_uid: str, category_uid: str | None = None) -> int:
        path = self._account_path(token, external_uid)
        rows = _get(self._bearer, path + "/balances").get("balances")
        if isinstance(rows, list):
            for kind in ("ITBD", "CLBD"):
                for row in rows:
                    if isinstance(row, dict) and row.get("balance_type") == kind:
                        # Preserve the reporting date. A closing balance can
                        # predate even the first transaction on the next page.
                        as_of = row.get("reference_date")
                        try:
                            day = date.fromisoformat(as_of) if as_of else None
                        except (ValueError, TypeError):
                            raise ValidatorUnavailable("Invalid balance date") from None
                        self.balance_dates[external_uid] = (
                            datetime.combine(day, datetime.min.time()) if day else None
                        )
                        return _money(row.get("balance_amount"))
        raise ValidatorUnavailable("No booked GBP balance available")

    def feed_items(
        self, token: str, external_uid: str, category_uid: str, since: str
    ) -> list[FeedItem]:
        path = self._account_path(token, external_uid)
        # Re-read a short overlap for late bookings. The ledger deduplicates
        # stable references and only advances the watermark after all pages.
        first = date.fromisoformat(since[:10]) - timedelta(days=3)
        params = {"date_from": first.isoformat(), "transaction_status": "BOOK"}
        items: dict[str | None, FeedItem] = {}
        pages: set[str] = set()
        for _ in range(50):
            response = _get(self._bearer, path + "/transactions?" + urlencode(params))
            rows = response.get("transactions")
            if not isinstance(rows, list):
                raise ValidatorUnavailable("Missing transactions")
            for row in rows:
                if not isinstance(row, dict) or row.get("status") != "BOOK":
                    raise ValidatorUnavailable("Expected booked transactions")
                item = _item(row)
                if items.setdefault(item.external_ref, item) != item:
                    raise ValidatorUnavailable("Conflicting bank references")
            more = response.get("continuation_key")
            if more is None:
                return list(items.values())
            if not isinstance(more, str) or not more or more in pages or len(more) > 4096:
                break
            pages.add(more)
            params["continuation_key"] = more
        raise ValidatorUnavailable("Incomplete bank transaction pages")


def client_for(provider: BankProvider, starling: BankClient) -> BankClient:
    if provider == BankProvider.enable_banking:
        return EnableBankingClient()
    if provider == BankProvider.truelayer:
        from app.integrations.truelayer import TrueLayerClient
        return TrueLayerClient()
    return starling
