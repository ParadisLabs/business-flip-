# Discovery sources, credentials and spend limits

Checked 2026-12-10. No new subscription, no credit purchase and no recurring
paid scan was added.

## 1. Credentials that already exist

| Where | Name | State | Used for |
|---|---|---|---|
| this repo (Actions secrets) | `APIFY_TOKEN` | present | the Marketplace actor, manual searches only |
| this repo (Actions secrets) | `HUB_URL`, `HUB_FETCH_URL`, `HUB_WEBHOOK_SECRET`, `HUB_GITHUB_TOKEN` | present | OpsHub sync and events |
| this repo (Actions secrets) | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `FLIP_TG_TOKEN` | present | alerts |

Not present and **not required**: `EBAY_CLIENT_ID`, `EBAY_CLIENT_SECRET` (the eBay
asking-price context is optional and disabled when they are empty).

Organisation-level secrets exist but this token may not list them
(`Resource not accessible by personal access token`). Everything the engine
needs is already at repository level, so no new credential was requested.

## 2. The Apify actor: configuration and free tier

* Actor: the Facebook Marketplace scraper reached through the run API with
  `startUrls: [{url}]` and `resultsLimit` (the field the actor accepts; sending
  `urls` used to produce HTTP 400).
* Price model: pay per event, roughly **$2.60–$6.20 per 1,000 listings**
  depending on the actor and plan, with proxies included.
* Free plan: **$5 of usage credit each month**, which is about 800 listings.
  That is exactly why `MONTHLY_CAP = 800`.
* A run has a start event as well, so the cap bounds results, not the number of
  runs. The operator-facing ceiling is therefore two limits together:
  * at most `results_cap` per search (default 12, hard maximum 40);
  * `MONTHLY_CAP = 800` results per month, shared with scheduled discovery.
* Verified on 2026-12-10 with a real manual search: 12 requested, 12 returned,
  usage moved from 4 to 16 of 800.

### What is deliberately switched off

* No cron spend: the scheduled job needs `FLIP_SCHEDULE_APPROVED=true`.
* No automatic re-run after a failure beyond the normal retry of that run.
* No credit purchase, no plan change, no new actor subscription.

If the $5 credit is exhausted, `provider_status()` reports `budget_exhausted`
and no request is made. The owner tops up or waits for next month.

## 3. Facebook Marketplace: the two separate actions

| Action | What happens | What is collected |
|---|---|---|
| **Open a Marketplace search** | `facebook-marketplace-session` builds `https://www.facebook.com/marketplace/<city>/search?query=<q>` for the owner's own browser. | nothing |
| **Import a listing** | the owner pastes a listing URL, title and asking price into OpsHub. | only those fields |

The engine never asks for a Facebook password, never reads cookies, never solves
a CAPTCHA and never crawls a logged-in page. Automated collection from
Marketplace needs Meta's express written permission; that permission is not
assumed here.

An imported listing stays **unpriced** until at least three fresh completed-sale
comps exist. An asking price is never used as sold-price evidence.

## 4. Can the OpsHub browser runner host a signed-in research session?

Partly, and not by collecting credentials.

`opshub/worker/browser.mjs` is a client for the ParadisLabs Browser Runner: a
Node service that drives Chromium with Playwright. Its own rules already match
what this task requires:

* passwords and MFA codes are refused by every function;
* "signed in" is only recorded when the runner observes the real page;
* sessions are isolated, expire after 24 h and can be revoked, and stored
  browser state is wiped on revoke;
* screenshots and downloads go to R2 with SHA-256 checks.

So the runner **can** hold a user-controlled session where the owner signs in
themselves, and OpsHub can then show the page and let the owner pick a listing.
It cannot be used to scrape Marketplace in the background, and it needs
`BROWSER_RUNNER_URL` / `BROWSER_RUNNER_TOKEN` to be configured. Neither is set
today, so the dashboard falls back to the plain "open in your own browser"
hand-off, which works with no runner at all.

## 5. Genuinely free sources (no new cost)

| Source | Free? | Role |
|---|---|---|
| eBay Browse API (sold/active) | yes, free developer tier, already supported | **sold comps**, the only pricing evidence |
| Facebook Marketplace, owner's browser + manual import | yes | finding listings |
| Seller-entered data (title, price, condition) | yes | the deal record |
| Public auction and estate-sale sites, opened by the owner | yes | extra leads, imported by hand like Marketplace |

Free does not mean scrapeable. Any source that forbids automated collection is
used only through the owner's browser and manual import.

## 6. What this does not do

* It does not remove the pricing gate (three fresh sold comps).
* It does not enable scheduled scans.
* It does not contact sellers, buy, re-list or publish.
