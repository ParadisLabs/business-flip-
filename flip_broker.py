#!/usr/bin/env python3
"""Flip Broker v1.1 — deal-sourcing engine (no-inventory broker model).

Finds underpriced Facebook Marketplace listings (via Apify), prices them
against REAL comps from comps.json (never LLM-guessed), and sends cards to
its own Telegram bot with buttons: TAKEN / CONTACTED / POSTED.
/won <price> and /lost close a deal. Every card + status change is emitted
as a signed event to OpsHub, which registers deals and manages reminders.

v1.1: hunt list is pulled from OpsHub (/flipwatches). watches.json is the
fallback when the hub is unreachable or has no watches.
You never buy: lock the seller, advertise, find the buyer, collect the fee.
Stdlib only. Runs free on GitHub Actions.
"""
import os, re, json, time, hmac, hashlib, math, urllib.request, urllib.error, urllib.parse
from datetime import datetime, timezone

# ---------------- paths & constants ----------------
STATE_DIR = "data"
STATE_PATH = os.path.join(STATE_DIR, "state.json")
WATCHES_PATH = "watches.json"
COMPS_PATH = "comps.json"
TG_API = "https://api.telegram.org/bot{}/{}"
APIFY_RUN = ("https://api.apify.com/v2/acts/"
             "apify~facebook-marketplace-scraper/run-sync-get-dataset-items")

MONTHLY_CAP = 800.0        # Apify results/month (free $5 credit)
MIN_COMPS = 3              # fewer real comps = no card
DEAL_MARGIN = 0.20         # spread/low_comp needed for FIRE DEAL
WATCH_MARGIN = 0.10        # threshold for WATCH
COSTS_PCT = 0.10           # transport/fees/detailing/surprises
BUFFER_PCT = 0.05          # uncertainty buffer
BUFFER_MIN = 25.0
FEE_PCT = 0.35             # your fee as a share of expected spread
FEE_MIN, FEE_MAX = 50.0, 1500.0
LIST_DISCOUNT = 0.05       # list just under the lowest comp to move fast
STALE_DAYS = 30            # comps older than this are ignored
MAX_ACTIVE = 5             # don't chase more deals than this at once
try:                        # verification knob; unset in normal operation
    MAX_ACTIVE = int(os.environ.get("FLIP_MAX_ACTIVE", "") or MAX_ACTIVE)
except ValueError:
    pass
HUB_RESULTS_CAP = 8        # per-hub-watch fetch cap per daily scan
RISK_WORDS = ("salvage", "check engine", "no title", "cracked", "broken",
              "not working", "parts only", "for parts", "torn", "missing", "junk")
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}

# ---------------- http ----------------
def http_json(url, payload=None, headers=None, timeout=30):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or UA)
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

# ---------------- telegram ----------------
def tg_token():
    tok = os.environ.get("FLIP_TG_TOKEN", "").strip()
    if tok.lower().startswith("bot"):
        tok = tok[3:].strip()
    return tok

def tg(method, payload):
    tok = tg_token()
    if not tok:
        return None
    return http_json(TG_API.format(tok, method), payload)

def tg_send(text, buttons=None):
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not tg_token() or not chat:
        print("[tg] not configured — card suppressed")
        return
    p = {"chat_id": chat, "text": text}
    if buttons:
        p["reply_markup"] = {"inline_keyboard": buttons}
    try:
        r = tg("sendMessage", p)
        if isinstance(r, dict) and r.get("ok"):
            mid = (r.get("result") or {}).get("message_id")
            print(f"[tg] card delivered message_id={mid}")
        else:
            print(f"[tg] send rejected: {str(r)[:200]}")
    except Exception as e:
        print("[tg] send failed:", e)

def tg_answer(cb_id, text):
    try:
        tg("answerCallbackQuery", {"callback_query_id": cb_id, "text": text})
    except Exception:
        pass

