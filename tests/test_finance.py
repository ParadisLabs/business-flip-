import tempfile
import unittest
from pathlib import Path

from finance import FinanceLedger


class FinanceLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = FinanceLedger(Path(self.tmp.name) / "finance.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, event_id, kind, amount, currency="USD"):
        return self.ledger.append(event_id=event_id, deal_id="deal-1",
                                  event_type=kind, amount=amount,
                                  currency=currency, occurred_at=100)

    def test_profit_includes_all_costs_and_sale(self):
        self.add("a", "acquisition", "100")
        self.add("f", "fee", "5.25")
        self.add("s", "shipping", "4.75")
        self.add("r", "sale", "150")
        result = self.ledger.summary("deal-1")
        self.assertEqual(result["realized_profit"], "40.00")
        self.assertEqual(result["event_count"], 4)

    def test_duplicate_event_is_idempotent(self):
        self.assertTrue(self.add("a", "acquisition", "10"))
        self.assertFalse(self.add("a", "acquisition", "10"))
        self.assertEqual(self.ledger.summary("deal-1")["event_count"], 1)

    def test_mixed_currency_refuses_profit_calculation(self):
        self.add("a", "acquisition", "10", "USD")
        self.add("s", "sale", "20", "EUR")
        result = self.ledger.summary("deal-1")
        self.assertFalse(result["available"])
        self.assertIn("Mixed currencies", result["reason"])

    def test_negative_or_invalid_amount_rejected(self):
        with self.assertRaises(ValueError):
            self.add("bad", "fee", "-1")
        with self.assertRaises(ValueError):
            self.add("bad2", "fee", "NaN")

    def test_ledger_is_append_only(self):
        self.add("a", "acquisition", "10")
        import sqlite3
        with sqlite3.connect(self.ledger.path) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE finance_events SET amount='0' WHERE event_id='a'")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM finance_events WHERE event_id='a'")


if __name__ == "__main__":
    unittest.main()
