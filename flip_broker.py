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
import os, re, json, time, hmac, hashlib, math, base64, statistics, urllib.request, urllib.error, urllib.parse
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
STALE_LISTING_DAYS = 30    # stale marketplace listings are not cards
SUPPORTED_CURRENCIES = {"USD"}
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
        # Telegram confirms all updates below the supplied offset. Persisted
        # state therefore prevents old callbacks/messages from filling the queue.
        url = TG_API.format(tok, "getUpdates") + "?timeout=0"
        if int(offset or 0) > 0:
            url += "&offset=" + str(int(offset))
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
    if not url:
        return None
    try:
        # Move legacy query-string credentials into a header and remove them
        # from the URL so they cannot leak into logs or proxy histories.
        secret = os.environ.get("HUB_WEBHOOK_SECRET", "").strip()
        parts = urllib.parse.urlsplit(url)
        query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
                 if k.lower() != "token"]
        safe_url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path,
                                             urllib.parse.urlencode(query), parts.fragment))
        headers = dict(UA)
        if secret:
            headers["x-ops-hub-token"] = secret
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

def comps_evidence(watch_id):
    """Return the stored comp records verbatim so OpsHub can audit them.

    This decides nothing. Freshness and sold-only filtering still happen in
    load_comps() and again in OpsHub. Asking prices are included with their
    source so the dashboard can show why they were rejected.
    """
    data = load_json(COMPS_PATH, {})
    entry = (data.get("comps") or {}).get(watch_id) or {}
    out = []
    for c in entry.get("comps", []):
        if not isinstance(c, dict):
            continue
        out.append({"price": c.get("price"), "source": str(c.get("source", "")),
                    "date": str(c.get("date", "")), "condition": str(c.get("condition", "")),
                    "note": str(c.get("note", ""))[:160]})
    return out[:40]

def risk_flags(title):
    t = (title or "").lower()
    return [w for w in RISK_WORDS if w in t]

def title_matches_watch(watch, title):
    """Conservative identity check: reject obvious adjacent models/accessories."""
    t = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    q = (watch.get("query") or "").lower()
    if "playstation 5" in q or "ps5" in q:
        return (bool(re.search(r"\b(?:ps5|playstation 5)\b", t))
                and not re.search(r"\b(?:ps3|playstation 3|ps4|playstation 4)\b", t)
                and not (re.search(r"\bgames?\b", t)
                         and not re.search(r"\b(?:console|system|disc edition|digital edition)\b", t)))
    if "xbox series x" in q:
        return (bool(re.search(r"\bxbox series x\b", t))
                and not re.search(r"\bxbox series s\b", t)
                and not (re.search(r"\bgames?\b", t)
                         and not re.search(r"\b(?:console|system)\b", t)))
    if "macbook air m1" in q:
        return bool(re.search(r"\bmacbook air\b", t) and re.search(r"\bm1\b", t))
    # Generic watch: require all meaningful query terms to be present.
    terms = [x for x in re.findall(r"[a-z0-9]+", q) if len(x) > 1]
    return bool(terms) and all(x in t for x in terms)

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

# ---------------- optional eBay active-market context ----------------
_EBAY_TOKEN = None
_EBAY_TOKEN_EXPIRES = 0