def tg_get_updates(offset):
    tok = tg_token()
    if not tok:
        return []
    try:
        url = TG_API.format(tok, "getUpdates") + "?timeout=0"
        resp = http_json(url, headers=UA)
    except Exception as e:
        print("[tg] getUpdates failed:", e)
        return []
    ups = resp.get("result", []) if isinstance(resp, dict) else []
    if not ups:
        return []
    ids = [int(u["update_id"]) for u in ups if isinstance(u, dict) and "update_id" in u]
    if not ids:
        return []
    stored = int(offset or 0)
    newest = max(ids)
    if stored > newest and stored - newest > 1000:
        stored = 0
    return [u for u in ups if int(u.get("update_id", -1)) >= stored]

# ---------------- state ----------------
def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default

def load_state():
    s = load_json(STATE_PATH, None) or {}
    s.setdefault("tg_offset", 0)
    s.setdefault("last_discovery_date", None)
    # Track each watch independently so a transient provider failure does not
    # suppress retries for the rest of the day or re-spend on successful watches.
    s.setdefault("last_discovery_by_watch", {})
    s.setdefault("last_comp_warning_date", None)
    s.setdefault("usage", {"month": None, "fetched": 0, "warned": False, "blocked": False})
    s.setdefault("seen", {})
    s.setdefault("deals", {})
    return s

def save_state(s):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(STATE_PATH, "w") as f:
        json.dump(s, f, indent=1)

# ---------------- hunt list: OpsHub first, file fallback ----------------
def load_hub_watches():
    url = os.environ.get("HUB_FETCH_URL", "").strip()
    secret = os.environ.get("HUB_WEBHOOK_SECRET", "").strip()
    if not url or not secret:
        return None
    try:
        # Older HUB_FETCH_URL values may include a token query parameter.
        # Strip it before the request; authenticate only with a header.
        parsed = urllib.parse.urlsplit(url)
        safe_query = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query)
                      if k.lower() != "token"]
        safe_url = urllib.parse.urlunsplit((
            parsed.scheme, parsed.netloc, parsed.path,
            urllib.parse.urlencode(safe_query), parsed.fragment))
        headers = {**UA, "x-ops-hub-token": secret}
        resp = http_json(safe_url, headers=headers, timeout=15)
        ws = resp.get("watches", []) if isinstance(resp, dict) else []
        out = []
        for w in ws:
            if not isinstance(w, dict) or not w.get("query"):
                continue
            try:
                mp = float(w.get("maxPrice") or 10**9)
            except (TypeError, ValueError):
                mp = 10**9
            out.append({"id": str(w.get("watchId") or "watch"),
                        "query": str(w.get("query")),
                        "city": str(w.get("city") or "miami"),
                        "max_price": mp,
                        "category": str(w.get("category") or "other"),
                        "results_cap": HUB_RESULTS_CAP})
        if not out:
            print("[hub] no usable watches returned — falling back to watches.json")
            return None
        print(f"[hub] using {len(out)} hub-managed watches")
        return out
    except Exception as e:
        print(f"[hub] watch fetch failed ({e}) — falling back to watches.json")
        return None

# ---------------- comps & pricing ----------------
def load_comps(watch_id):
    """Return only recent, dated completed-sale evidence for deal scoring.

    Asking/retail prices may be displayed as research context elsewhere, but
    they must never establish the market floor or trigger a DEAL/WATCH card.
    Missing, malformed, future-dated, stale, non-finite and non-positive
    observations are excluded conservatively.
    """
    data = load_json(COMPS_PATH, {})
    entry = (data.get("comps") or {}).get(watch_id) or {}
    out = []
    today = datetime.now(timezone.utc).date()
    for c in entry.get("comps", []):
        if not str(c.get("source", "")).strip().lower().endswith("_sold"):
            continue
        try:
            price = float(c["price"])
            d = datetime.strptime(str(c.get("date", "")), "%Y-%m-%d").date()
        except (KeyError, TypeError, ValueError):
            continue
        age_days = (today - d).days
        if not math.isfinite(price) or price <= 0 or age_days < 0 or age_days > STALE_DAYS:
            continue
        out.append((price, c.get("source", "?")))
    return out

