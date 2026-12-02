import os
import unittest
from unittest.mock import patch

import flip_broker


class DiscoveryAuthorizationTests(unittest.TestCase):
    def test_repository_dispatch_never_runs_discovery(self):
        self.assertFalse(flip_broker.should_run_discovery(
            "repository_dispatch", False, False, False, True
        ))
        self.assertFalse(flip_broker.should_run_discovery(
            "repository_dispatch", True, True, True, True
        ))

    def test_manual_run_is_no_spend_by_default(self):
        self.assertFalse(flip_broker.should_run_discovery(
            "workflow_dispatch", False, False, False, False
        ))

    def test_manual_discovery_requires_explicit_opt_in(self):
        self.assertTrue(flip_broker.should_run_discovery(
            "workflow_dispatch", False, True, False, False
        ))
        self.assertTrue(flip_broker.should_run_discovery(
            "workflow_dispatch", False, False, True, False
        ))

    def test_schedule_requires_separate_approval(self):
        self.assertFalse(flip_broker.should_run_discovery(
            "schedule", False, True, True, False
        ))
        self.assertTrue(flip_broker.should_run_discovery(
            "schedule", False, False, False, True
        ))

    def test_validation_events_never_run_discovery(self):
        for event in ("push", "pull_request", "workflow_run", ""):
            with self.subTest(event=event):
                self.assertFalse(flip_broker.should_run_discovery(
                    event, False, True, True, True
                ))


class FlipDiscoveryRetryTests(unittest.TestCase):
    def make_state(self):
        return {
            "tg_offset": 0,
            "last_discovery_date": None,
            "last_discovery_by_watch": {},
            "usage": {"month": None, "fetched": 0, "warned": False, "blocked": False},
            "seen": {},
            "deals": {},
        }

    def make_watches(self):
        return [
            {"id": "watch-a", "query": "camera", "city": "miami", "max_price": 500, "results_cap": 2},
            {"id": "watch-b", "query": "console", "city": "miami", "max_price": 500, "results_cap": 2},
        ]

    @patch.dict(os.environ, {
        "HUB_FETCH_URL": "https://example.invalid/flipwatches?token=legacy-secret&source=hub",
        "HUB_WEBHOOK_SECRET": "current-hub-secret",
    }, clear=False)
    @patch("flip_broker.http_json", return_value={"watches": [{
        "watchId": "watch-1", "query": "camera", "city": "nicosia",
    }]})
    def test_hub_watch_fetch_moves_auth_from_query_to_header(self, http):
        watches = flip_broker.load_hub_watches()
        self.assertEqual(len(watches), 1)
        args, kwargs = http.call_args
        self.assertEqual(args[0], "https://example.invalid/flipwatches?source=hub")
        self.assertEqual(kwargs["headers"]["x-ops-hub-token"], "current-hub-secret")
        self.assertNotIn("legacy-secret", args[0])

    @patch.dict(os.environ, {"HUB_FETCH_URL": "https://example.invalid/watches"}, clear=False)
    @patch("flip_broker.http_json", return_value={"watches": []})
    def test_empty_hub_watch_list_requests_file_fallback(self, _http):
        self.assertIsNone(flip_broker.load_hub_watches())

    @patch("flip_broker.time.sleep")
    @patch("flip_broker.load_comps", return_value=[(100.0, "fixture")])
    @patch("flip_broker.apify_search", side_effect=[[], None, []])
    @patch("flip_broker.tg_send")
    def test_failed_watch_retries_without_rescanning_successful_watch(
        self, _send, apify, _comps, _sleep
    ):
        state = self.make_state()
        watches = self.make_watches()

        flip_broker.discovery(state, watches)
        self.assertEqual(state["last_discovery_by_watch"].get("watch-a"),
                         flip_broker.datetime.now(flip_broker.timezone.utc).strftime("%Y-%m-%d"))
        self.assertNotIn("watch-b", state["last_discovery_by_watch"])
        self.assertIsNone(state["last_discovery_date"])

        flip_broker.discovery(state, watches)
        self.assertEqual(apify.call_count, 3)
        self.assertEqual(apify.call_args_list[1].args[0]["id"], "watch-b")
        self.assertEqual(apify.call_args_list[2].args[0]["id"], "watch-b")
        self.assertEqual(
            len(state["last_discovery_by_watch"]), 2
        )
        self.assertEqual(
            state["last_discovery_date"],
            flip_broker.datetime.now(flip_broker.timezone.utc).strftime("%Y-%m-%d"),
        )


if __name__ == "__main__":
    unittest.main()
