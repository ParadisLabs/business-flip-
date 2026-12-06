"""Append-only per-deal finance ledger for Business Flip.

All monetary values are decimal strings in a single declared currency. This
module records bookkeeping facts only; it never purchases, contacts sellers,
or changes a deal's owner decision.
"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable


EVENT_TYPES = {"acquisition", "sale", "fee", "shipping", "repair", "refund", "other_cost"}


def _amount(value) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("amount must be a valid decimal") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError("amount must be finite and non-negative")
    return amount.quantize(Decimal("0.01"))


class FinanceLedger:
    def __init__(self, path: str | Path):
        self.path = str(path)
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS finance_events (
                event_id TEXT PRIMARY KEY,
                deal_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                amount TEXT NOT NULL,
                currency TEXT NOT NULL,
                occurred_at INTEGER NOT NULL,
                note TEXT NOT NULL DEFAULT ''
            )""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS finance_no_update
                BEFORE UPDATE ON finance_events BEGIN
                SELECT RAISE(ABORT, 'finance ledger is append-only'); END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS finance_no_delete
                BEFORE DELETE ON finance_events BEGIN
                SELECT RAISE(ABORT, 'finance ledger is append-only'); END""")
            db.execute("CREATE INDEX IF NOT EXISTS finance_deal_idx ON finance_events(deal_id, occurred_at)")

    def append(self, *, event_id: str, deal_id: str, event_type: str,
               amount, currency: str, occurred_at: int, note: str = "") -> bool:
        if not event_id or not deal_id or event_type not in EVENT_TYPES:
            raise ValueError("event_id, deal_id and a supported event_type are required")
        if not currency or len(currency) > 8 or not currency.isalpha():
            raise ValueError("currency must be an alphabetic ISO-style code")
        if int(occurred_at) <= 0:
            raise ValueError("occurred_at must be a positive Unix timestamp")
        value = _amount(amount)
        with sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO finance_events VALUES (?, ?, ?, ?, ?, ?, ?)",
                (event_id, deal_id, event_type, str(value), currency.upper(),
                 int(occurred_at), str(note)[:500]),
            )
            return cursor.rowcount == 1

    def events(self, deal_id: str) -> list[dict]:
        with sqlite3.connect(self.path) as db:
            rows = db.execute(
                "SELECT event_id,event_type,amount,currency,occurred_at,note "
                "FROM finance_events WHERE deal_id=? ORDER BY occurred_at,event_id",
                (deal_id,),
            ).fetchall()
        return [dict(event_id=r[0], event_type=r[1], amount=r[2], currency=r[3],
                     occurred_at=r[4], note=r[5]) for r in rows]

    def summary(self, deal_id: str) -> dict:
        rows = self.events(deal_id)
        currencies = {row["currency"] for row in rows}
        if len(currencies) > 1:
            return {"deal_id": deal_id, "available": False,
                    "reason": "Mixed currencies require explicit conversion rates",
                    "currencies": sorted(currencies), "events": rows}
        currency = next(iter(currencies), None)
        income = sum((_amount(r["amount"]) for r in rows if r["event_type"] in {"sale", "refund"}), Decimal("0"))
        costs = sum((_amount(r["amount"]) for r in rows if r["event_type"] in
                     {"acquisition", "fee", "shipping", "repair", "other_cost"}), Decimal("0"))
        return {
            "deal_id": deal_id, "available": True, "currency": currency,
            "income": str(income), "costs": str(costs),
            "realized_profit": str((income - costs).quantize(Decimal("0.01"))),
            "event_count": len(rows), "events": rows,
        }