def risk_flags(title):
    t = (title or "").lower()
    return [w for w in RISK_WORDS if w in t]

def price_deal(watch, asking, title):
    """REAL comps only -> honest broker math. Never guesses prices."""
    comps = load_comps(watch["id"])
    if len(comps) < MIN_COMPS:
        return None
    low = min(c[0] for c in comps)
    src = ", ".join(sorted({c[1] for c in comps}))
    flags = risk_flags(title)
    fee = min(FEE_MAX, max(FEE_MIN, FEE_PCT * max(low - asking, 0.0)))
    buffer = max(BUFFER_MIN, low * BUFFER_PCT)
    max_offer = round(low * (1 - COSTS_PCT) - fee - buffer, 2)
    est_list = round(low * (1 - LIST_DISCOUNT), 2)
    spread = round(low - asking, 2)
    margin = (spread / low) if low > 0 else 0.0
    tier = "PASS"
    if not flags and margin >= DEAL_MARGIN:
        tier = "DEAL"
    elif not flags and margin >= WATCH_MARGIN:
        tier = "WATCH"
    return {"low": round(low, 2), "src": src, "n": len(comps),
            "max_offer": max_offer, "est_list": est_list, "spread": spread,
            "fee": round(fee, 2), "margin": round(margin, 3),
            "tier": tier, "flags": flags}

# ---------------- cards ----------------
def seller_draft(title):
    return ('Hi! Is the ' + title + ' still available? I connect sellers with '
            'serious local buyers - if it is still there, may I share your '
            'listing with a buyer who is hunting? Not buying it myself, and I '
            "won't repost your photos without your OK.")

def deal_card(watch, it, pr, tag=""):
    icon = "🔥" if pr["tier"] == "DEAL" else "🟡"
    lines = [
        f"{icon} {pr['tier']} — {it['title'][:60]} {tag}".rstrip(),
        f"Asking ${it['price']:,.0f} | Comps low ${pr['low']:,.0f} "
        f"({pr['n']} comps: {pr['src']})",
        f"MAX OFFER to seller: ${pr['max_offer']:,.0f}",
        f"Suggested list price: ${pr['est_list']:,.0f}",
        f"EST. spread ${pr['spread']:,.0f} ({pr['margin']*100:.0f}%) | "
        f"your fee ≈ ${pr['fee']:,.0f}",
        f"{it['url']}",
        "",
        "Draft to seller:",
        seller_draft(it['title'][:50]),
    ]
    if pr["flags"]:
        lines.insert(1, "⚠️ Risk: " + ", ".join(pr["flags"]))
    return "\n".join(lines)

def deal_buttons(did):
    return [[{"text": "✅ TAKEN", "callback_data": f"T|take:{did}"},
             {"text": "📞 CONTACTED", "callback_data": f"T|contacted:{did}"}],
            [{"text": "📤 POSTED", "callback_data": f"T|posted:{did}"}]]

# ---------------- OpsHub events ----------------
def hub_emit(ev_type, deal_id, payload):
    """Send one idempotent event to OpsHub; return True only after 2xx."""
    url = os.environ.get("HUB_URL", "").strip()
    secret = os.environ.get("HUB_WEBHOOK_SECRET", "").strip()
    if not url or not secret:
        return False
    kind = ev_type.split(".")[1]
    state = str(payload.get("status") or "")
    suffix = "found" if ev_type == "flip.deal_found" else kind
    if state:
        suffix += "-" + re.sub(r"[^a-z0-9_-]", "", state.lower())
    ev = {"schema_version": 1,
          "event_id": f"flip-{deal_id}-{suffix}",
          "type": ev_type, "source": "flip", "occurred_at": int(time.time())}
    ev.update(payload)
    try:
        body = json.dumps(ev).encode()
        mac = hmac.new(secret.encode(), body, hashlib.sha256)
        req = urllib.request.Request(
            url.rstrip("/") + "/ingest", data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "x-hub-signature-256": "sha256=" + mac.hexdigest()})
        with urllib.request.urlopen(req, timeout=15) as r:
            print(f"[hub] {ev_type} -> {r.status}")
            return 200 <= r.status < 300
    except Exception as e:
        print(f"[hub] {ev_type} failed (non-fatal): {e}")
        return False