def ebay_active_asking(watch, limit=10):
    """Return active eBay asking-price context only; never feeds sold-comp scoring.

    Disabled unless both application credentials are configured. eBay Browse
    API access is optional and its availability/rate limits are controlled by eBay.
    """
    global _EBAY_TOKEN, _EBAY_TOKEN_EXPIRES
    app_id = os.environ.get("EBAY_CLIENT_ID", "").strip()
    cert_id = os.environ.get("EBAY_CLIENT_SECRET", "").strip()
    if not app_id or not cert_id:
        return None
    try:
        now = time.time()
        if not _EBAY_TOKEN or now >= _EBAY_TOKEN_EXPIRES - 60:
            basic = base64.b64encode(f"{app_id}:{cert_id}".encode()).decode()
            body = urllib.parse.urlencode({
                "grant_type": "client_credentials",
                "scope": "https://api.ebay.com/oauth/api_scope",
            }).encode()
            req = urllib.request.Request(
                "https://api.ebay.com/identity/v1/oauth2/token",
                data=body,
                headers={"Authorization": "Basic " + basic,
                         "Content-Type": "application/x-www-form-urlencoded",
                         "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=20) as response:
                token_data = json.loads(response.read().decode())
            _EBAY_TOKEN = token_data["access_token"]
            _EBAY_TOKEN_EXPIRES = now + int(token_data.get("expires_in", 7200))
        marketplace = os.environ.get("EBAY_MARKETPLACE_ID", "EBAY_US").strip() or "EBAY_US"
        currency = os.environ.get("EBAY_CURRENCY", "USD").strip().upper() or "USD"
        query = urllib.parse.urlencode({"q": watch.get("query", ""), "limit": int(limit),
                                        "filter": "buyingOptions:{FIXED_PRICE}"})
        url = "https://api.ebay.com/buy/browse/v1/item_summary/search?" + query
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + _EBAY_TOKEN,
            "Accept": "application/json",
            "X-EBAY-C-MARKETPLACE-ID": marketplace,
        })
        with urllib.request.urlopen(req, timeout=20) as response:
            payload = json.loads(response.read().decode())
        prices = []
        for item in (payload.get("itemSummaries") or []):
            if not isinstance(item, dict) or not title_matches_watch(watch, item.get("title", "")):
                continue
            price = item.get("price") or {}
            if str(price.get("currency", "")).upper() != currency:
                continue
            try:
                value = float(price.get("value"))
            except (TypeError, ValueError):
                continue
            if value > 0:
                prices.append(value)
        if not prices:
            return None
        prices.sort()
        return {"count": len(prices), "min": round(prices[0], 2),
                "median": round(statistics.median(prices), 2),
                "currency": currency, "marketplace": marketplace,
                "source": "eBay Browse active listings (asking only)"}
    except Exception as e:
        print(f"[ebay] active asking context unavailable for {watch.get('id')}: {e}")
        return None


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
        f"Asking ${it['price']:,.0f} | Sold comps low ${pr['low']:,.0f} "
        f"({pr['n']} sold comps: {pr['src']})",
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
    ebay = pr.get("ebay_active")
    if ebay:
        lines.insert(2, f"eBay active asking only: min ${ebay['min']:,.0f} / "
                    f"median ${ebay['median']:,.0f} ({ebay['count']} matches; "
                    "NOT sold comps)")
    return "\n".join(lines)

def deal_buttons(did):
    return [[{"text": "✅ TAKEN", "callback_data": f"T|take:{did}"},
             {"text": "📞 CONTACTED", "callback_data": f"T|contacted:{did}"}],
            [{"text": "📤 POSTED", "callback_data": f"T|posted:{did}"}]]

# ---------------- OpsHub events ----------------
def hub_ingest_url(base_url):
    """Resolve the OpsHub Worker base URL or its exact /ingest endpoint."""
    parts = urllib.parse.urlsplit(str(base_url or "").strip())
    if parts.scheme not in ("https", "http") or not parts.netloc:
        raise ValueError("HUB_URL must be an absolute HTTP(S) OpsHub Worker URL")
    path = parts.path.rstrip("/")
    if path.endswith("/ingest"):
        path = path[:-len("/ingest")].rstrip("/")
    if path:
        raise ValueError("HUB_URL must be the Worker base URL, not a dashboard or API subpath")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, "/ingest", "", ""))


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
    endpoint = ""
    try:
        endpoint = hub_ingest_url(url)
        body = json.dumps(ev).encode()
        mac = hmac.new(secret.encode(), body, hashlib.sha256)
        req = urllib.request.Request(
            endpoint, data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "User-Agent": "ParadisLabs-BusinessFlip/1.0 (+https://github.com/ParadisLabs/business-flip-)",
                     "x-hub-signature-256": "sha256=" + mac.hexdigest()})
        with urllib.request.urlopen(req, timeout=15) as r:
            print(f"[hub] {ev_type} -> {r.status}")
            return 200 <= r.status < 300
    except urllib.error.HTTPError as e:
        response_body = ""
        try:
            response_body = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        response_body = response_body.replace(secret, "[redacted]")[:300]
        target = urllib.parse.urlsplit(endpoint or url)
        print(f"[hub] {ev_type} failed: HTTP {e.code} at {target.netloc}{target.path} — {response_body}")
        return False
    except Exception as e:
        target = urllib.parse.urlsplit(endpoint or url)
        print(f"[hub] {ev_type} failed (non-fatal) at {target.netloc}{target.path}: {e}")
        return False


