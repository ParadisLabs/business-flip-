#!/usr/bin/env python3
"""Verified sold-comparable entry for Business Flip.

Asking prices are not sold prices. This tool records a completed sale that an
operator has actually seen, with its date, condition, currency, source URL and
price, and then reports whether the evidence is strong enough to price a deal.

It never fetches a marketplace, never guesses a price and never invents a sale.
A comp is accepted only when its source ends in `_sold`, its date is real and
not in the future, and its price is a positive number.

Usage
  python3 comps.py add --watch macbook-air-m1-miami --price 384 --date 2026-12-10 \
      --condition good --source swappa_sold --url https://swappa.com/... --note "M1 256GB"
  python3 comps.py check --watch macbook-air-m1-miami
  python3 comps.py list  --watch macbook-air-m1-miami
  python3 comps.py watches
"""
import argparse
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timezone

import flip_broker as fb

CONDITIONS = ("new", "like_new", "good", "fair", "poor", "unknown")
MIN_PRICE = 1.0
MAX_PRICE = 100000.0


def _today():
    return datetime.now(timezone.utc).date()


def validate_comp(entry, today=None):
    """Return (clean_entry, errors). Nothing is written when errors exist."""
    today = today or _today()
    errors = []
    source = str(entry.get("source", "")).strip().lower()
    if not source:
        errors.append("source is required (for example swappa_sold)")
    elif not source.endswith("_sold"):
        errors.append("source must end in _sold: an asking price is not a completed sale")
    try:
        price = float(entry.get("price"))
    except (TypeError, ValueError):
        price = float("nan")
    if not math.isfinite(price) or price < MIN_PRICE or price > MAX_PRICE:
        errors.append("price must be a number between %g and %g" % (MIN_PRICE, MAX_PRICE))
    try:
        day = datetime.strptime(str(entry.get("date", "")).strip(), "%Y-%m-%d").date()
    except ValueError:
        day = None
        errors.append("date must be YYYY-MM-DD")
    if day is not None and day > today:
        errors.append("date is in the future")
    condition = str(entry.get("condition", "")).strip().lower()
    if condition not in CONDITIONS:
        errors.append("condition must be one of: " + ", ".join(CONDITIONS))
    currency = str(entry.get("currency", "USD")).strip().upper()
    if currency not in fb.SUPPORTED_CURRENCIES:
        errors.append("currency must be one of: " + ", ".join(sorted(fb.SUPPORTED_CURRENCIES)))
    url = str(entry.get("url", "")).strip()
    if not url:
        errors.append("url is required: the page where the sale was seen")
    elif not (url.startswith("https://") or url.startswith("http://")):
        errors.append("url must start with http:// or https://")
    clean = {
        "price": round(price, 2) if math.isfinite(price) else None,
        "source": source,
        "date": day.isoformat() if day else str(entry.get("date", "")),
        "condition": condition,
        "currency": currency,
        "url": url,
        "note": str(entry.get("note", "")).strip()[:160],
    }
    return clean, errors


def load_file(path=None):
    path = path or fb.COMPS_PATH
    with open(path) as handle:
        return json.load(handle)


def save_file(data, path=None):
    path = path or fb.COMPS_PATH
    directory = os.path.dirname(os.path.abspath(path))
    handle, temp = tempfile.mkstemp(dir=directory, suffix=".json")
    try:
        with os.fdopen(handle, "w") as out:
            json.dump(data, out, indent=2)
            out.write("\n")
        os.replace(temp, path)
    except Exception:
        if os.path.exists(temp):
            os.unlink(temp)
        raise


def add_comp(watch_id, entry, path=None, today=None):
    """Append one verified comp. A duplicate sale is refused, not counted twice."""
    clean, errors = validate_comp(entry, today=today)
    if errors:
        return {"ok": False, "errors": errors}
    data = load_file(path)
    comps = data.setdefault("comps", {})
    bucket = comps.setdefault(watch_id, {"comps": []})
    rows = bucket.setdefault("comps", [])
    for row in rows:
        same_price = str(row.get("price")) == str(clean["price"])
        same_date = str(row.get("date")) == clean["date"]
        same_source = str(row.get("source", "")).lower() == clean["source"]
        same_url = str(row.get("url", "")) == clean["url"]
        if same_price and same_date and same_source and (same_url or not row.get("url")):
            return {"ok": False, "errors": ["this sale is already recorded"], "duplicate": True}
    rows.append(clean)
    save_file(data, path)
    return {"ok": True, "watch": watch_id, "comp": clean, "stored": len(rows)}