def hub_sync_deals(state):
    """Backfill saved deals once, and retry incomplete syncs on later runs."""
    for deal_id, deal in (state.get("deals") or {}).items():
        base = {
            "deal_id": deal_id,
            "watch_id": deal.get("watch"),
            "title": deal.get("title", ""),
            "asking": deal.get("asking"),
            # Preserve original age; a backfill must not make an old deal look new.
            "occurred_at": int(deal.get("updated_ts") or deal.get("opened_ts") or time.time()),
        }
        if not deal.get("_hub_found_synced"):
            if hub_emit("flip.deal_found", deal_id, base):
                deal["_hub_found_synced"] = True

        status = str(deal.get("status") or "found").lower()
        if status == "found":
            continue
        if status in ("won", "lost"):
            event_type = "flip.deal_closed"
        elif status in ("taken", "contacted", "posted"):
            event_type = "flip.status_changed"
        else:
            continue
        if deal.get("_hub_status_synced") != status:
            payload = {**base, "status": status}
            if event_type == "flip.deal_closed":
                payload["price"] = deal.get("won_price")
            if hub_emit(event_type, deal_id, payload):
                deal["_hub_status_synced"] = status

# ---------------- deal statuses ----------------
NEXT = {
    "taken": "Next: message the seller with the probe draft. Press CONTACTED when sent.",
    "contacted": "Next: seller OK? Post your buyer listing, then press POSTED.",
    "posted": "Next: work buyer leads. Close with /won <price> or /lost.",
}

def set_status(state, did, status):
    d = state["deals"].get(did)
    if not d or d["status"] == status:
        return False
    d["status"] = status
    d["updated_ts"] = int(time.time())
    hub_emit("flip.status_changed", did,
             {"deal_id": did, "status": status, "watch_id": d.get("watch"),
              "title": d.get("title", ""), "asking": d.get("asking")})
    return True

def handle_callback(state, cb):
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    m = re.match(r"T\|(take|contacted|posted):(.+)", str(cb.get("data", "")))
    if not m or str(cb.get("message", {}).get("chat", {}).get("id", "")) != chat:
        return
    action, did = m.group(1), m.group(2)
    status = {"take": "taken", "contacted": "contacted", "posted": "posted"}[action]
    d = state["deals"].get(did)
    if not d:
        tg_answer(cb.get("id"), "Unknown deal — card may have expired.")
        return
    if d["status"] == status:
        tg_answer(cb.get("id"), "Already " + status)
        return
    if set_status(state, did, status):
        tg_answer(cb.get("id"), "Logged: " + status)
        tg_send(f"✅ {d['title'][:40]} → {status.upper()}\n{NEXT[status]}\n"
                f"OpsHub registers this and manages follow-up reminders.")

def pick_active(state, did=None):
    act = {k: d for k, d in state["deals"].items()
           if d["status"] not in ("won", "lost")}
    if did:
        return did if did in act else None
    if len(act) == 1:
        return next(iter(act))
    if act:
        return max(act, key=lambda k: act[k].get("updated_ts", 0))
    return None

