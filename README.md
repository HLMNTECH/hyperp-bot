# HYPE V1

Single-process FastAPI terminal for standard Hyperliquid perpetuals on **testnet only**. One PostgreSQL database, Telegram long polling, official Python SDK and a bearer-authenticated Grok API. The signer uses a dedicated named agent. There is no live network switch, wallet export, transfer endpoint, automatic strategy or automatic publishing.

## Installation

1. Use Python 3.12 and a dedicated PostgreSQL database. Run from the repository root. Set the variables in .env.example through the runtime environment. No dotenv loader is used.
2. Set DATABASE_URL, HL_ACCOUNT (the public EVM account address holding the perp positions), TELEGRAM_TOKEN and TELEGRAM_USERS (comma-separated positive numeric IDs). Start a private conversation with the bot and remove any existing webhook. The smallest configured ID receives Grok setups. Every configured ID can control the same account.
3. Leave HL_AGENT_KEY unset for read-only operation. To test signing where eligible, authorize a fresh **named testnet agent** on that exact account. Set only its private key in HL_AGENT_KEY. Never provide the owner key, seed phrase or a Solana wallet key. The service checks extraAgents and expiration before signing. Keep this agent exclusive to the service.
4. Set GROK_TOKEN to a separate random token of at least 32 characters. Share only that token and the HTTPS API base address with Grok. Missing or short tokens disable API access.
5. Run the service with one worker. Startup applies migrations/001.sql under a database lock. PostgreSQL must allow DDL. Keep the database attached across releases and configure backups.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
uvicorn app:app --workers 1 --no-access-log
```

On Railway connect this repository as a Docker service and add one PostgreSQL service. Set DATABASE_URL to the database reference variable and fill in the remaining variables in Railway. Keep one replica, disable sleeping and expose HTTPS for Grok. /health checks the process. /ready requires database access and successful Telegram polling and account sync within 45 seconds. A healthy process alone does not establish connectivity or authorization.

## Commissioning checklist

- Confirm account identity and eligibility with the venue. FOMO or Pump.fun must expose the same Hyperliquid account and allow agent approval. Mainnet positions do not appear on testnet. Axiom remains a separate chart interface. Publish theses manually. App attribution and rewards are unverified.
- Check /status, /balance, /price BTC, /positions and /orders against testnet. Confirm an external fill appears once in /history after a restart.
- New accounts start paused. Only where eligible, set VENUE_ELIGIBLE=true and EXECUTION_ENABLED=true for testnet. Confirm /resume. Pause state persists through restarts. /pause blocks new submissions including exits and cancellation. It does not cancel open orders, flatten positions or recall in-flight submissions. For immediate intervention use the venue directly and revoke the agent if needed.
- On testnet verify a resting limit, modify, cancel, partial fill, protective triggers, partial close and full close. Compare exchange order IDs and fills. Check duplicate buttons and stale previews. Leave execution disabled until ready to test.

## Telegram

Use base asset quantities, exact venue prices and standard symbols. Omit brackets when supplying optional arguments.

| Command | Behavior |
|---|---|
| /start /status /pause /resume | Help, controls and lock |
| /balance /positions /orders /price [symbol] | Fresh account, risk and mid quotes (BTC, ETH and SOL by default) |
| /history /pnl | Latest 20 synced fills and gross realized PnL plus current unrealized PnL |
| /leverage BTC 3 | Set isolated leverage while flat with no open BTC orders |
| /long BTC size [price] or /short BTC size [price] | GTC limit at supplied price, otherwise IOC capped at 0.5% from preview mid |
| /tp BTC price [size] or /sl BTC price [size] | Separate reduce-only market triggers against an existing position |
| /close BTC [size] | Reduce-only IOC, full size by default |
| /cancel BTC oid | Cancel an open order |
| /modify BTC oid size price | Replace ordinary entry limit size and price |

Confirm each mutation in private chat within 45 seconds. Preview buy=true means buy, false means sell. IOC can partially fill or expire. Margin checks use withdrawable funds, current leverage, available trade size and a conservative fee allowance. Changes can invalidate a preview. Protective orders are independent, without OCO or guaranteed execution. Check and cancel leftover triggers when changing positions. Grok previews cover entry only.

The service records a unique intent before sending and never automatically resends it. For an uncertain response check venue orders, fills and current positions first. Inspect intents by ID and account. Pending requests are queried again by client ID, original cancel ID or leverage state. An unknown status may remain pending indefinitely. A request interrupted in checking was never submitted. Gross realized PnL excludes fees and funding. The trades view also exposes fees.

Account snapshots and external fills use polling roughly every ten seconds, subject to network delay. Mid quotes are fetched on demand. BTC, ETH and SOL mids are archived. Liquidation warnings use a 5% mid-price threshold on entry into the warning range. Polling can miss brief states and venue history limits constrain backfill. Monitor /ready and database growth. No automatic retention deletion.

## Grok HTTP contract

Use Authorization: Bearer TOKEN on every /v1 route. JSON only. No signing credential or order-confirmation route is exposed.

- GET /v1/market, /v1/account, /v1/positions, /v1/trades and /v1/outcomes return mids, account state, position wrappers, latest 100 archived fills and latest 100 reported outcomes respectively.
- POST /v1/theses takes id (UUID), coin and reasoning.
- POST /v1/outcomes takes signal_id (UUID), realized_pnl and notes. These are external reports, separate from exchange fills.
- POST /v1/signals accepts the payload below. Generate a unique UUID and replace timestamp with current UTC Unix seconds. Acceptable age is under 120 seconds. A repeated ID returns 409. Delivery failures return 502 and are journaled. Check delivery manually before resubmitting. Signal expiry also bounds the confirmation window.

```json
{"id":"8eac029a-f25e-46a7-98ec-08c44d376444","timestamp":0,"coin":"BTC","side":"long","entry":"50000","size":"0.001","stop":"49000","targets":["52000"],"reasoning":"Test fixture"}
```

## Tests

Set TEST_DATABASE_URL to an empty disposable PostgreSQL database, then run python -m unittest -v. Without that variable the database cases skip. Tests generate ephemeral keys in memory and mock exchange transport and Telegram. They do not validate venue connectivity. Docker and Railway require separate smoke tests.

## Grok recommendation-only sender

POST https://hyperp-bot-production.up.railway.app/v1/recommendations with Content-Type application/json and Authorization: Bearer <GROK_ALERT_TOKEN>. Configure a dedicated random secret of 32 bytes or more in both services' environment variables. Keep it distinct from GROK_TOKEN. Never send private keys, account credentials or Telegram tokens. This route is disabled until configured. It posts plain text to the private Telegram conversation of the lowest allowlisted user ID even while execution is paused. It never creates an order preview.

Example Python sender for an existing bot (httpx). Call once per qualifying setup. Use a stable UUID per setup and its original UTC Unix timestamp in seconds. Keep the timestamp under 120 seconds old and never in the future. Use 1–6 targets, positive prices and up to 1500 characters of reasoning. Include the quote source and timeframe in the reasoning.

```python
import os
import httpx

