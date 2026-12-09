# 🤝 Flip Broker

> Finds underpriced listings on Facebook Marketplace, checks them against real
> comps, and sends cards through the shared Telegram bot. OpsHub owns the inbound
> webhook and routes button actions back to this engine. You never buy inventory —
> you source deals: lock the seller, advertise only with permission, find the buyer,
> and collect an agreed spread or fee.

## The model

1. Engine scans Marketplace daily for your watches
2. New underpriced listing → 🔥 card with:
   - listing facts + COMP-BASED math (never LLM-guessed):
     MAX SELLER OFFER · SUGGESTED LIST PRICE · EST. SPREAD
   - seller probe draft (availability + permission, never auto-sent)
3. You press buttons — OpsHub records the transition first, then the engine
   applies it on its next run. Only these moves are accepted:
   ✅ TAKEN → 📞 CONTACTED SELLER → 📤 POSTED → /won <price> or /lost
   A repeated press changes nothing; a skipped or backwards press is refused.
   Every deal-found event now carries the sold-comp evidence and the seller
   draft, so OpsHub can show and recompute them without a marketplace call.
4. Every status change → signed event to OpsHub →
   hub registers the deal + auto-sets follow-up reminders (48h after CONTACTED)
5. Buyer commits via written sourcing/fee agreement — collect the spread/fee

## Buttons — what triggers what

| You press | Engine does | OpsHub does |
|---|---|---|
| ✅ TAKEN | locks deal as pursued | registers deal, next-action set |
| 📞 CONTACTED | waits on seller | **48h follow-up reminder** auto-set |
| 📤 POSTED | waits on buyer lead | follow-up reminder on your listing |
| `/won <price>` or `/lost` | closes deal | outcome logged → flips P&L in digest |

OpsHub receives Telegram button callbacks through its webhook and sends an
action-only `opshub.flip` repository dispatch. The engine applies that action
without running Marketplace discovery. The legacy `getUpdates` poller is
disabled in the shared-bot workflow (`FLIP_LEGACY_TELEGRAM_POLLING=false`).

The 15-minute scheduled workflow is separately gated by
`FLIP_SCHEDULE_APPROVED=true`. When explicitly enabled, it polls and applies the
once-daily per-watch Apify discovery guard (800 results/month, warning at 80%).
Manual workflow runs skip Marketplace discovery by default. Set
`run_discovery=true` to opt in to a normal scan, or
`force_discovery=true` to deliberately bypass the once-daily guard. OpsHub
repository-dispatch events are action-only; an empty or malformed dispatch never
starts discovery. This keeps accidental dashboard/Telegram actions from using
Apify credits.
The request size is clamped to the remaining result allowance; failed watches
remain eligible for retry. This is a result-count guard, not a dollar/CU spend
cap: Apify actor pricing and free credits can change, so keep the schedule
disabled until an account spending limit and a zero-overage budget are in place.

## Files

| File | Purpose |
|---|---|
| `flip_broker.py` | The entire engine (stdlib only) |
| `watches.json` | Your hunts: term, FB search URL, max price, result cap |
| `comps.json` | Real sold/asking prices per watch — YOU keep fresh |
| `data/state.json` | Seen listings, deal statuses, Telegram offset, usage counter |
| `.github/workflows/flip.yml` | 15-min schedule (approval-gated), manual and OpsHub action dispatch |

## Setup from zero

1. Create the repo and add the project files.
2. OpsHub owns the inbound Telegram webhook. Reuse the existing
   `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` Actions secrets for outbound
   notifications. Do not create a second bot or enable `getUpdates` polling;
   the workflow explicitly sets `FLIP_LEGACY_TELEGRAM_POLLING=false`.
3. Configure the existing Actions secrets:
   - `TELEGRAM_BOT_TOKEN` — shared bot token for outbound messages
   - `TELEGRAM_CHAT_ID` — operator chat ID
   - `APIFY_TOKEN` — Apify API token (required only when discovery is run)
   - `HUB_URL` — OpsHub Convex HTTP origin
   - `HUB_FETCH_URL` — the same origin plus `/flipwatches`, with **no token query parameter**
   - `HUB_WEBHOOK_SECRET` — the OpsHub shared key; the code sends it as
     `x-ops-hub-token` for `/flipwatches` and as the signed ingest credential.
     Never put this value in a URL or query string.
4. Keep `FLIP_SCHEDULE_APPROVED` unset for the zero-spend default. Setting it
   to `true` enables recurring 15-minute runs that may use Apify. Manual
   `force_discovery` can bypass the daily guard and consume additional usage;
   use it only deliberately, after checking the Apify account spend limit.
5. Edit `watches.json` or manage watches through OpsHub. A manual run without
   an action payload can perform discovery, so do not trigger it casually.

## Budget rules

- The engine caps Apify result usage at 800 results/month, split across watches.
- Provider free credits and actor pricing can change; a result cap is not a dollar spend cap.
- Set an Apify account spending limit and overage protection before any discovery run.
- Keep `FLIP_SCHEDULE_APPROVED` unset by default. The project does not assume a paid monthly budget.

## Comps are the whole system

Garbage comps = fake spreads. 3–5 completed-sale prices per watch in `comps.json`,
refresh monthly. Deal scoring ignores sources not explicitly tagged with a `_sold`
suffix; retail and asking prices are not proof of realized sale value. Expired
comps are intentionally rejected; do not extend dates or invent prices to force
cards. Match model, storage, condition and included accessories. Every card
shows the sold-comp source + date. MAX OFFER =
lowest comp − 10% costs − target fee − buffer (constants in flip_broker.py).

## Optional eBay market-data integration

The optional eBay Browse API connector enriches deal cards with active fixed-price
asking context only. It requires an eBay developer application and these optional
GitHub Actions secrets:

- `EBAY_CLIENT_ID` — eBay Application ID (App ID)
- `EBAY_CLIENT_SECRET` — eBay Certificate ID (Cert ID)
- `EBAY_MARKETPLACE_ID` — optional; defaults to `EBAY_US`
- `EBAY_CURRENCY` — optional; defaults to `USD`

The broker fetches a small active fixed-price sample once per watch scan and
shows its minimum/median only as market context. It does not change deal tiers,
maximum offers or spread calculations. If credentials are absent or the API
fails, Facebook discovery and sold-comp scoring continue unchanged.

Browse results must be labelled **asking prices** and must never enter sold-price
scoring. eBay Marketplace Insights can provide completed-sale history, but it is
a limited-release API and must not be assumed available until eBay approves the
application. Until then, keep verified completed-sale records in `comps.json`.

## Warnings

- Sellers must consent before you advertise their listing/photos
- Cars/houses may need licensing in some states — start with ordinary goods
- Spread is an ESTIMATE until a buyer commits in writing

## Troubleshooting

| Symptom | Fix |
|---|---|
| Button press not registering | Next poll is ≤15 min — check the Actions log |
| No card but run green | No new underpriced listings — or cap hit (log says) |
| 401 from Telegram | Wrong `FLIP_TG_TOKEN` |
| 400 from Telegram | `TELEGRAM_CHAT_ID` must be numeric |
| Apify 4xx | Wrong `APIFY_TOKEN`, or actor name changed |
| Everything PASS | comps.json spelling doesn't match listing titles |