def close_deal(state, parts, outcome):
    did, price = None, None
    for p in parts[1:]:
        try:
            price = float(p.replace("$", "").replace(",", ""))
        except ValueError:
            did = p
    did = pick_active(state, did)
    if not did:
        tg_send("Nothing to close (or several active — /status lists them).")
        return
    d = state["deals"][did]
    d["status"] = outcome
    d["updated_ts"] = int(time.time())
    if outcome == "won" and price is not None:
        d["won_price"] = price
    hub_emit("flip.deal_closed", did,
             {"deal_id": did, "status": outcome, "price": price,
              "watch_id": d.get("watch"), "title": d.get("title", ""),
              "asking": d.get("asking")})
    if outcome == "won":
        tg_send(f"🏁 WON — {d['title'][:40]} at ${price:,.0f}."
                f"\nOpsHub logs the P&L under flipping.")
    else:
        tg_send(f"➖ LOST — {d['title'][:40]} logged. Comps stay. Next.")

def handle_command(state, msg):
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if str(msg.get("chat", {}).get("id", "")) != chat:
        return
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return
    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    if cmd == "/status":
        act = [d for d in state["deals"].values()
               if d["status"] not in ("won", "lost")]
        u = state["usage"]
        lines = [f"🤝 Flip Broker — {len(act)} active / {len(state['deals'])} total",
                 f"Apify this month: {u['fetched']}/{int(MONTHLY_CAP)}"]
        for d in act[:8]:
            lines.append(f"• {d['title'][:32]} — {d['status']} (${d.get('asking', 0):,.0f})")
        tg_send("\n".join(lines))
    elif cmd == "/won":
        close_deal(state, parts, "won")
    elif cmd == "/lost":
        close_deal(state, parts, "lost")

# ---------------- discovery (Apify) ----------------
def apify_search(watch, cap):
    tok = os.environ.get("APIFY_TOKEN", "").strip()
    if not tok:
        print("[apify] no APIFY_TOKEN — discovery skipped")
        return None
    url = ("https://www.facebook.com/marketplace/"
           + watch["city"] + "/search?query="
           + urllib.parse.quote(watch["query"]))
    req_url = APIFY_RUN + "?token=" + urllib.parse.quote(tok) + "&timeout=480"
    # The actor's INPUT_SCHEMA requires `startUrls` (array of {url}); sending
    # `urls` made every run return HTTP 400 and discovery silently yield 0.
    try:
        items = http_json(req_url,
                          payload={"startUrls": [{"url": url}],
                                   "resultsLimit": int(cap)},
                          timeout=540)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:400]
        except Exception:
            pass
        print(f"[apify] {watch['id']} run failed: HTTP {e.code} — {body}")
        return None
    except Exception as e:
        print(f"[apify] {watch['id']} run failed: {e}")
        return None
    if isinstance(items, dict):
        print(f"[apify] {watch['id']} unexpected payload: {str(items)[:200]}")
        return []
    return items if isinstance(items, list) else []

def parse_item(it):
    if not isinstance(it, dict):
        return None
    # This actor emits listingUrl/id and marketplace_listing_title; older
    # builds and the docs used posting_url/listing_id. Accept both, otherwise
    # every real listing is discarded as unparseable.
    url = (it.get("listingUrl") or it.get("posting_url")
           or it.get("url") or "")
    if not url:
        return None
    if it.get("is_sold") or it.get("is_pending") or it.get("is_hidden"):
        return None
    price = it.get("listing_price")
    if isinstance(price, dict):
        price = price.get("amount", price.get("price"))
    if price is None:
        price = it.get("price")
    if price is None:
        price = it.get("min_listing_price") or it.get("strikethrough_price")
    if isinstance(price, str):
        m = re.search(r"[\d,]+(?:\.\d+)?", price)
        if not m:
            return None
        price = float(m.group().replace(",", ""))
    try:
        price = float(price)
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None
    title = (it.get("marketplace_listing_title") or it.get("custom_title")
             or it.get("title") or "")
    did = str(it.get("id") or it.get("listing_id")
              or hashlib.md5(url.encode()).hexdigest()[:16])
    loc = it.get("location")
    city = ""
    if isinstance(loc, dict):
        city = loc.get("city") or (loc.get("reverse_geocode") or {}).get("city") or ""
    return {"id": did, "title": title or "Untitled listing", "price": price,
            "url": url.split("?")[0], "city": city}