def assess(watch_id, path=None, today=None):
    """Report accepted and rejected comps with the same rules the engine uses."""
    today = today or _today()
    data = load_file(path)
    rows = ((data.get("comps") or {}).get(watch_id) or {}).get("comps", [])
    accepted, rejected = [], []
    for row in rows:
        source = str(row.get("source", "")).strip()
        try:
            price = float(row.get("price"))
            day = datetime.strptime(str(row.get("date", "")), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            rejected.append({**row, "reason": "invalid price or date"})
            continue
        age = (today - day).days
        reason = (
            "not a completed sale" if not source.lower().endswith("_sold")
            else "invalid price" if not math.isfinite(price) or price <= 0
            else "future dated" if age < 0
            else "stale" if age > fb.STALE_DAYS
            else ""
        )
        record = {"price": price, "source": source, "date": day.isoformat(),
                  "condition": row.get("condition", ""), "age_days": age,
                  "url": row.get("url", ""), "note": row.get("note", "")}
        if reason:
            rejected.append({**record, "reason": reason})
        else:
            accepted.append(record)
    accepted.sort(key=lambda r: r["price"])
    confidence = confidence_for(accepted)
    low = accepted[0]["price"] if accepted else None
    pricing = None
    if low is not None and len(accepted) >= fb.MIN_COMPS:
        fee = min(fb.FEE_MAX, max(fb.FEE_MIN, fb.FEE_PCT * low))
        buffer = max(fb.BUFFER_MIN, low * fb.BUFFER_PCT)
        pricing = {
            "low_comp": round(low, 2),
            "max_offer": round(low * (1 - fb.COSTS_PCT) - fee - buffer, 2),
            "est_list": round(low * (1 - fb.LIST_DISCOUNT), 2),
            "formula": "lowest sold comp - costs - fee - buffer",
        }
    stale_only = len(accepted) == 0 and any(r.get("reason") == "stale" for r in rejected)
    reason = confidence["reason"]
    if stale_only:
        confidence = dict(confidence, reason="recorded sales are older than %d days; refresh them" % fb.STALE_DAYS)
        reason = confidence["reason"]
    return {
        "watch": watch_id,
        "accepted": accepted,
        "rejected": rejected,
        "usable": len(accepted),
        "required": fb.MIN_COMPS,
        "confidence": confidence,
        "pricing": pricing,
        "warning": "" if confidence["level"] == "high" else (
            "Insufficient or weak evidence: " + reason +
            ". No confident offer can be made from this evidence."),
    }


def confidence_for(accepted):
    if not accepted:
        return {"level": "none", "score": 0, "sources": 0, "spread": None,
                "reason": "no completed sale on record"}
    if len(accepted) < fb.MIN_COMPS:
        return {"level": "insufficient", "score": 0.2,
                "sources": len({r["source"] for r in accepted}), "spread": None,
                "reason": "%d completed sale(s); %d are required" % (len(accepted), fb.MIN_COMPS)}
    prices = sorted(r["price"] for r in accepted)
    sources = len({r["source"] for r in accepted})
    median = prices[len(prices) // 2]
    spread = round((prices[-1] - prices[0]) / median, 3) if median > 0 else None
    if sources >= 2 and spread is not None and spread <= 0.35:
        return {"level": "high", "score": 0.85, "sources": sources, "spread": spread,
                "reason": "%d sales from %d sources within a narrow band" % (len(accepted), sources)}
    if spread is not None and spread <= 0.5:
        return {"level": "medium", "score": 0.6, "sources": sources, "spread": spread,
                "reason": "one source only; corroborate with a second" if sources < 2 else "price band is wide"}
    return {"level": "low", "score": 0.4, "sources": sources, "spread": spread,
            "reason": "price band is too wide to trust"}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Record and check verified sold comparables.")
    parser.add_argument("--file", default=None, help="comps file (default comps.json)")
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="record one completed sale")
    add.add_argument("--watch", required=True)
    add.add_argument("--price", required=True)
    add.add_argument("--date", required=True)
    add.add_argument("--condition", default="good")
    add.add_argument("--source", required=True)
    add.add_argument("--url", required=True)
    add.add_argument("--currency", default="USD")
    add.add_argument("--note", default="")

    for name in ("check", "list"):
        cmd = sub.add_parser(name, help="report the evidence for one watch")
        cmd.add_argument("--watch", required=True)

    sub.add_parser("watches", help="list watch ids that have comps")

    args = parser.parse_args(argv)
    if args.command == "add":
        result = add_comp(args.watch, {
            "price": args.price, "date": args.date, "condition": args.condition,
            "source": args.source, "url": args.url, "currency": args.currency,
            "note": args.note,
        }, path=args.file)
        print(json.dumps(result, indent=1))
        return 0 if result.get("ok") else 1
    if args.command == "check":
        report = assess(args.watch, path=args.file)
        print(json.dumps(report, indent=1))
        return 0
    if args.command == "list":
        report = assess(args.watch, path=args.file)
        print(json.dumps({"watch": report["watch"], "accepted": report["accepted"],
                          "rejected": report["rejected"]}, indent=1))
        return 0
    data = load_file(args.file)
    print(json.dumps(sorted((data.get("comps") or {}).keys()), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