def hub_sync_deals(state):
    """Backfill saved deals once and retry incomplete syncs on later runs."""
    for deal_id, deal in (state.get("deals") or {}).items():
        base = {
            "deal_id": deal_id, "watch_id": deal.get("watch"),
            "title": deal.get("title", ""), "asking": deal.get("asking"),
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

ALLOWED_TRANSITIONS = {
    "found": ("taken", "lost"),
    "taken": ("contacted", "lost"),
    "contacted": ("posted", "lost"),
    "posted": ("won", "lost"),
    "won": (), "lost": (),
}
STATUS_ALIASES = {"take": "taken", "skip": "lost", "closed": "lost"}

def normalize_status(value):
    s = str(value or "").strip().lower()
    return STATUS_ALIASES.get(s, s or "found")

def can_transition(current, target):
    return normalize_status(target) in ALLOWED_TRANSITIONS.get(normalize_status(current), ())

def set_status(state, did, status):
    """Apply one valid transition. Returns True only when the state changed.

    Invalid moves are refused here as well as in OpsHub, so a direct dispatch
    or a repeated press can never skip or reverse a deal.
    """
    d = state["deals"].get(did)
    if not d:
        return False
    status = normalize_status(status)
    if d["status"] == status or not can_transition(d["status"], status):
        return False
    d["status"] = status
    d["updated_ts"] = int(time.time())
    hub_emit("flip.status_changed", did,
             {"deal_id": did, "status": status, "watch_id": d.get("watch"),
              "title": d.get("title", ""), "asking": d.get("asking")})
    return True

def handle_hub_dispatch(state, payload):
    """Apply an authenticated OpsHub action without Telegram polling."""
    if not isinstance(payload, dict):
        return False
    if payload.get("action") == "sync_deals":
        print("[hub] accepted no-discovery saved-deal sync")
        return True
    if payload.get("action") != "deal_status":
        return False
    deal_id = str(payload.get("deal_id") or "").strip()
    action = str(payload.get("status") or "").lower()
    status = {"take": "taken", "contacted": "contacted", "posted": "posted",
              "taken": "taken"}.get(action)
    if not deal_id or not status or deal_id not in (state.get("deals") or {}):
        print("[hub] ignored invalid or unknown deal action")
        return False
    current = (state.get("deals") or {}).get(deal_id, {}).get("status")
    if not can_transition(current, status):
        print(f"[hub] refused {current} -> {status} for {deal_id}")
        return False
    changed = set_status(state, deal_id, status)
    print(f"[hub] deal {deal_id}: {status} ({'updated' if changed else 'already set'})")
    return changed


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
    if not can_transition(d["status"], status):
        tg_answer(cb.get("id"), f"Not allowed: {d['status']} -> {status}")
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
    if not can_transition(state["deals"][did]["status"], outcome):
        tg_send(f"Cannot close a deal that is already {state['deals'][did]['status']}.")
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
        h = state.get("source_health") or {}
        lines = [f"🤝 Flip Broker — {len(act)} active / {len(state['deals'])} total",
                 f"Apify this month: {u['fetched']}/{int(MONTHLY_CAP)}",
                 f"Source: {h.get('ok', 0)} ok · {h.get('zero_results', 0)} zero · "
                 f"{h.get('failed', 0)} failed · {h.get('rejected_currency', 0)} non-USD"]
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
    raw_price = it.get("listing_price")
    currency = "USD"
    if isinstance(raw_price, dict):
        currency = str(raw_price.get("currency") or "USD").upper()
    elif it.get("currency"):
        currency = str(it.get("currency")).upper()
    if currency not in SUPPORTED_CURRENCIES:
        return None
    price = raw_price
    if isinstance(price, dict):
        price = price.get("amount", price.get("price"))
    if price is None:
        price = it.get("price")
    if price is None:
        price = it.get("min_listing_price") or it.get("strikethrough_price")
    if isinstance(price, str):
        cleaned = re.sub(r"[^0-9.\-]", "", price)
        try:
            price = float(cleaned)
        except ValueError:
            return None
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
    listed_at = None
    for key in ("creation_time", "creationTime", "listed_at", "listedAt"):
        if it.get(key) is not None:
            try:
                value = float(it[key])
                listed_at = int(value / 1000) if value > 10_000_000_000 else int(value)
            except (TypeError, ValueError):
                pass
            break
    if listed_at and int(time.time()) - listed_at > STALE_LISTING_DAYS * 86400:
        return None
    return {"id": did, "title": title or "Untitled listing", "price": price,
            "url": url.split("?")[0], "city": city, "currency": currency,
            "listed_at": listed_at}

def process_listing(state, w, p, market_context=None):
    if p.get("currency", "USD") not in SUPPORTED_CURRENCIES:
        return
    if p.get("listed_at") and int(time.time()) - int(p["listed_at"]) > STALE_LISTING_DAYS * 86400:
        return
    if p["id"] in state["deals"]:
        return  # known deal — never re-card or reset its status
    seen = state["seen"]
    old = seen.get(p["id"])
    if p["price"] > float(w.get("max_price", 10**9)):
        return
    if not title_matches_watch(w, p["title"]):
        print(f"[identity] rejected listing for {w['id']}: {p['title'][:80]}")
        return
    pr = price_deal(w, p["price"], p["title"])
    if pr is None:
        # no real comps for this watch -> can't price it, don't card
        seen[p["id"]] = {"w": w["id"], "p": p["price"],
                         "t": int(time.time()), "card": False, "nocomp": True}
        return
    if market_context:
        pr["ebay_active"] = market_context
    tag = ""
    recovered_from_missing_comps = bool(old and old.get("nocomp"))
    if old and not recovered_from_missing_comps:
        dropped = old["p"] > 0 and p["price"] <= old["p"] * 0.9
        if not dropped or old.get("card") or pr["tier"] == "PASS":
            return
        tag = "💸 PRICE DROP"
    else:
        if pr["tier"] == "PASS":
            seen[p["id"]] = {"w": w["id"], "p": p["price"],
                             "t": int(time.time()), "card": False, "nocomp": False}
            return
        active = sum(1 for d in state["deals"].values()
                     if d["status"] not in ("won", "lost"))
        if active >= MAX_ACTIVE:
            return
        if recovered_from_missing_comps:
            tag = "📊 COMPS RESTORED"
    seen[p["id"]] = {"w": w["id"], "p": p["price"], "t": int(time.time()),
                     "card": True, "nocomp": False}
    state["deals"][p["id"]] = {"watch": w["id"], "title": p["title"],
                               "asking": p["price"], "status": "found",
                               "opened_ts": int(time.time()),
                               "updated_ts": int(time.time())}
    tg_send(deal_card(w, p, pr, tag), deal_buttons(p["id"]))
    hub_emit("flip.deal_found", p["id"],
             {"deal_id": p["id"], "watch_id": w["id"], "title": p["title"],
              "asking": p["price"], "currency": p.get("currency", "USD"),
              "low_comp": pr["low"], "sold_comps": pr["n"],
              "max_offer": pr["max_offer"], "est_list": pr["est_list"],
              "est_spread": pr["spread"], "city": p.get("city", ""),
              "url": p["url"], "listed_at": p.get("listed_at"),
              "comps_evidence": comps_evidence(w["id"]),
              "seller_message": seller_draft(p["title"][:50]),
              "max_offer_formula": "lowest sold comp - 10% costs - fee - buffer"})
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
                    "so listings will be skipped rather than priced with stale or asking-only data.\n"
                    + ", ".join(no_comp_watches)
                    + "\nRefresh comps.json with at least 3 recent comparable completed sales per watch.")
            state["last_comp_warning_date"] = today
    health = {"scanned_at": int(time.time()), "watches": len(watches), "ok": 0,
              "failed": 0, "zero_results": 0, "parsed": 0,
              "rejected_currency": 0, "stale": 0}
    successful_scans = 0
    for w in watches:
        wid = str(w.get("id") or "")
        if not force and by_watch.get(wid) == today:
            print(f"[scan] {wid}: already scanned today — skipping")
            continue
        remaining = int(MONTHLY_CAP - u["fetched"])
        if remaining <= 0:
            tg_send("🛑 Apify cap reached mid-scan — remaining watches skipped.")
            break
        requested = max(0, min(int(w.get("results_cap", HUB_RESULTS_CAP)), remaining))
        if requested <= 0:
            break
        items = apify_search(w, requested)
        if items is None:
            health["failed"] += 1
            print(f"[scan] {wid}: provider failed — will retry on the next scheduled poll")
            continue
        by_watch[wid] = today
        successful_scans += 1
        health["ok"] += 1
        if not items:
            health["zero_results"] += 1
        # One optional eBay Browse request per watch scan. Active asking prices
        # are display-only and cannot affect price_deal(), which uses sold comps.
        market_context = ebay_active_asking(w)
        u["fetched"] += len(items)
        seen_before = len(state["seen"])
        parsed = 0
        for it in items:
            if isinstance(it, dict):
                raw = it.get("listing_price")
                cur = (raw.get("currency") if isinstance(raw, dict) else it.get("currency")) or "USD"
                if str(cur).upper() not in SUPPORTED_CURRENCIES:
                    health["rejected_currency"] += 1
            p = parse_item(it)
            if p:
                parsed += 1
                health["parsed"] += 1
                process_listing(state, w, p, market_context=market_context)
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
    state["source_health"] = health
    # Only close the daily discovery window when every configured watch
    # has a successful result for today. Failed watches remain retryable.
    if all(by_watch.get(str(w.get("id") or "")) == today for w in watches):
        state["last_discovery_date"] = today
    else:
        state["last_discovery_date"] = None
    print(f"[scan] completed {successful_scans}/{len(watches)} successful watches; "
          f"{sum(1 for w in watches if by_watch.get(str(w.get('id') or '')) == today)}/{len(watches)} "
          "watches successful today")