def process_listing(state, w, p):
    if p["id"] in state["deals"]:
        return  # known deal — never re-card or reset its status
    seen = state["seen"]
    old = seen.get(p["id"])
    if p["price"] > float(w.get("max_price", 10**9)):
        return
    pr = price_deal(w, p["price"], p["title"])
    if pr is None:
        # no real comps for this watch -> can't price it, don't card
        seen[p["id"]] = {"w": w["id"], "p": p["price"],
                         "t": int(time.time()), "card": False, "nocomp": True}
        return
    tag = ""
    if old:
        dropped = old["p"] > 0 and p["price"] <= old["p"] * 0.9
        if not dropped or old.get("card") or pr["tier"] == "PASS":
            return
        tag = "💸 PRICE DROP"
    else:
        if pr["tier"] == "PASS":
            seen[p["id"]] = {"w": w["id"], "p": p["price"],
                             "t": int(time.time()), "card": False}
            return
        active = sum(1 for d in state["deals"].values()
                     if d["status"] not in ("won", "lost"))
        if active >= MAX_ACTIVE:
            return
    seen[p["id"]] = {"w": w["id"], "p": p["price"], "t": int(time.time()), "card": True}
    state["deals"][p["id"]] = {"watch": w["id"], "title": p["title"],
                               "asking": p["price"], "status": "found",
                               "opened_ts": int(time.time()),
                               "updated_ts": int(time.time())}
    tg_send(deal_card(w, p, pr, tag), deal_buttons(p["id"]))
    hub_emit("flip.deal_found", p["id"],
             {"deal_id": p["id"], "watch_id": w["id"], "title": p["title"],
              "asking": p["price"], "low_comp": pr["low"],
              "max_offer": pr["max_offer"], "est_list": pr["est_list"],
              "est_spread": pr["spread"], "city": p.get("city", ""), "url": p["url"]})
    print(f"[deal] {pr['tier']} {p['title'][:40]} asking {p['price']}")

