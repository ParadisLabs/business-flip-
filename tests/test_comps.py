"""Verified sold-comparable entry: validation, dedupe, confidence and pricing."""
import json
import os
import sys
import tempfile
import unittest
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import comps  # noqa: E402

TODAY = date(2026, 12, 11)


class CompsEntry(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp(suffix=".json")
        os.close(handle)
        with open(self.path, "w") as out:
            json.dump({"comps": {}}, out)

    def tearDown(self):
        os.unlink(self.path)

    def add(self, **overrides):
        entry = {
            "price": 384, "date": "2026-12-10", "condition": "good",
            "source": "swappa_sold", "url": "https://swappa.com/listing/x", "note": "M1 256GB",
        }
        entry.update(overrides)
        return comps.add_comp("macbook-air-m1-miami", entry, path=self.path, today=TODAY)

    def test_an_asking_price_is_refused(self):
        result = self.add(source="swappa_asking")
        self.assertFalse(result["ok"])
        self.assertTrue(any("_sold" in e for e in result["errors"]))

    def test_a_future_date_is_refused(self):
        result = self.add(date="2027-01-01")
        self.assertFalse(result["ok"])
        self.assertTrue(any("future" in e for e in result["errors"]))

    def test_a_missing_source_url_is_refused(self):
        result = self.add(url="")
        self.assertFalse(result["ok"])
        self.assertTrue(any("url" in e for e in result["errors"]))

    def test_a_bad_condition_or_currency_is_refused(self):
        self.assertFalse(self.add(condition="mint-ish")["ok"])
        self.assertFalse(self.add(currency="EUR")["ok"])

    def test_a_valid_sale_is_stored_with_provenance(self):
        result = self.add()
        self.assertTrue(result["ok"])
        with open(self.path) as handle:
            stored = json.load(handle)["comps"]["macbook-air-m1-miami"]["comps"]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["source"], "swappa_sold")
        self.assertEqual(stored[0]["currency"], "USD")
        self.assertEqual(stored[0]["url"], "https://swappa.com/listing/x")
        self.assertEqual(stored[0]["date"], "2026-12-10")

    def test_the_same_sale_is_not_counted_twice(self):
        self.assertTrue(self.add()["ok"])
        again = self.add()
        self.assertFalse(again["ok"])
        self.assertTrue(again.get("duplicate"))

    def test_one_comp_is_insufficient_and_has_no_offer(self):
        self.add()
        report = comps.assess("macbook-air-m1-miami", path=self.path, today=TODAY)
        self.assertEqual(report["usable"], 1)
        self.assertEqual(report["confidence"]["level"], "insufficient")
        self.assertIsNone(report["pricing"])
        self.assertIn("Insufficient", report["warning"])

    def test_three_sales_from_two_sources_price_the_deal(self):
        self.add(price=380)
        self.add(price=390, source="ebay_sold", url="https://www.ebay.com/itm/1")
        self.add(price=400, url="https://swappa.com/listing/y")
        report = comps.assess("macbook-air-m1-miami", path=self.path, today=TODAY)
        self.assertEqual(report["usable"], 3)
        self.assertEqual(report["confidence"]["level"], "high")
        self.assertLess(report["pricing"]["max_offer"], 380)
        self.assertEqual(report["warning"], "")

    def test_stale_sales_are_rejected_with_a_reason(self):
        self.add(date="2026-09-01")
        report = comps.assess("macbook-air-m1-miami", path=self.path, today=TODAY)
        self.assertEqual(report["usable"], 0)
        self.assertEqual(report["rejected"][0]["reason"], "stale")
        self.assertEqual(report["confidence"]["level"], "none")
        self.assertIn("older than 30 days", report["warning"])


if __name__ == "__main__":
    unittest.main()
