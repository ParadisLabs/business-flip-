"""Explicit Business Flip discovery: validation, provider honesty, pricing gate.

No network is used. The Apify actor is replaced with a fake that returns the
same item shape the real actor returns, so parsing, filtering, attribution and
search history are exercised end to end.
"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import discover
import flip_broker


def item(listing_id, title, price, currency="USD"):
    return {
        "id": listing_id,
        "listingUrl": "https://www.facebook.com/marketplace/item/" + listing_id,
        "marketplace_listing_title": title,
        "listing_price": {"amount": price, "currency": currency},
        "location": {"city": "Miami"},
        "creation_time": int(datetime.now(timezone.utc).timestamp() * 1000) - 3600 * 1000,
    }


class SearchValidationTests(unittest.TestCase):
    def test_query_and_city_are_required(self):
        checked = discover.normalize_request({})
        self.assertFalse(checked["ok"])
        self.assertTrue(any("keyword" in e for e in checked["errors"]))
        self.assertTrue(any("city" in e for e in checked["errors"]))

    def test_price_range_is_checked(self):
        checked = discover.normalize_request({
            "query": "ps5", "city": "miami", "min_price": 500, "max_price": 300,
        })
        self.assertFalse(checked["ok"])

    def test_city_text_is_normalised_to_a_marketplace_slug(self):
        checked = discover.normalize_request({"query": "ps5", "city": "Miami, FL"})
        self.assertTrue(checked["ok"])
        self.assertEqual(checked["request"]["city"], "miami-fl")

    def test_unknown_provider_is_rejected(self):
        checked = discover.normalize_request({
            "query": "ps5", "city": "miami", "provider": "scraper-x",
        })
        self.assertFalse(checked["ok"])

    def test_session_url_uses_the_operator_location_and_keywords(self):
        checked = discover.normalize_request({"query": "macbook air", "city": "New York"})
        request = checked["request"]
        self.assertEqual(request["city"], "new-york")
        self.assertEqual(
            discover.marketplace_search_url(request),
            "https://www.facebook.com/marketplace/new-york/search?query=macbook%20air",
        )


class DiscoveryHonestyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.history = os.path.join(self.tmp.name, "search_history.json")
        self.state = {"usage": {"month": None, "fetched": 0, "warned": False, "blocked": False}}
        self.patcher = patch.object(discover, "HISTORY_PATH", self.history)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def test_missing_token_never_claims_a_search(self):
        result = discover.run_search(
            {"query": "ps5", "city": "miami"}, env={}, state=self.state)
        self.assertFalse(result["ok"])
        self.assertFalse(result["searched"])
        self.assertFalse(result["provider_called"])
        self.assertIn("APIFY_TOKEN", result["error"])
        self.assertEqual(discover.list_searches(5)[0]["status"], "blocked")

    def test_monthly_cap_blocks_before_any_request(self):
        called = []
        state = {"usage": {"month": None, "fetched": int(flip_broker.MONTHLY_CAP), "warned": True, "blocked": False}}
        result = discover.run_search(
            {"query": "ps5", "city": "miami"}, env={"APIFY_TOKEN": "token"},
            state=state, searcher=lambda *_: called.append(1))
        self.assertFalse(result["searched"])
        self.assertEqual(called, [])
        self.assertIn("cap", result["error"])

    def test_provider_failure_is_retryable_and_reported(self):
        result = discover.run_search(
            {"query": "ps5", "city": "miami"}, env={"APIFY_TOKEN": "token"},
            state=self.state, searcher=lambda *_: None)
        self.assertTrue(result["searched"])
        self.assertFalse(result["ok"])
        entry = discover.list_searches(5)[0]
        self.assertEqual(entry["status"], "provider_failed")
        self.assertTrue(entry["retryable"])

    def test_session_provider_never_calls_a_scraper(self):
        called = []
        result = discover.run_search(
            {"query": "ps5", "city": "miami", "provider": discover.PROVIDER_SESSION},
            env={}, state=self.state, searcher=lambda *_: called.append(1))
        self.assertTrue(result["ok"])
        self.assertFalse(result["searched"])
        self.assertFalse(result["provider_called"])
        self.assertEqual(called, [])
        self.assertEqual(result["provider"], discover.PROVIDER_SESSION)
        self.assertTrue(result["url"].startswith("https://www.facebook.com/marketplace/miami/search"))

    def test_results_are_attributed_and_filtered(self):
        calls = []

        def fake_search(watch, cap):
            calls.append((watch["id"], cap))
            return [
                item("1", "PlayStation 5 disc console", 350),
                item("2", "PlayStation 5 disc console", 900),   # above max_price
                item("3", "PlayStation 5 games bundle", 120),   # parsed, no comps
                item("4", "PlayStation 5", 300, currency="EUR"),
            ]

        result = discover.run_search(
            {"query": "playstation 5", "city": "miami", "max_price": 450},
            env={"APIFY_TOKEN": "token"}, state=self.state, searcher=fake_search)

        self.assertTrue(result["ok"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], 12)
        prices = sorted(l["price"] for l in result["listings"])
        self.assertEqual(prices, [120, 350])
        for listing in result["listings"]:
            self.assertEqual(listing["provider"], discover.PROVIDER_APIFY)
            self.assertFalse(listing["evaluation"]["priced"])
            self.assertIn("comps", listing["evaluation"]["reason"].lower())
            self.assertEqual(listing["url"], listing["url"].split("?")[0])
        entry = discover.list_searches(5)[0]
        self.assertTrue(entry["provider_called"])
        self.assertEqual(entry["provider"], discover.PROVIDER_APIFY)
        self.assertEqual(entry["results"], 4)   # everything the actor returned
        self.assertEqual(entry["parsed"], 2)    # only USD listings inside the price range
        self.assertEqual(self.state["usage"]["fetched"], 4)  # billable results returned

    def test_fresh_sold_comps_price_a_listing(self):
        today = datetime.now(timezone.utc).date()
        recent = (today - timedelta(days=5)).isoformat()
        comps = {"comps": {"ps5-test": {"comps": [
            {"price": 400, "source": "swappa_sold", "date": recent},
            {"price": 410, "source": "backmarket_sold", "date": recent},
            {"price": 420, "source": "ebay_sold", "date": recent},
        ]}}}
        comps_path = os.path.join(self.tmp.name, "comps.json")
        with open(comps_path, "w") as handle:
            json.dump(comps, handle)

        with patch.object(flip_broker, "COMPS_PATH", comps_path):
            result = discover.run_search(
                {"query": "playstation 5", "city": "miami", "watch_id": "ps5-test",
                 "max_price": 450},
                env={"APIFY_TOKEN": "token"}, state=self.state,
                searcher=lambda *_: [item("9", "PlayStation 5 disc", 300)])

        listing = result["listings"][0]
        evaluation = listing["evaluation"]
        self.assertTrue(evaluation["priced"])
        self.assertEqual(evaluation["sold_comps"], 3)
        self.assertGreater(evaluation["max_offer"], 0)
        self.assertLess(evaluation["max_offer"], evaluation["low_comp"])


if __name__ == "__main__":
    unittest.main()
