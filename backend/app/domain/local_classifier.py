"""Learn payee tokens from explicitly confirmed local transaction categories."""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


def tokens(payee: str) -> set[str]:
    return {word for word in re.findall(r"[^\W\d_]+", payee.casefold()) if len(word) > 2}


class PayeeClassifier:
    """Each matching word votes with its observed category frequencies."""

    def __init__(self, history: Iterable[tuple[str, int]]):
        self.counts: dict[str, Counter[int]] = defaultdict(Counter)
        for payee, category in history:
            for word in tokens(payee):
                self.counts[word][category] += 1

    def predict(self, payee: str) -> int | None:
        votes: Counter[int] = Counter()
        for word in tokens(payee):
            evidence = self.counts.get(word)
            if evidence and evidence.total() >= 2 and len(evidence) == 1:
                votes.update(evidence)
        if not votes:
            return None
        category, support = votes.most_common(1)[0]
        return category if support >= 0.9 * votes.total() else None


@dataclass(frozen=True)
class Example:
    payee: str
    category_id: int
    purchased: date
    confirmed: date


def confirmed_history(session: Session, household_id: int, account_id: int) -> list[Example]:
    """Read current, explicitly chosen labels within one household account."""
    from sqlalchemy import select

    from app.persistence.models import Account, AuditEvent, Category, Transaction, TransactionStatus

    rows = session.execute(select(
        Transaction.id, Transaction.payee, Transaction.category_id, AuditEvent.payload,
        Transaction.date, AuditEvent.created_at
    ).select_from(AuditEvent).join(Transaction, Transaction.id == AuditEvent.entity_id)
        .join(Account, Account.id == Transaction.account_id)
        .join(Category, Category.id == Transaction.category_id)
        .where(AuditEvent.household_id == household_id, AuditEvent.entity_type == "transaction",
               AuditEvent.action.in_(("create", "correct", "bulk_update", "update")),
               AuditEvent.created_at >= Transaction.created_at,
               AuditEvent.payload.contains('"category_id"'), Account.household_id == household_id,
               Transaction.account_id == account_id, Category.household_id == household_id,
               Category.archived.is_(False), Category.name != "Internal Transfers",
               Transaction.transfer_id.is_(None), ~Transaction.splits.any(),
               Transaction.status != TransactionStatus.void)
        .order_by(AuditEvent.id.desc()).limit(4096))
    history: list[Example] = []
    seen: set[int] = set()
    for txn_id, payee, category_id, payload, purchased, confirmed in rows:
        if txn_id in seen or category_id is None or not payload:
            continue
        try:
            data = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(data, dict) or "category_id" not in data:
            continue
        seen.add(txn_id)
        if data["category_id"] == category_id:
            history.append(Example(payee, category_id, purchased, confirmed.date()))
    return history


def train(session: Session, household_id: int, account_id: int) -> PayeeClassifier:
    history = confirmed_history(session, household_id, account_id)
    return PayeeClassifier((e.payee, e.category_id) for e in history)


def held_out(history: list[Example]) -> dict[str, dict[str, int]]:
    """Hold out the newest fifth, keeping whole dates together and future edits out."""
    metrics = {name: {"total": 0, "suggested": 0, "correct": 0}
               for name in ("all", "unfamiliar_payees", "sparse_categories")}
    if not history:
        return metrics
    ordered = sorted(history, key=lambda e: e.purchased)
    boundary = ordered[min(len(ordered) - 1, len(ordered) * 4 // 5)].purchased
    prior = [e for e in ordered if max(e.purchased, e.confirmed) < boundary]
    model = PayeeClassifier((e.payee, e.category_id) for e in prior)
    known = {e.payee.casefold() for e in prior}
    counts = Counter(e.category_id for e in prior)
    for e in ordered:
        if e.purchased < boundary:
            continue
        guess = model.predict(e.payee)
        groups = ["all"]
        if e.payee.casefold() not in known:
            groups.append("unfamiliar_payees")
        if counts[e.category_id] < 2:
            groups.append("sparse_categories")
        for name in groups:
            metrics[name]["total"] += 1
            metrics[name]["suggested"] += int(guess is not None)
            metrics[name]["correct"] += int(guess == e.category_id)
    return metrics