# ---------------- main ----------------
def should_run_discovery(event_name, has_dispatch_action, run_discovery,
                         force_discovery, schedule_approved):
    """Fail closed: only an approved schedule or explicit manual opt-in may spend."""
    if has_dispatch_action:
        return False
    if event_name == "schedule":
        return bool(schedule_approved)
    if event_name == "workflow_dispatch":
        return bool(run_discovery or force_discovery)
    # Repository dispatches are action-only; pushes/PRs are validation-only.
    return False


def main():
    state = load_state()
    try:
        dispatch_payload = json.loads(os.environ.get("FLIP_DISPATCH_PAYLOAD", "{}") or "{}")
    except (TypeError, ValueError):
        dispatch_payload = {}
    # OpsHub folds extra payload keys into "meta" when a dispatch is wide.
    if isinstance(dispatch_payload, dict) and isinstance(dispatch_payload.get("meta"), dict):
        dispatch_payload = {**dispatch_payload["meta"],
                            **{k: v for k, v in dispatch_payload.items() if k != "meta"}}
    # An operator search is the only path that spends provider budget. It is
    # manual by construction: OpsHub sends it, or the owner runs discover.py.
    if isinstance(dispatch_payload, dict) and dispatch_payload.get("action") == "search":
        import discover
        result = discover.run_search(dispatch_payload, state=state)
        save_state(state)
        print("[search] " + json.dumps({k: result.get(k) for k in (
            "ok", "searched", "provider_called", "provider", "error")}))
        return
    try:
        search_env = json.loads(os.environ.get("FLIP_SEARCH_JSON", "") or "{}")
    except (TypeError, ValueError):
        search_env = {}
    if isinstance(search_env, dict) and str(search_env.get("query") or "").strip():
        import discover
        result = discover.run_search(search_env, state=state)
        save_state(state)
        print("[search] " + json.dumps({k: result.get(k) for k in (
            "ok", "searched", "provider_called", "provider", "error")}))
        return
    handle_hub_dispatch(state, dispatch_payload)
    has_dispatch_action = isinstance(dispatch_payload, dict) and bool(dispatch_payload.get("action"))
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    force = os.environ.get("FLIP_FORCE_DISCOVERY", "").strip().lower() in ("1", "true", "yes")
    run_discovery = os.environ.get("FLIP_RUN_DISCOVERY", "").strip().lower() in ("1", "true", "yes")
    schedule_approved = os.environ.get("FLIP_SCHEDULE_APPROVED", "").strip().lower() == "true"
    # OpsHub owns the single Telegram webhook. Legacy long-polling is opt-in
    # only and stays disabled in the shared-bot production workflow.
    if os.environ.get("FLIP_LEGACY_TELEGRAM_POLLING", "false").strip().lower() in ("1", "true", "yes"):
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
    if watches and should_run_discovery(
        event_name, has_dispatch_action, run_discovery, force, schedule_approved
    ):
        discovery(state, watches, force)
    elif has_dispatch_action:
        print("[hub] action-only dispatch: skipping marketplace discovery")
    elif watches:
        print("[scan] discovery skipped: manual opt-in or schedule approval required; no Apify calls made")
    hub_sync_deals(state)
    save_state(state)
    print(f"[done] seen={len(state['seen'])} deals={len(state['deals'])} "
          f"usage={state['usage']['fetched']}/{int(MONTHLY_CAP)}")

if __name__ == "__main__":
    main()
