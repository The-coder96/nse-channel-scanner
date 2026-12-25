# NSE Channel Scanner & Watchdog

An open-source Python scanner, live breakout watchdog, and static web dashboard for Indian NSE F&O stocks. It detects horizontal consolidation channels on `1H` and `15m` charts, monitors breakouts on closed 15-minute candles, tracks trades with automated trailing stops in a CSV ledger, and publishes interactive candlestick charts on Cloudflare Workers.

**Live Dashboard:** https://nse-breakout-dashboard.rohitsinghpardeshi.workers.dev

---

## What It Does

1. **Channel Scanner (`scanner.py`)**  
   Scans NSE F&O stocks after market close for tight horizontal consolidation boxes on `1H` (swing) and `15m` (intraday) timeframes, renders dark-theme channel charts, sends Discord alerts, and writes armed setups to `watchlist.json`.
2. **Live Watchdog (`watchdog.py`)**  
   Runs every 15 minutes during NSE market hours (`09:15–15:35 IST`, skipping weekends and `XBOM` Indian market holidays). Evaluates both `15m` and `1H` channels on closed 15-minute candles so entries and exits do not lose R:R waiting for an hourly close.
3. **Trade Journal & Alerts (`trade_journal.csv`)**  
   Logs confirmed long and short F&O breakouts automatically, sends Discord breakout charts plus mutually exclusive Target 1 / Stop Loss alerts, tracks 14-day post-entry peaks, and posts one EOD recap after `15:30 IST`.
4. **Static Web Dashboard (`docs/index.html`)**  
   Exported via `dashboard_exporter.py` and `watchdog.py` (`docs/dashboard_data.json` and `docs/live_charts.json`). Includes KPIs, Open Positions with SL copy buttons, Active Radar, Closed Trade analytics, and an interactive HTML5 Canvas chart popup (zoom, pan, OHLC crosshair) for both open trades and armed radar setups. Also pulls weekly breakout data from the companion repo [`nse-breakout-watchdog`](https://github.com/The-coder96/nse-breakout-watchdog).

---

## Breakout & Risk Rules

- **Trigger Confirmation:** Closed 15m candle beyond Resistance/Support by at least `0.15%`, `>= 1.5x` 15m average volume, and candle close strength `>= 0.60`.
- **Entry-Anchored 1:2 R:R:**
  - **Target 1:** `Entry +/- 1.0 * channel_height`
  - **Initial Stop Loss:** `Entry -/+ 0.5 * channel_height`
- **Trailing Stop (Option B):** Once Target 1 is hit, the active stop moves to breakeven and trails `1.0 * channel_height` behind the favorable peak.
- **Duplicate Guard:** Symbols with an existing `OPEN` position in `trade_journal.csv` are blocked from re-triggering.

---

## Repository Structure

```text
.
├── scanner.py               # EOD horizontal channel detector & chart renderer
├── watchdog.py              # 15m live breakout monitor, journal updater & live chart exporter
├── dashboard_exporter.py    # Builds docs/dashboard_data.json for the frontend
├── trade_journal.csv        # Permanent F&O trade ledger (source of truth)
├── watchlist.json           # Currently armed Active Radar channels
├── alert_history.json       # Alert deduplication & EOD recap state
├── docs/                    # Static Cloudflare Workers frontend (index.html + JSON snapshots)
├── .github/workflows/       # Scheduled GitHub Actions workflows
├── wrangler.jsonc           # Cloudflare Workers static assets config
└── requirements.txt         # Python dependencies
```

---

## Quick Setup

### 1. Local Setup

```bash
git clone [https://github.com/The-coder96/nse-channel-scanner.git](https://github.com/The-coder96/nse-channel-scanner.git)
cd nse-channel-scanner
pip install -r requirements.txt
```

Set your Discord webhook environment variables (optional for dry runs):

```bash
export DISCORD_BREAKOUT_WEBHOOK="[https://discord.com/api/webhooks/](https://discord.com/api/webhooks/)..."
export DISCORD_JOURNAL_WEBHOOK="[https://discord.com/api/webhooks/](https://discord.com/api/webhooks/)..."   # optional, defaults to breakout webhook
export DISCORD_BUG_WEBHOOK="[https://discord.com/api/webhooks/](https://discord.com/api/webhooks/)..."       # optional, crash & error reports
```

Run manually (use `BYPASS_GUARDS=true` to test outside NSE hours or on weekends):

```bash
python scanner.py
BYPASS_GUARDS=true python watchdog.py
```

### 2. GitHub Actions & Cloudflare Deployment

1. Fork this repository and enable **GitHub Actions**.
2. Add `DISCORD_BREAKOUT_WEBHOOK` (and optionally `DISCORD_JOURNAL_WEBHOOK` / `DISCORD_BUG_