def notify(setup_id, created_at, coin, side, entry, stop, targets, reasoning):
    response = httpx.post(
        "https://hyperp-bot-production.up.railway.app/v1/recommendations",
        headers={"Authorization": "Bearer " + os.environ["GROK_ALERT_TOKEN"]},
        json=dict(id=str(setup_id), timestamp=int(created_at), coin=coin,
                  side=side, entry=str(entry), stop=str(stop),
                  targets=list(map(str, targets)), reasoning=reasoning),
        timeout=15,
    )
    response.raise_for_status()
    return response.json()
```

Use long with stop below entry and all targets above, or short with stop above and targets below. Omit size and other fields. HTTP 200 confirms Telegram accepted the message. 401 means credentials missing or invalid, 422 invalid or stale setup, 409 duplicate, 502 stored but delivery uncertain. Do not regenerate IDs for retries. HYPE does not verify market data supplied by the sender.

## BTC Storm Watch

The existing Sniper loop checks BTC after normal delivery on each completed 5m
cycle, even without an armed setup. No separate worker, database writes, paid
data or new Grok wakes. Set STORM_MODE at startup:

- shadow (default) logs changes only. Search for "INFO Storm shadow" and
  "eligible" to review would-be pings. end is the exclusive UTC close in seconds.
- telegram opts into private context alerts. Existing BTC setup messages take
  precedence. A 30-minute per-direction cooldown applies across storm states.
  Cooldown and prior state are in process memory and reset on restart.
- off (also unknown settings) disables this feature and its extra requests.

One public BTC candle snapshot (40 bars) per tick at most, skipped when already
requested for BTC. There is no extra market snapshot request. When a fresh,
aligned 5m window is already available, CVD and OI can qualify pressure. On
idle cycles these fields are null and price/volume analysis continues. Missing
or malformed candle history skips the observation. A gap clears compression
context. The usual Sniper cycle counts only its original setup scans.

Balance and light-volume probes, compression (two of narrow 30m range, falling
14-bar ATR and contracting normalized Bollinger width), and rejected 1h sweeps
are context only. Telegram candidates are:

- pressure near a prior-hour edge with aligned rising OI and CVD in compression,
  or opposing absorption there with compression or proximity to estimated value
- a close beyond the prior hour on at least 2x average volume within 30 minutes
  after compression
- a rejected sweep on at least 1.5x average volume followed immediately by a
  close beyond the opposite end of the rejection candle

Volume baseline is the prior 20 closed bars. REVERSAL refers to this local
pattern only. Profile values are approximate: each of 30 five-minute bars
before the two signal bars contributes its volume to a single $50 typical-price
bucket. Expand around the peak to 70% volume and cache until the next quarter
hour. This proxy cannot resolve traded volume within each candle. None of
these observations advances a setup, modifies a position or authorizes an order.

### Private Telegram wallet lookup

Set FOMO_API_KEY on hyperp-bot only (raw API token, no Bearer prefix).
Use /fomo @handle in an authorized private chat. Each request queries
https://fomoapi.io/docs (2,500 credits per wallet hit, 250 per miss).
The provider's stored mapping may be incomplete. Only provider-verified EVM
addresses get a Hyperliquid mainnet userFills check. Up to three recent
perp fills from the latest sample are shown in UTC. Compare coin, time,
direction and price against the trader's activity. No match is inconclusive.
No automatic polling, trading, or changes to alert routing.

Use the Copy buttons under a result to copy the exact address. /wallets shows
saved addresses newest first, six per page, with Older and Newer buttons.
History begins with successful lookups after deployment. It is private to the
Telegram user and bot account. Repeating a handle and address updates its
timestamp and verification status. Changed addresses stay in history.
Reading history uses no FOMO credits. Only /fomo refreshes the data.

### Perps research in private Telegram chats

Use `/top perps` for the 7-day FOMO perps PnL ranking or specify `24h`, `7d`, `30d`, or `all` after perps. Browse up to 25 traders, five per page. Each user and window gets a five-minute snapshot. Paging uses no additional FOMO requests. A fresh leaderboard costs 250 credits at the documented rate.

Tap a trader to request their EVM wallet (up to 2,500 credits per lookup). Tap Copy to paste it into Hyperdash. The selection saves to /wallets. Check verification and compare recent Hyperliquid fills before attributing activity to an address. Rankings alone do not verify wallet activity. No automatic tracking or orders.
