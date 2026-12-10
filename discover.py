#!/usr/bin/env python3
"""Operator-triggered discovery for Business Flip.

Nothing here runs on a timer. A search starts only when the operator asks for it
from the OpsHub dashboard (a signed repository dispatch with action "search") or
runs it by hand:

    python discover.py --request request.json
    python discover.py --query "playstation 5" --city miami --max-price 450

Providers
  apify-facebook-marketplace
      The existing Apify actor. It makes a real, billed request, so it runs only
      on an explicit operator action, respects the shared monthly result cap and
      reports the actor, the result count and any provider error. It never runs
      on a schedule from this module.
  facebook-marketplace-session
      No automated collection. It builds the Marketplace search URL for the
      operator's own logged-in browser session. The operator reads the listings
      and imports the ones worth checking. This module never asks for a
      Facebook password, never reads cookies and never harvests a page.

Saving a listing never prices it. Pricing still comes from comps.json through
flip_broker.price_deal(), which needs at least three fresh completed-sale
records. Asking prices are never sold-comp evidence.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timezone

import flip_broker as fb

HISTORY_PATH = os.path.join("data", "search_history.json")
HISTORY_LIMIT = 60

PROVIDER_APIFY = "apify-facebook-marketplace"
PROVIDER_SESSION = "facebook-marketplace-session"
PROVIDERS = (PROVIDER_APIFY, PROVIDER_SESSION)

CATEGORIES = ("electronics", "furniture", "tools", "bikes", "photography",
              "appliances", "instruments", "vehicles", "other")
FILTER_KEYS = ("condition", "sort", "days_listed", "radius_km")
DEFAULT_RESULTS_CAP = 12
MAX_RESULTS_CAP = 40


# ---------------- request handling ----------------
def _slug(text, limit=40):
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")[:limit] or "search"


def _number(value, name, errors, *, low=0.0, high=1e9):
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        errors.append(f"{name} must be a number")
        return None
    if number != number or number in (float("inf"), float("-inf")):
        errors.append(f"{name} must be a finite number")
        return None
    if number < low or number > high:
        errors.append(f"{name} must be between {low:g} and {high:g}")
        return None
    return number


def normalize_request(payload):
    """Validate an operator search request. Returns {ok, errors, request}."""
    payload = payload if isinstance(payload, dict) else {}
    errors = []
    query = str(payload.get("query") or "").strip()[:120]
    city = _slug(str(payload.get("city") or "").strip(), 80)
    area = str(payload.get("area") or "").strip()[:120]
    category = str(payload.get("category") or "").strip().lower()[:40]
    provider = str(payload.get("provider") or PROVIDER_APIFY).strip().lower()[:60]

    if not query:
        errors.append("a search keyword or product name is required")
    if not city or city == "search":
        errors.append("a Marketplace city or location is required (for example 'Miami')")
    if category and category not in CATEGORIES:
        errors.append("category must be one of: " + ", ".join(CATEGORIES))
    if provider not in PROVIDERS:
        errors.append("provider must be one of: " + ", ".join(PROVIDERS))

    minimum = _number(payload.get("min_price"), "min_price", errors)
    maximum = _number(payload.get("max_price"), "max_price", errors)
    if minimum is not None and maximum is not None and minimum > maximum:
        errors.append("min_price must be lower than max_price")

    filters = payload.get("filters") if isinstance(payload.get("filters"), dict) else {}
    clean_filters = {}
    for key in FILTER_KEYS:
        value = filters.get(key)
        if value in (None, ""):
            continue
        clean_filters[key] = str(value).strip()[:40]

    cap = payload.get("results_cap")
    cap = DEFAULT_RESULTS_CAP if cap in (None, "") else _number(cap, "results_cap", errors, low=1, high=MAX_RESULTS_CAP)
    if isinstance(cap, float):
        cap = int(cap)

    watch_id = str(payload.get("watch_id") or "").strip()[:80]
    if watch_id and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_\-]*", watch_id):
        errors.append("watch_id may only contain letters, digits, dashes and underscores")

    request = {
        "query": query,
        "city": city,
        "area": area,
        "category": category,
        "provider": provider,
        "min_price": minimum,
        "max_price": maximum,
        "filters": clean_filters,
        "results_cap": int(cap or DEFAULT_RESULTS_CAP),
        "watch_id": watch_id,
    }
    return {"ok": not errors, "errors": errors, "request": request}


def marketplace_search_url(request):
    """The Marketplace URL the operator opens in their own browser session."""
    city = _slug(request.get("city") or "", 80)
    query = urllib.parse.quote(str(request.get("query") or ""))
    return f"https://www.facebook.com/marketplace/{city}/search?query={query}"


# ---------------- search history ----------------
def _read_history():
    try:
        with open(HISTORY_PATH) as handle:
            data = json.load(handle)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def record_search(entry):
    os.makedirs(os.path.dirname(HISTORY_PATH) or ".", exist_ok=True)
    history = _read_history()
    history.append(entry)
    history = history[-HISTORY_LIMIT:]
    tmp = HISTORY_PATH + ".tmp"
    with open(tmp, "w") as handle:
        json.dump(history, handle, indent=1)
    os.replace(tmp, HISTORY_PATH)
    return entry


def list_searches(limit=20):
    return list(reversed(_read_history()))[:max(1, int(limit or 20))]


# ---------------- providers ----------------
def _budget(state):
    usage = (state or {}).get("usage") or {}
    fetched = int(usage.get("fetched") or 0)
    return {"month": usage.get("month"), "used": fetched,
            "cap": int(fb.MONTHLY_CAP), "remaining": max(0, int(fb.MONTHLY_CAP) - fetched)}


def provider_status(env=None, state=None):
    env = os.environ if env is None else env
    token = str(env.get("APIFY_TOKEN", "")).strip()
    budget = _budget(state)
    return {
        "providers": [
            {
                "id": PROVIDER_APIFY,
                "name": "Facebook Marketplace (Apify actor)",
                "mode": "manual only",
                "credential_present": bool(token),
                "enabled": bool(token) and budget["remaining"] > 0,
                "paid": True,
                "reason": (
                    "Explicit manual searches use the existing Apify actor within the "
                    f"{budget['cap']} results/month cap ({budget['remaining']} left). No recurring scan is enabled."
                    if token and budget["remaining"] > 0
                    else ("The Apify monthly result cap is used up; searches wait for next month."
                          if token else "APIFY_TOKEN is not configured, so no paid request can be made.")
                ),
            },
            {
                "id": PROVIDER_SESSION,
                "name": "Facebook Marketplace research session (your browser)",
                "mode": "user controlled",
                "credential_present": True,
                "enabled": True,
                "paid": False,
                "reason": (
                    "OpsHub opens the Marketplace search for you. You read the listings and "
                    "import the ones worth checking; OpsHub does not scrape, log in for you or "
                    "ask for your Facebook password."
                ),
            },
        ],
        "budget": budget,
        "note": "No search runs by itself. Every result names the provider that returned it.",
    }


def _session_result(request):
    return {
        "ok": True,
        "searched": False,
        "provider_called": False,
        "provider": PROVIDER_SESSION,
        "url": marketplace_search_url(request),
        "listings": [],
        "message": (
            "Open the Marketplace search in your own browser. Select a listing, then import its "
            "URL, title and asking price here. Nothing is collected automatically and no Facebook "
            "password is ever sent to OpsHub."
        ),
        "limitations": [
            "Automated collection from Facebook Marketplace needs Meta's express written permission.",
            "OpsHub does not scrape a logged-in session, extract cookies or solve CAPTCHAs.",
            "Imported listings are priced only from fresh sold comps; an asking price is not evidence.",
        ],
    }


def _parse_listing(item, request):
    listing = fb.parse_item(item)
    if not listing:
        return None
    if request["min_price"] is not None and listing["price"] < request["min_price"]:
        return None
    if request["max_price"] is not None and listing["price"] > request["max_price"]:
        return None
    return listing


def _evaluate(listing, request):
    """Price a listing only from fresh sold comps; otherwise say why not."""
    watch_id = request.get("watch_id") or _slug(f"{request['query']}-{request['city']}")
    if not fb.load_comps(watch_id):
        return {
            "watch_id": watch_id,
            "tier": None,
            "priced": False,
            "reason": "No fresh completed-sale comps for this watch, so no offer or margin is shown.",
            "comps": 0,
        }
    watch = {"id": watch_id, "query": request["query"],
             "max_price": request["max_price"] if request["max_price"] is not None else 10 ** 9}
    priced = fb.price_deal(watch, listing["price"], listing["title"])
    if not priced:
        return {"watch_id": watch_id, "tier": None, "priced": False,
                "reason": "Fewer than three fresh completed-sale comps.", "comps": 0}
    return {
        "watch_id": watch_id, "priced": True, "tier": priced["tier"],
        "low_comp": priced["low"], "sold_comps": priced["n"], "max_offer": priced["max_offer"],
        "est_list": priced["est_list"], "est_spread": priced["spread"],
        "margin": priced["margin"], "risk_flags": priced["flags"],
        "reason": "",
    }


def run_search(payload, *, env=None, state=None, searcher=None, now=None):
    """Run one explicit search and record it. Never claims a search it did not make."""
    env = os.environ if env is None else env
    state = state if isinstance(state, dict) else fb.load_state()
    checked = normalize_request(payload)
    request = checked["request"]
    stamp = int(now if now is not None else time.time())
    # OpsHub may supply the row id so its history and this receipt agree.
    supplied = str((payload or {}).get("search_id") or "").strip()[:120] if isinstance(payload, dict) else ""
    search_id = supplied if re.fullmatch(r"flipsearch-[A-Za-z0-9\-]+", supplied) else (
        "flipsearch-" + str(stamp) + "-" + hashlib.md5(
            json.dumps(request, sort_keys=True).encode()).hexdigest()[:6])
    started = datetime.fromtimestamp(stamp, timezone.utc).isoformat()

    if not checked["ok"]:
        entry = record_search({
            "search_id": search_id, "provider": request["provider"], "status": "rejected",
            "request": request, "started_at": started, "finished_at": started,
            "searched": False, "provider_called": False, "results": 0, "priced": 0,
            "error": "; ".join(checked["errors"]), "retryable": True,
        })
        return {"ok": False, "errors": checked["errors"], "searched": False,
                "provider_called": False, "search": entry}

    if request["provider"] == PROVIDER_SESSION:
        result = _session_result(request)
        result["search"] = record_search({
            "search_id": search_id, "provider": PROVIDER_SESSION, "status": "session_opened",
            "request": request, "started_at": started, "finished_at": started,
            "searched": False, "provider_called": False, "results": 0, "priced": 0,
            "error": "", "retryable": True, "url": result["url"],
        })
        return result

    budget = _budget(state)
    token = str(env.get("APIFY_TOKEN", "")).strip()
    if not token:
        entry = record_search({
            "search_id": search_id, "provider": PROVIDER_APIFY, "status": "blocked",
            "request": request, "started_at": started, "finished_at": started,
            "searched": False, "provider_called": False, "results": 0, "priced": 0,
            "error": "APIFY_TOKEN is not configured, so no paid request was made.",
            "retryable": False, "owner_action": "Set the APIFY_TOKEN secret to allow paid manual searches.",
        })
        return {"ok": False, "searched": False, "provider_called": False,
                "provider": PROVIDER_APIFY, "search": entry,
                "error": entry["error"], "owner_action": entry["owner_action"]}
    if budget["remaining"] <= 0:
        entry = record_search({
            "search_id": search_id, "provider": PROVIDER_APIFY, "status": "budget_exhausted",
            "request": request, "started_at": started, "finished_at": started,
            "searched": False, "provider_called": False, "results": 0, "priced": 0,
            "error": f"Monthly Apify cap of {budget['cap']} results is used up.",
            "retryable": True,
        })
        return {"ok": False, "searched": False, "provider_called": False,
                "provider": PROVIDER_APIFY, "search": entry, "error": entry["error"]}

    cap = max(1, min(request["results_cap"], budget["remaining"]))
    watch = {"id": request.get("watch_id") or _slug(f"{request['query']}-{request['city']}"),
             "query": request["query"], "city": request["city"],
             "max_price": request["max_price"] if request["max_price"] is not None else 10 ** 9,
             "category": request["category"] or "other", "results_cap": cap}
    call = searcher or fb.apify_search
    items = call(watch, cap)
    finished = datetime.now(timezone.utc).isoformat()
    if items is None:
        entry = record_search({
            "search_id": search_id, "provider": PROVIDER_APIFY, "status": "provider_failed",
            "request": request, "started_at": started, "finished_at": finished,
            "searched": True, "provider_called": True, "results": 0, "priced": 0,
            "error": "The Apify actor did not return a usable result set.", "retryable": True,
        })
        fb.hub_emit("flip.search_completed", search_id, {
            "search_id": search_id, "status": "provider_failed", "provider": PROVIDER_APIFY,
            "query": request["query"], "city": request["city"], "results": 0,
            "error": entry["error"], "retryable": True,
        })
        return {"ok": False, "searched": True, "provider_called": True,
                "provider": PROVIDER_APIFY, "search": entry, "error": entry["error"]}

    listings, rejected = [], 0
    for item in items:
        listing = _parse_listing(item, request)
        if not listing:
            rejected += 1
            continue
        listing["evaluation"] = _evaluate(listing, request)
        listing["provider"] = PROVIDER_APIFY
        listing["search_id"] = search_id
        listings.append(listing)

    usage = state.setdefault("usage", {"month": None, "fetched": 0, "warned": False, "blocked": False})
    if not usage.get("month"):
        usage["month"] = datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m")
    usage["fetched"] = int(usage.get("fetched") or 0) + len(items)
    fb.save_state(state)

    entry = record_search({
        "search_id": search_id, "provider": PROVIDER_APIFY, "status": "completed",
        "request": request, "started_at": started, "finished_at": finished,
        "searched": True, "provider_called": True, "results": len(items),
        "parsed": len(listings), "rejected": rejected,
        "priced": sum(1 for l in listings if l["evaluation"]["priced"]),
        "error": "", "retryable": False, "url": marketplace_search_url(request),
        "budget_after": {"used": usage["fetched"], "cap": budget["cap"]},
        "listings": listings[:40],
    })
    fb.hub_emit("flip.search_completed", search_id, {
        "search_id": search_id, "status": "completed", "provider": PROVIDER_APIFY,
        "query": request["query"], "city": request["city"], "area": request["area"],
        "category": request["category"], "min_price": request["min_price"],
        "max_price": request["max_price"], "results": len(items), "parsed": len(listings),
        "priced": entry["priced"], "search_url": entry["url"],
    })
    return {
        "ok": True, "searched": True, "provider_called": True, "provider": PROVIDER_APIFY,
        "search": entry, "listings": listings[:40],
        "message": f"The Apify actor returned {len(items)} listing(s); {len(listings)} matched the filters.",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run one explicit Business Flip search.")
    parser.add_argument("--request", help="path to a JSON search request")
    parser.add_argument("--query")
    parser.add_argument("--city")
    parser.add_argument("--category")
    parser.add_argument("--area")
    parser.add_argument("--min-price", dest="min_price")
    parser.add_argument("--max-price", dest="max_price")
    parser.add_argument("--provider", default=PROVIDER_APIFY)
    parser.add_argument("--results-cap", dest="results_cap")
    parser.add_argument("--list", action="store_true", help="print recent search history")
    parser.add_argument("--providers", action="store_true", help="print provider status")
    args = parser.parse_args(argv)

    if args.list:
        print(json.dumps(list_searches(20), indent=1))
        return 0
    if args.providers:
        print(json.dumps(provider_status(state=fb.load_state()), indent=1))
        return 0
    payload = {}
    if args.request:
        with open(args.request) as handle:
            payload = json.load(handle)
    for key in ("query", "city", "category", "area", "min_price", "max_price",
                "provider", "results_cap"):
        value = getattr(args, key)
        if value not in (None, ""):
            payload[key] = value
    result = run_search(payload)
    print(json.dumps(result, indent=1))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