def discovery(state, watches, force=False):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    by_watch = state.setdefault("last_discovery_by_watch", {})
    # Per-watch markers are authoritative. Do not trust the legacy global
    # date gate: older runs could set it even when every provider call failed.
    u = state["usage"]
    if u["month"] != today[:7]:
        u["month"], u["fetched"] = today[:7], 0
        u["warned"], u["blocked"] = False, False
    if u["fetched"] >= MONTHLY_CAP:
        if not u["blocked"]:
            u["blocked"] = True
            tg_send(f"🛑 Apify cap {int(MONTHLY_CAP)} reached — discovery paused "
                    f"until next month. Buttons and commands still work.")
        return
    print(f"[scan] discovery: {len(watches)} watches, "
          f"budget {u['fetched']}/{int(MONTHLY_CAP)}")
    # Report missing trustworthy pricing evidence independently of provider
    # success, so stale/asking-only comps are visible even on failed scans.
    no_comp_watches = [
        str(w.get("id") or "") for w in watches
        if not load_comps(str(w.get("id") or ""))
    ]
    if no_comp_watches:
        warning = (f"[warn] {len(no_comp_watches)} watch(es) have no fresh sold comps "
                   f"and cannot be priced: {', '.join(no_comp_watches)}. "
                   "Refresh comps.json with at least 3 recent comparable completed sales per watch.")
        print(warning)
        if state.get("last_comp_warning_date") != today:
            tg_send("⚠️ Flip Broker: some active watches have no fresh completed-sale comps, "
                    "so listings will be skipped rather than priced with stale or asking-only data.\\n"
                    + ", ".join(no_comp_watches)
                    + "\\nRefresh comps.json with at least 3 recent comparable completed sales per watch.")
            state["last_comp_warning_date"] = today
    attempted = 0
    succeeded = 0
    for w in watches:
        wid = str(w.get("id") or "")
        if not force and by_watch.get(wid) == today:
            print(f"[scan] {wid}: already scanned today — skipping")
            continue
        if u["fetched"] >= MONTHLY_CAP:
            tg_send("🛑 Apify cap reached mid-scan — remaining watches skipped.")
            break
        attempted += 1
        items = apify_search(w, w.get("results_cap", 8))
        if items is None:
            print(f"[scan] {wid}: provider failed — will retry on the next scheduled poll")
            continue
        # An empty list is a successful scan; None means the provider failed.
        by_watch[wid] = today
        succeeded += 1
        u["fetched"] += len(items)
        seen_before = len(state["seen"])
        parsed = 0
        for it in items:
            p = parse_item(it)
            if p:
                parsed += 1
                process_listing(state, w, p)
        print(f"[scan] {w['id']}: {len(items)} items, {parsed} parsed, "
              f"{len(state['seen']) - seen_before} newly seen, "
              f"{len(state['deals'])} deals tracked")
        if items and parsed == 0:
            sample = items[0]
            keys = sorted(sample.keys()) if isinstance(sample, dict) else type(sample).__name__
            print(f"[scan] {w['id']}: NOTHING PARSED — item keys={keys} "
                  f"sample={str(sample)[:300]}")
        if not u["warned"] and u["fetched"] >= MONTHLY_CAP * 0.8:
            u["warned"] = True
            tg_send(f"⚠️ Apify budget at {u['fetched']}/{int(MONTHLY_CAP)} (80%).")
        time.sleep(2)
        # Track watches with no comps — they will never card, warn once
        if w["id"] not in no_comp_watches and not load_comps(w["id"]):
            no_comp_watches.append(w["id"])
    if no_comp_watches:
        warning = (f"[warn] {len(no_comp_watches)} watch(es) have no fresh comps "
                   f"and cannot be priced: {', '.join(no_comp_watches)}. "
                   "Refresh comps.json (at least 3 recent comparable prices per watch).")
        print(warning)
        if state.get("last_comp_warning_date") != today:
            tg_send("⚠️ Flip Broker: some active watches have no fresh comps, so "
                    "listings will be skipped rather than priced with stale data.\n"
                    + ", ".join(no_comp_watches)
                    + "\nRefresh comps.json with at least 3 recent comparable prices per watch.")
            state["last_comp_warning_date"] = today
    # Only close the daily discovery window when every configured watch
    # has a successful result for today. Failed watches remain retryable.
    if all(by_watch.get(str(w.get("id") or "")) == today for w in watches):
        state["last_discovery_date"] = today
    else:
        state["last_discovery_date"] = None
    print(f"[scan] completed {succeeded}/{attempted} attempted watches; "
          f"{sum(1 for w in watches if by_watch.get(str(w.get('id') or '')) == today)}/{len(watches)} "
          "watches successful today")

# ---------------- main ----------------
def main():
    state = load_state()
    for u in tg_get_updates(state["tg_offset"]):
        state["tg_offset"] = int(u.get("update_id", state["tg_offset"])) + 1
        if "callback_query" in u:
            handle_callback(state, u["callback_query"])
        elif "message" in u:
            handle_command(state, u["message"])
    watches = load_hub_watches()
    if watches is None:
        watches = load_json(WATCHES_PATH, {}).get("watches", [])
        if watches:
            print(f"[file] using {len(watches)} watches.json watches")
    if watches:
        force = os.environ.get("FLIP_FORCE_DISCOVERY", "").strip().lower() in ("1", "true", "yes")
        discovery(state, watches, force)
    # The hub event ledger is authoritative for the dashboard. Backfill deals
    # already in state.json and retry any sync that previously failed.
    hub_sync_deals(state)
    save_state(state)
    print(f"[done] seen={len(state['seen'])} deals={len(state['deals'])} "
          f"usage={state['usage']['fetched']}/{int(MONTHLY_CAP)}")

if __name__ == "__main__":
    main()
