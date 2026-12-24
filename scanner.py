"""
NSE F&O HORIZONTAL CONSOLIDATION CHANNEL SCANNER — V3 STRICT TEXTBOOK EDITION (1H & 15M)
========================================================================================
1. Dynamically pulls the live NSE F&O equity list from NSE archives (F&O-only universe).
2. Automatically skips symbols that already have an OPEN position in trade_journal.csv
   so open trades never duplicate into Active Radar.
3. Scans all eligible F&O equities on 1H (swing) and 15m (intraday) timeframes using
   chunked yfinance batching and stores avg_vol_15m for 15m breakout execution on 1H setups.
4. Enforces strict textbook horizontal rectangle geometry (unchanged V3 engine):
  - Adaptive window sweep with smart entry-ramp trimming (45-150 bars on 1H, 80-225 on 15m)
  - Body-anchored boundary refinement + zero-range stub filtering + anti-knife entry guard
  - Strict candle body containment (>=96%) + controlled wicks + smooth candle-to-box ratio
  - Symmetric floor-to-ceiling oscillation (midline crossings, range utilization, both halves active)
  - Non-extrapolated horizontal edge stability + half-shift bounds (kills trends, wedges, L-shapes)
5. Hybrid Discord Alerting (auto-creates watchlist.json & alert_history.json):
  - Day 1: Generates a dark-theme pure Python PNG chart (with R/S lines) and posts to Discord.
  - Day 2+: Compact text-only Channel Radar sorted by closest edge proximity.
  - Breakouts (called by watchdog.py): Adds TradingView-style Long/Short 1:2 R:R position overlay.
6. Holiday Shield (XBOM calendar) + Universal Discord Error Reporter + Silent 0-candidate exit.
7. Exports docs/dashboard_data.json for the Cloudflare Workers web dashboard.
"""

import csv
import io
import json
import os
import sys
import time
import traceback
import warnings
from datetime import datetime, timedelta, timezone

import matplotlib
matplotlib.use("Agg")
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import mplfinance as mpf
import numpy as np
import pandas as pd
import requests
import yfinance as yf

_REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if _REPO_DIR not in sys.path:
    sys.path.insert(0, _REPO_DIR)

try:
    import exchange_calendars as xcals
except ImportError:
    xcals = None

try:
    import holidays
except ImportError:
    holidays = None

warnings.filterwarnings("ignore")
IST = timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")
PROJECT_NAME = "NSE Channel Scanner"

# ==============================================================================
# CONFIGURATION & EASY TOGGLES
# ==============================================================================
WATCHLIST_FILE = "watchlist.json"
ALERT_HISTORY_FILE = "alert_history.json"
JOURNAL_FILE = "trade_journal.csv"

ENABLE_HOLIDAY_INTERCEPTOR = True  # True: silent exit on weekends & NSE holidays | False: bypass for manual testing
EXTRA_NSE_HOLIDAYS = set()         # Optional ad-hoc closures in "YYYY-MM-DD" format
CLICKABLE_RADAR_LINKS = True       # True: ticker links directly to TradingView | False: plain text
ALERT_RESET_DAYS = 14              # Fresh Day 1 chart if same channel coils >14 days; None for permanent text-only

NSE_FNO_URLS = [
    "https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv",
    "https://archives.nseindia.com/content/fo/fo_mktlots.csv",
]
INDEX_EXCLUSIONS = {
    "NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50",
    "INDIAVIX", "NIFTYIT", "SENSEX", "BANKEX", "SYMBOL", "",
}

TF_CONFIG = {
    "1h": {
        "label": "1H Swing",
        "period": "6mo",
        "interval": "1h",
        "min_bars": 45,
        "max_bars": 150,
        "window_step": 3,
        "min_height_pct": 2.0,
        "max_height_pct": 6.5,
        "min_swing_bars": 4,
        "min_touches": 6,
        "min_r_touches": 3,
        "min_s_touches": 3,
        "min_mid_cross": 6,
        "dur_sat_bars": 80,
        "prior_bars": 35,
        "prior_move_ref": 5.0,
        "min_precision": 0.42,
        "max_gap_ratio": 0.55,
        "max_big_gaps": 1,
        "big_gap_thresh": 0.35,
        "tv_interval": "60",
        "tv_range": "1M",
        "max_results": 8,
        "min_score": 74.0,
    },
    "15m": {
        "label": "15m Intraday",
        "period": "20d",
        "interval": "15m",
        "min_bars": 80,
        "max_bars": 225,
        "window_step": 5,
        "min_height_pct": 1.1,
        "max_height_pct": 3.8,
        "min_swing_bars": 5,
        "min_touches": 5,
        "min_r_touches": 2,
        "min_s_touches": 2,
        "min_mid_cross": 10,
        "dur_sat_bars": 125,
        "prior_bars": 40,
        "prior_move_ref": 2.0,
        "min_precision": 0.42,
        "max_gap_ratio": 0.78,
        "max_big_gaps": 2,
        "big_gap_thresh": 0.35,
        "tv_interval": "15",
        "tv_range": "5D",
        "max_results": 8,
        "min_score": 74.0,
    },
}

# ==============================================================================
# SECURE SECRETS (STORED ONLY IN GITHUB SECRETS)
# ==============================================================================
DISCORD_WATCHLIST_WEBHOOK = os.environ.get("DISCORD_WATCHLIST_WEBHOOK", "").strip()
DISCORD_BUG_WEBHOOK = os.environ.get("DISCORD_BUG_WEBHOOK", "").strip()


# ==============================================================================
# 🚨 DISCORD UNIVERSAL ERROR REPORTER
# ==============================================================================
def send_error_to_discord(error_msg, context="Scanner"):
    if not DISCORD_BUG_WEBHOOK:
        print(f"[-] DISCORD_BUG_WEBHOOK not configured. Suppressing bug report for: {context}")
        return

    tag = f"🚨 [{PROJECT_NAME} Error - {context}]"
    trace_text = str(error_msg).strip()
    if len(trace_text) > 1650:
        trace_text = trace_text[-1650:]

    server_url = os.environ.get("GITHUB_SERVER_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    log_line = (
        f"\n🔗 **Inspect Log:** <{server_url}/{repo}/actions/runs/{run_id}>"
        if (server_url and repo and run_id)
        else ""
    )

    discord_message = f"{tag}\n```\n{trace_text}\n```{log_line}"
    try:
        requests.post(DISCORD_BUG_WEBHOOK, json={"content": discord_message}, timeout=10)
    except Exception as e:
        print(f"[-] Failed to push bug report to Discord: {e}")


# ==============================================================================
# 📅 INDIAN STOCK MARKET HOLIDAY INTERCEPTOR (XBOM)
# ==============================================================================
def get_indian_market_status(date_str):
    date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
    if date_obj.weekday() >= 5:
        return {"is_weekend": True, "is_open": False, "reason": "Weekend"}

    if date_str in EXTRA_NSE_HOLIDAYS:
        return {"is_weekend": False, "is_open": False, "reason": "a custom NSE holiday override"}

    if xcals is None:
        msg = "Missing dependency: 'exchange-calendars' is not installed. Skipping holiday check."
        print(f"⚠️ {msg}")
        send_error_to_discord(msg, context="Holiday Interceptor")
        return {"is_weekend": False, "is_open": True, "reason": None}

    try:
        in_cal = xcals.get_calendar("XBOM")
        in_open = bool(in_cal.is_session(date_str))
    except Exception:
        send_error_to_discord(traceback.format_exc(), context="Holiday Interceptor (XBOM)")
        return {"is_weekend": False, "is_open": True, "reason": None}

    in_reason = "an Indian market holiday"
    if not in_open and holidays is not None:
        try:
            in_holidays = holidays.country_holidays("IN", subdiv="MH")
            in_reason = in_holidays.get(date_obj) or "an Indian market holiday"
        except Exception:
            pass

    return {"is_weekend": False, "is_open": in_open, "reason": in_reason}


# ==============================================================================
# 🌐 DYNAMIC LIVE NSE F&O UNIVERSE HARVESTER (F&O-ONLY)
# ==============================================================================
def _nse_request_headers():
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/csv,text/plain,*/*",
        "Referer": "https://www.nseindia.com/",
    }


def _is_valid_csv_response(res, required_header_tokens):
    """Reject silent PDF/HTML redirects and verify expected CSV header tokens exist."""
    if res is None or res.status_code != 200:
        return False
    text = (res.text or "").lstrip()
    if not text:
        return False
    head = text[:500].upper()
    if head.startswith("%PDF") or head.startswith("<!DOCTYPE") or head.startswith("<HTML"):
        return False
    content_type = (res.headers.get("Content-Type") or "").lower()
    if "pdf" in content_type or "html" in content_type:
        return False
    first_lines = "\n".join(text.splitlines()[:5]).upper()
    return any(tok.upper() in first_lines for tok in required_header_tokens)


def _is_clean_equity_symbol(sym):
    if not sym:
        return False
    if sym in INDEX_EXCLUSIONS:
        return False
    if " " in sym or sym.startswith("NIFTY") or sym.startswith("DUMMY"):
        return False
    return True


def _fetch_fno_set(headers):
    for url in NSE_FNO_URLS:
        try:
            print(f"[*] Fetching live NSE F&O stock list from {url}...")
            res = requests.get(url, headers=headers, timeout=25)
            if not _is_valid_csv_response(res, ["SYMBOL"]):
                print(f"⚠️ Skipping invalid/non-CSV F&O response from {url} (status={res.status_code}).")
                continue

            rows = list(csv.reader(io.StringIO(res.text)))
            in_stocks_section = False
            saw_divider = any("INDIVIDUAL SECURITIES" in ",".join(r).upper() for r in rows)

            fno_set = set()
            for row in rows:
                if len(row) < 2:
                    continue
                joined = ",".join(row).upper()
                if "INDIVIDUAL SECURITIES" in joined:
                    in_stocks_section = True
                    continue
                if saw_divider and not in_stocks_section:
                    continue

                sym = row[1].strip().upper()
                if _is_clean_equity_symbol(sym):
                    fno_set.add(sym)

            if len(fno_set) >= 100:
                print(f"✅ Harvested {len(fno_set)} live NSE F&O stocks.")
                return fno_set
        except Exception as e:
            print(f"⚠️ NSE F&O archive fetch failed ({url}): {e}")
    return set()


def fetch_live_universe():
    """Return (sorted live NSE F&O list, fno_set) in strict F&O-only mode."""
    headers = _nse_request_headers()
    fno_set = _fetch_fno_set(headers)

    if fno_set:
        universe = sorted(fno_set)
        print(f"✅ Active scan universe: {len(universe)} live NSE F&O stocks (F&O-only mode).")
        return universe, fno_set

    err = "Critical error: Could not harvest live NSE F&O stock list from NSE archives."
    print(f"❌ {err}")
    send_error_to_discord(err, context="Dynamic F&O Universe Harvester")
    sys.exit(1)


def fetch_live_fno_symbols():
    """Backward-compatible helper returning the active F&O scan universe."""
    universe, _ = fetch_live_universe()
    return universe


def to_tv_symbol(nse_symbol):
    return f"NSE:{nse_symbol.replace('&', '_').replace('-', '_')}"


def to_yf_symbol(nse_symbol):
    return f"{nse_symbol}.NS"


# ==============================================================================
# OPEN-TRADE GUARD (PREVENT DUPLICATING OPEN POSITIONS INTO ACTIVE RADAR)
# ==============================================================================
def load_open_journal_symbols():
    """Return uppercase set of symbols currently OPEN in trade_journal.csv."""
    if not os.path.exists(JOURNAL_FILE):
        return set()
    open_syms = set()
    try:
        with open(JOURNAL_FILE, "r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                if (row.get("status") or "").strip().upper() == "OPEN":
                    sym = (row.get("symbol") or "").strip().upper()
                    if sym:
                        open_syms.add(sym)
    except Exception:
        send_error_to_discord(traceback.format_exc(), context="Reading Open Trades (Scanner Guard)")
    return open_syms


def compute_15m_avg_vol(df_15m, box_start_ts, fallback_1h_avg):
    """
    Compute the 15-minute average channel volume for apples-to-apples 15m breakout
    volume confirmation on 1H setups. Falls back cleanly to avg_vol_1h / 4 if needed.
    """
    fallback = round(max(1.0, float(fallback_1h_avg or 1.0) / 4.0), 2)
    if df_15m is None or df_15m.empty:
        return fallback

    sub = df_15m
    if box_start_ts:
        try:
            ts = pd.Timestamp(box_start_ts)
            if df_15m.index.tz is not None and ts.tzinfo is None:
                ts = ts.tz_localize(df_15m.index.tz)
            elif df_15m.index.tz is None and ts.tzinfo is not None:
                ts = ts.tz_localize(None)
            win_15 = df_15m[df_15m.index >= ts]
            if len(win_15) >= 10:
                sub = win_15
            else:
                sub = df_15m.iloc[-100:]
        except Exception:
            sub = df_15m.iloc[-100:]
    else:
        sub = df_15m.iloc[-100:]

    vols = sub["Volume"]
    vols = vols[vols > 0]
    if len(vols) == 0:
        return fallback
    return round(float(vols.mean()), 2)


# ==============================================================================
# AUTO-CREATED STATE FILES (watchlist.json & alert_history.json)
# ==============================================================================
def load_alert_history():
    if not os.path.exists(ALERT_HISTORY_FILE):
        return {}
    try:
        with open(ALERT_HISTORY_FILE, "r", encoding="utf-8") as f:
            raw = f.read().strip()
            if not raw:
                return {}
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
    except Exception:
        send_error_to_discord(traceback.format_exc(), context="Reading alert_history.json")
        return {}


def save_alert_history(history):
    try:
        with open(ALERT_HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history, f, indent=4)
        print(f"[+] Saved {len(history)} tracked channel record(s) to {ALERT_HISTORY_FILE}.")
    except Exception:
        send_error_to_discord(traceback.format_exc(), context="Saving alert_history.json")


def save_watchlist(qualified_items):
    watchlist = []
    for q in qualified_items:
        watchlist.append({
            "key": q["key"],
            "symbol": q["symbol"],
            "segment": "F&O",
            "tv_symbol": q["tv_symbol"],
            "yf_symbol": q["yf_symbol"],
            "timeframe": q["timeframe"],
            "tv_interval": TF_CONFIG[q["timeframe"]]["tv_interval"],
            "resistance": q["resistance"],
            "support": q["support"],
            "current_price": q["current_price"],
            "height_pct": q["height_pct"],
            "bars": q["bars"],
            "touches": q["touches"],
            "score": q["score"],
            "avg_vol": q["avg_vol"],
            "avg_vol_15m": q.get("avg_vol_15m", q["avg_vol"]),
            "dist_res_pct": q["dist_res_pct"],
            "dist_sup_pct": q["dist_sup_pct"],
            "nearest_edge_pct": q["nearest_edge_pct"],
            "nearest_edge": q["nearest_edge"],
            "box_start_ts": q.get("box_start_ts", ""),
        })

    with open(WATCHLIST_FILE, "w", encoding="utf-8") as f:
        json.dump(watchlist, f, indent=4)
    print(f"[+] Saved {len(watchlist)} active F&O channel setup(s) to {WATCHLIST_FILE} for watchdog.")
    return watchlist


# ==============================================================================
# BATCH YFINANCE DOWNLOADER & V3 STRICT TEXTBOOK SCORING ENGINE (0-100)
# ==============================================================================
def normalize_ohlcv(df, tf, ist_now):
    if df is None or df.empty:
        return pd.DataFrame()
    needed = ["Open", "High", "Low", "Close", "Volume"]
    if isinstance(df.columns, pd.MultiIndex):
        lvl0 = set(df.columns.get_level_values(0))
        df.columns = (
            df.columns.get_level_values(0)
            if all(col in lvl0 for col in needed)
            else df.columns.get_level_values(-1)
        )

    if not all(col in df.columns for col in needed):
        return pd.DataFrame()

    df = df[needed].dropna()
    if df.empty:
        return pd.DataFrame()

    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC").tz_convert(IST)
    else:
        df.index = df.index.tz_convert(IST)

    if len(df) > 1 and df.index[-1].date() == ist_now.date():
        last_ts = df.index[-1]
        is_1h_stub = (tf == "1h") and (last_ts.hour == 15 and last_ts.minute == 15)
        bar_mins = 15 if (tf == "15m" or is_1h_stub) else 60
        if (ist_now - last_ts).total_seconds() < bar_mins * 60:
            df = df.iloc[:-1]

    return df


def download_batch_ohlcv(symbols, tf, ist_now, chunk_size=50):
    cfg = TF_CONFIG[tf]
    data_map = {}

    for i in range(0, len(symbols), chunk_size):
        chunk = symbols[i : i + chunk_size]
        yf_tickers = [to_yf_symbol(s) for s in chunk]
        raw = None

        for attempt in range(2):
            try:
                raw = yf.download(
                    tickers=yf_tickers,
                    period=cfg["period"],
                    interval=cfg["interval"],
                    group_by="ticker",
                    auto_adjust=False,
                    progress=False,
                    threads=False,
                )
                if raw is not None and not raw.empty:
                    break
            except Exception as e:
                print(f"⚠️ Batch download warning ({tf}, chunk {i}, attempt {attempt + 1}): {e}")
            if attempt == 0:
                time.sleep(2.0)

        if raw is not None and not raw.empty:
            if len(chunk) == 1:
                df = normalize_ohlcv(raw, tf, ist_now)
                if not df.empty:
                    data_map[chunk[0]] = df
            else:
                top_cols = set(raw.columns.get_level_values(0))
                for sym, yf_sym in zip(chunk, yf_tickers):
                    if yf_sym in top_cols:
                        sub_df = normalize_ohlcv(raw[yf_sym].copy(), tf, ist_now)
                        if not sub_df.empty:
                            data_map[sym] = sub_df

        time.sleep(1.2)

    return data_map


def clean_volume_series(df, tf):
    vols = df["Volume"].copy()
    if tf == "1h":
        stub_mask = (df.index.hour == 15) & (df.index.minute == 15)
        vols = vols[~stub_mask]
    return vols[vols > 0]


def refine_boundaries(highs, lows, opens, closes):
    """Estimate horizontal resistance and support anchored on candle bodies and touch clusters."""
    body_top = np.maximum(opens, closes)
    body_bot = np.minimum(opens, closes)
    r_cand = float(max(np.percentile(body_top, 98), np.percentile(highs, 96)))
    s_cand = float(min(np.percentile(body_bot, 2), np.percentile(lows, 4)))
    if s_cand <= 0 or r_cand <= s_cand:
        return None, None

    bh = r_cand - s_cand
    r_wicks = highs[(highs >= r_cand - 0.10 * bh) & (highs <= r_cand + 0.18 * bh)]
    s_wicks = lows[(lows <= s_cand + 0.10 * bh) & (lows >= s_cand - 0.18 * bh)]
    res = float(np.percentile(r_wicks, 75)) if len(r_wicks) >= 2 else r_cand
    sup = float(np.percentile(s_wicks, 25)) if len(s_wicks) >= 2 else s_cand
    return res, sup


def extract_valid_touches(highs, lows, res, sup, box_h, min_swing_bars, prior_highs, prior_lows):
    """Extract alternating resistance/support swing touches, ignoring zero-range ticks and entry knives."""
    n = len(highs)
    zone_tol = box_h * 0.18
    is_real_bar = highs > lows
    in_r = is_real_bar & (highs >= (res - zone_tol))
    in_s = is_real_bar & (lows <= (sup + zone_tol))

    prior_was_above_r = len(prior_highs) > 0 and float(np.max(prior_highs[-3:])) > res + 0.12 * box_h
    prior_was_below_s = len(prior_lows) > 0 and float(np.min(prior_lows[-3:])) < sup - 0.12 * box_h

    touches = []
    for i in range(n):
        if in_r[i] and in_s[i]:
            continue
        if in_r[i]:
            if i <= 3 and prior_was_above_r and (i == 0 or highs[i] <= highs[i - 1]):
                continue
            price = float(highs[i])
            if not touches:
                touches.append(("R", i, price))
            elif touches[-1][0] == "R":
                if price >= touches[-1][2]:
                    touches[-1] = ("R", i, price)
            elif (i - touches[-1][1]) >= min_swing_bars:
                touches.append(("R", i, price))
        elif in_s[i]:
            if i <= 3 and prior_was_below_s and (i == 0 or lows[i] >= lows[i - 1]):
                continue
            price = float(lows[i])
            if not touches:
                touches.append(("S", i, price))
            elif touches[-1][0] == "S":
                if price <= touches[-1][2]:
                    touches[-1] = ("S", i, price)
            elif (i - touches[-1][1]) >= min_swing_bars:
                touches.append(("S", i, price))
    return touches


def score_channel_window(full_df, win_len, tf, trim_start=True):
    """Evaluate whether the trailing window forms a textbook horizontal consolidation channel."""
    cfg = TF_CONFIG[tf]
    if len(full_df) < win_len + cfg["prior_bars"]:
        return None

    win = full_df.iloc[-win_len:]
    prior = full_df.iloc[-(win_len + cfg["prior_bars"]) : -win_len]

    highs = win["High"].values
    lows = win["Low"].values
    opens = win["Open"].values
    closes = win["Close"].values
    prior_highs = prior["High"].values
    prior_lows = prior["Low"].values

    res, sup = refine_boundaries(highs, lows, opens, closes)
    if res is None or sup is None or sup <= 0 or res <= sup:
        return None

    box_h = res - sup
    height_pct = (box_h / sup) * 100.0
    if not (cfg["min_height_pct"] <= height_pct <= cfg["max_height_pct"]):
        return None

    # Price must still be coiled inside the channel (not already broken out)
    last_close = float(closes[-1])
    if last_close > res + (0.03 * box_h) or last_close < sup - (0.03 * box_h):
        return None

    body_top = np.maximum(opens, closes)
    body_bot = np.minimum(opens, closes)

    # Trim leading trend-entry bars outside the box so channel start aligns cleanly
    if trim_start:
        in_rough = (body_top <= res + 0.08 * box_h) & (body_bot >= sup - 0.08 * box_h)
        first_in = 0
        while first_in < win_len - cfg["min_bars"] and not in_rough[first_in]:
            first_in += 1
        if 0 < first_in <= 12:
            new_w = win_len - first_in
            if new_w >= cfg["min_bars"]:
                return score_channel_window(full_df, new_w, tf, trim_start=False)

    # 1. Strict Candle Body Purity & Multi-Bar Breakout Cap
    body_buf = box_h * 0.06
    in_box = (body_top <= res + body_buf) & (body_bot >= sup - body_buf)
    purity = float(np.mean(in_box))
    if purity < 0.96:
        return None

    far_bodies_above = int(np.sum((body_top - res) > 0.14 * box_h))
    far_bodies_below = int(np.sum((sup - body_bot) > 0.14 * box_h))
    if far_bodies_above > 1 or far_bodies_below > 1:
        return None
    if float(np.max(body_top) - res) / box_h > 0.22 or float(sup - np.min(body_bot)) / box_h > 0.22:
        return None

    # 2. Controlled Rejection Wicks (allows brief fakeout wicks, rejects chaotic spikes)
    excess_wick_bars = int(np.sum((highs > res + 0.25 * box_h) | (lows < sup - 0.25 * box_h)))
    if excess_wick_bars > max(2, int(win_len * 0.04)):
        return None
    if float(np.max(highs) - res) / box_h > 0.55 or float(sup - np.min(lows)) / box_h > 0.55:
        return None

    # 3. Candle Smoothness & Overnight Gap Continuity Guard
    real_mask = highs > lows
    if int(np.sum(real_mask)) < win_len * 0.78:
        return None
    bar_ranges = (highs[real_mask] - lows[real_mask]) / box_h
    if float(np.median(bar_ranges)) > 0.27 or float(np.percentile(bar_ranges, 92)) > 0.52:
        return None

    gaps = np.abs(opens[1:] - closes[:-1]) / box_h
    if float(np.max(gaps)) > cfg["max_gap_ratio"]:
        return None
    max_bg = 1 if (tf == "15m" and win_len < 130) else cfg["max_big_gaps"]
    if int(np.sum(gaps > cfg["big_gap_thresh"])) > max_bg:
        return None

    # 4. Range Utilization & Midline Oscillation
    if (float(np.std(closes)) / box_h) < 0.195:
        return None
    mid_px = 0.5 * (res + sup)
    above_mid = closes > mid_px
    mid_crossings = int(np.sum(above_mid[1:] != above_mid[:-1]))
    if mid_crossings < cfg["min_mid_cross"]:
        return None

    # 5. Overall Flatness & Temporal Symmetry (kills trends, wedges, L-shapes)
    x_all = np.arange(win_len)
    close_slope = float(np.polyfit(x_all, closes, 1)[0])
    close_drift_ratio = abs(close_slope * win_len) / box_h
    if close_drift_ratio > 0.18:
        return None

    mid_idx = win_len // 2
    half_mean_shift = abs(float(np.mean(closes[:mid_idx])) - float(np.mean(closes[mid_idx:]))) / box_h
    if half_mean_shift > 0.20:
        return None

    h1_highs = highs[:mid_idx][real_mask[:mid_idx]]
    h1_lows = lows[:mid_idx][real_mask[:mid_idx]]
    h2_highs = highs[mid_idx:][real_mask[mid_idx:]]
    h2_lows = lows[mid_idx:][real_mask[mid_idx:]]
    if len(h1_highs) < 5 or len(h2_highs) < 5:
        return None

    h1_span = (float(np.percentile(h1_highs, 95)) - float(np.percentile(h1_lows, 5))) / box_h
    h2_span = (float(np.percentile(h2_highs, 95)) - float(np.percentile(h2_lows, 5))) / box_h
    if h1_span < 0.68 or h2_span < 0.68:
        return None

    if float(np.max(h1_highs)) < res - 0.24 * box_h or float(np.min(h1_lows)) > sup + 0.24 * box_h:
        return None
    if float(np.max(h2_highs)) < res - 0.24 * box_h or float(np.min(h2_lows)) > sup + 0.24 * box_h:
        return None

    # 6. Alternating Swing Touches & Non-Extrapolated Horizontal Edge Stability
    alt = extract_valid_touches(
        highs, lows, res, sup, box_h, cfg["min_swing_bars"], prior_highs, prior_lows
    )
    if len(alt) < cfg["min_touches"]:
        return None

    r_pts = [(idx, p) for s, idx, p in alt if s == "R"]
    s_pts = [(idx, p) for s, idx, p in alt if s == "S"]
    if len(r_pts) < cfg["min_r_touches"] or len(s_pts) < cfg["min_s_touches"]:
        return None

    if alt[0][1] > win_len * 0.25 or alt[-1][1] < win_len * 0.70:
        return None
    if min(idx for idx, _ in r_pts) > win_len * 0.36 or min(idx for idx, _ in s_pts) > win_len * 0.36:
        return None
    if max(idx for idx, _ in r_pts) < win_len * 0.53 or max(idx for idx, _ in s_pts) < win_len * 0.53:
        return None

    def edge_drift(pts):
        xs = np.array([x for x, _ in pts], dtype=float)
        ys = np.array([y for _, y in pts], dtype=float)
        span = xs[-1] - xs[0]
        if span <= 0:
            return 0.0
        slope = float(np.polyfit(xs, ys, 1)[0])
        return abs(slope * span) / box_h

    r_drift = edge_drift(r_pts)
    s_drift = edge_drift(s_pts)
    if r_drift > (0.25 if len(r_pts) >= 3 else 0.28):
        return None
    if s_drift > (0.25 if len(s_pts) >= 3 else 0.28):
        return None

    top_shift = abs(float(np.percentile(body_top[mid_idx:], 95)) - float(np.percentile(body_top[:mid_idx], 95))) / box_h
    bot_shift = abs(float(np.percentile(body_bot[mid_idx:], 5)) - float(np.percentile(body_bot[:mid_idx], 5))) / box_h
    if top_shift > 0.22 or bot_shift > 0.22:
        return None

    r_err = float(np.mean([(res - p) / box_h if p < res else 0.35 * (p - res) / box_h for _, p in r_pts]))
    s_err = float(np.mean([(p - sup) / box_h if p > sup else 0.35 * (sup - p) / box_h for _, p in s_pts]))
    touch_precision = max(0.0, 1.0 - (r_err + s_err) / 0.22)
    if touch_precision < cfg["min_precision"]:
        return None

    # 7. Volume Dry-Up & Prior Trend Context
    box_vols = clean_volume_series(win, tf)
    prior_vols = clean_volume_series(prior, tf)
    avg_box_vol = float(box_vols.mean()) if len(box_vols) > 0 else 1.0
    avg_prior_vol = float(prior_vols.mean()) if len(prior_vols) > 0 else avg_box_vol
    vol_ratio = avg_box_vol / avg_prior_vol if avg_prior_vol > 0 else 1.0

    prior_start = float(prior["Close"].iloc[0])
    prior_end = float(prior["Close"].iloc[-1])
    prior_high = float(prior["High"].max())
    prior_low = float(prior["Low"].min())
    prior_move_pct = max(
        (abs(prior_end - prior_start) / prior_start * 100.0) if prior_start > 0 else 0.0,
        ((prior_high - prior_low) / prior_low * 100.0) if prior_low > 0 else 0.0,
    )

    # --- 100-Point V3 Geometry-First Textbook Quality Score ---
    swing_score = min(30.0, 20.0 + (len(alt) - 5) * 3.5)
    flat_err = (r_drift + s_drift + close_drift_ratio + half_mean_shift + top_shift + bot_shift) / 6.0
    flat_score = max(0.0, 28.0 * (1.0 - flat_err / 0.18))
    purity_score = max(0.0, min(14.0, ((purity - 0.96) / 0.04) * 14.0))
    precision_score = 13.0 * touch_precision
    dur_score = 5.0 * min(1.0, (win_len - cfg["min_bars"]) / max(1, cfg["dur_sat_bars"] - cfg["min_bars"]))
    vol_score = max(0.0, min(5.0, ((1.15 - vol_ratio) / 0.50) * 5.0))
    trend_score = min(5.0, (prior_move_pct / cfg["prior_move_ref"]) * 3.0)

    total_score = round(
        swing_score + flat_score + purity_score + precision_score + dur_score + vol_score + trend_score, 1
    )
    if total_score < cfg["min_score"]:
        return None

    dist_res_pct = round(max(0.0, ((res - last_close) / last_close) * 100.0), 2)
    dist_sup_pct = round(max(0.0, ((last_close - sup) / last_close) * 100.0), 2)
    nearest_edge = "Resistance" if dist_res_pct <= dist_sup_pct else "Support"
    nearest_edge_pct = min(dist_res_pct, dist_sup_pct)

    return {
        "timeframe": tf,
        "resistance": round(res, 2),
        "support": round(sup, 2),
        "current_price": round(last_close, 2),
        "height_pct": round(height_pct, 2),
        "bars": win_len,
        "touches": len(alt),
        "score": float(total_score),
        "avg_vol": round(avg_box_vol, 2),
        "dist_res_pct": dist_res_pct,
        "dist_sup_pct": dist_sup_pct,
        "nearest_edge": nearest_edge,
        "nearest_edge_pct": nearest_edge_pct,
    }


def detect_best_channel(df, tf):
    cfg = TF_CONFIG[tf]
    best = None
    seen_w = set()
    for w in range(cfg["min_bars"], cfg["max_bars"] + 1, cfg["window_step"]):
        res = score_channel_window(df, w, tf, trim_start=True)
        if res and res["bars"] not in seen_w:
            seen_w.add(res["bars"])
            if best is None or res["score"] > best["score"]:
                best = res
    return best


# ==============================================================================
# PURE PYTHON DARK-THEME VISUAL ENGINE (MPLFINANCE + S/R + LONG/SHORT OVERLAY)
# ==============================================================================
def _resolve_box_start_index(df, sub, item, tf):
    bars = max(1, int(item.get("bars", 60)))
    box_start_ts = item.get("box_start_ts")
    if box_start_ts:
        try:
            ts = pd.Timestamp(box_start_ts)
            if sub.index.tz is not None and ts.tzinfo is None:
                ts = ts.tz_localize(sub.index.tz)
            elif sub.index.tz is None and ts.tzinfo is not None:
                ts = ts.tz_localize(None)
            bs = int(sub.index.searchsorted(ts))
            return max(0, min(len(sub) - 2, bs))
        except Exception:
            pass
    return max(0, min(len(sub) - 2, len(sub) - bars))


def render_channel_chart(df, item, output_path=None, breakout_direction=None, trade_plan=None):
    """
    Render a TradingView-style dark candlestick + volume PNG chart with S/R channel overlay.
    When breakout_direction is 'UPSIDE' or 'DOWNSIDE', adds a Long/Short 1:2 R:R position box
    (Target 1 = Entry +/- box_h, Stop Loss = Entry -/+ 0.5 * box_h).
    """
    if df is None or df.empty:
        return None

    tf = item.get("timeframe", "15m")
    symbol = item.get("symbol") or item.get("tv_symbol", "").replace("NSE:", "")
    tv_symbol = item.get("tv_symbol", f"NSE:{symbol}")
    sup = float(item["support"])
    res = float(item["resistance"])
    bars = max(1, int(item.get("bars", 60)))
    score = item.get("score", "N/A")

    if output_path is None:
        output_path = f"{tv_symbol.replace(':', '_')}_{tf}.png"

    min_ctx = bars + 45
    box_start_ts = item.get("box_start_ts")
    if box_start_ts:
        try:
            ts = pd.Timestamp(box_start_ts)
            if df.index.tz is not None and ts.tzinfo is None:
                ts = ts.tz_localize(df.index.tz)
            elif df.index.tz is None and ts.tzinfo is not None:
                ts = ts.tz_localize(None)
            full_bs = int(df.index.searchsorted(ts))
            min_ctx = max(min_ctx, (len(df) - full_bs) + 45)
        except Exception:
            pass

    ctx = min(len(df), max(min_ctx, 175 if tf == "15m" else 160), 260)
    sub = df.iloc[-ctx:].copy()
    n_sub = len(sub)
    if n_sub < 2:
        return None

    bs = _resolve_box_start_index(df, sub, item, tf)

    bg = "#131722"
    fg = "#d1d4dc"
    grid = "#1e222d"
    up_c, dn_c = "#26a69a", "#ef5350"
    vol_up, vol_dn = "#1b4d4a", "#5c272b"
    res_c, sup_c = "#ef5350", "#26a69a"
    entry_c = "#2962ff"

    mc = mpf.make_marketcolors(
        up=up_c,
        down=dn_c,
        edge={"up": up_c, "down": dn_c},
        wick={"up": up_c, "down": dn_c},
        volume={"up": vol_up, "down": vol_dn},
    )
    style = mpf.make_mpf_style(
        marketcolors=mc,
        facecolor=bg,
        figcolor=bg,
        edgecolor=grid,
        gridcolor=grid,
        gridstyle="-",
        y_on_right=True,
        rc={
            "axes.labelcolor": fg,
            "xtick.color": fg,
            "ytick.color": fg,
            "text.color": fg,
        },
    )

    res_series = [np.nan] * bs + [res] * (n_sub - bs)
    sup_series = [np.nan] * bs + [sup] * (n_sub - bs)
    apds = [
        mpf.make_addplot(res_series, color=res_c, width=1.8),
        mpf.make_addplot(sup_series, color=sup_c, width=1.8),
    ]

    last_c = float(sub["Close"].iloc[-1])
    box_h = max(res - sup, last_c * 0.002)
    height_pct = ((res - sup) / sup * 100.0) if sup > 0 else float(item.get("height_pct", 0.0))

    is_breakout = breakout_direction in ("UPSIDE", "DOWNSIDE")
    entry_px = last_c
    t1_px = None
    sl_px = None
    t1_pct = 0.0
    sl_pct = 0.0

    if is_breakout:
        entry_px = float(trade_plan["entry"]) if (trade_plan and "entry" in trade_plan) else last_c
        if breakout_direction == "UPSIDE":
            t1_px = float(trade_plan["target1"]) if (trade_plan and "target1" in trade_plan) else round(entry_px + box_h, 2)
            sl_px = float(trade_plan["sl"]) if (trade_plan and "sl" in trade_plan) else round(entry_px - 0.5 * box_h, 2)
            t1_pct = ((t1_px - entry_px) / entry_px) * 100.0 if entry_px > 0 else 0.0
            sl_pct = ((entry_px - sl_px) / entry_px) * 100.0 if entry_px > 0 else 0.0
            status_tag = "LONG BREAKOUT  |  "
        else:
            t1_px = float(trade_plan["target1"]) if (trade_plan and "target1" in trade_plan) else round(entry_px - box_h, 2)
            sl_px = float(trade_plan["sl"]) if (trade_plan and "sl" in trade_plan) else round(entry_px + 0.5 * box_h, 2)
            t1_pct = ((entry_px - t1_px) / entry_px) * 100.0 if entry_px > 0 else 0.0
            sl_pct = ((sl_px - entry_px) / entry_px) * 100.0 if entry_px > 0 else 0.0
            status_tag = "SHORT BREAKDOWN  |  "

        title = (
            f"{tv_symbol} · {tf.upper()}  |  {status_tag}Score {score}/100  |  "
            f"Entry: ₹{entry_px:,.2f}  |  T1: ₹{t1_px:,.2f}  |  SL: ₹{sl_px:,.2f} (1:2)"
        )
    else:
        title = (
            f"{tv_symbol} · {tf.upper()}  |  Score {score}/100  |  "
            f"Box: ₹{sup:,.2f} – ₹{res:,.2f} ({height_pct:.2f}%)  |  Close: ₹{last_c:,.2f}"
        )

    fig, axes = mpf.plot(
        sub,
        type="candle",
        style=style,
        addplot=apds,
        volume=True,
        panel_ratios=(4.5, 1.0),
        figsize=(13, 6.8),
        returnfig=True,
        fill_between=dict(y1=sup, y2=res, where=np.arange(n_sub) >= bs, color="#ffffff", alpha=0.06),
        datetime_format="%d %b %H:%M",
        xrotation=0,
    )

    ax_price = axes[0]
    ax_vol = axes[2]
    ax_price.set_title(title, loc="left", fontsize=10.8, fontweight="bold", color=fg, pad=10)
    ax_price.plot([bs, bs], [sup, res], linestyle="--", linewidth=1.0, color="#9598a1", alpha=0.55)

    last_col = up_c if last_c >= float(sub["Open"].iloc[-1]) else dn_c
    box_span = max(res - sup, last_c * 0.005)
    trans = ax_price.get_yaxis_transform()

    if is_breakout:
        # Extend x-axis right to draw TradingView-style Long/Short position box cleanly
        pad_bars = max(24, int(n_sub * 0.16))
        pos_x0 = n_sub - 1
        pos_w = max(18, int(pad_bars * 0.80))
        pos_xmid = pos_x0 + 0.5 * pos_w
        x_lim_right = (n_sub - 1) + pad_bars

        rew_y = entry_px if breakout_direction == "UPSIDE" else t1_px
        rew_h = abs(t1_px - entry_px)
        risk_y = sl_px if breakout_direction == "UPSIDE" else entry_px
        risk_h = abs(entry_px - sl_px)

        # Translucent green reward zone & red risk zone
        ax_price.add_patch(
            mpatches.Rectangle(
                (pos_x0, rew_y),
                pos_w,
                rew_h,
                facecolor=up_c,
                alpha=0.22,
                edgecolor=up_c,
                linewidth=1.0,
                zorder=4,
            )
        )
        ax_price.add_patch(
            mpatches.Rectangle(
                (pos_x0, risk_y),
                pos_w,
                risk_h,
                facecolor=dn_c,
                alpha=0.22,
                edgecolor=dn_c,
                linewidth=1.0,
                zorder=4,
            )
        )

        # Crisp Target 1, Entry, and Stop Loss guide lines extending to the right axis
        ax_price.plot([pos_x0, x_lim_right], [t1_px, t1_px], color=up_c, linewidth=1.5, zorder=6)
        ax_price.plot([pos_x0, x_lim_right], [sl_px, sl_px], color=dn_c, linewidth=1.5, zorder=6)
        ax_price.plot([pos_x0, x_lim_right], [entry_px, entry_px], color=entry_c, linewidth=1.1, linestyle="--", zorder=6)

        # Clean centered labels inside reward & risk zones
        ax_price.text(
            pos_xmid,
            rew_y + 0.5 * rew_h,
            f"Target 1\n+{t1_pct:.2f}% (1:2)",
            ha="center",
            va="center",
            fontsize=8.2,
            fontweight="bold",
            color="#b2dfdb",
            zorder=8,
        )
        ax_price.text(
            pos_xmid,
            risk_y + 0.5 * risk_h,
            f"SL  -{sl_pct:.2f}%",
            ha="center",
            va="center",
            fontsize=8.0,
            fontweight="bold",
            color="#ffcdd2",
            zorder=8,
        )

        # Subtle inline R / S labels at the left start of the channel box
        label_x = min(bs + 1.2, pos_x0 - 3)
        ax_price.text(
            label_x,
            res + 0.05 * box_span,
            f"R ₹{res:,.2f}",
            ha="left",
            va="bottom",
            fontsize=7.8,
            fontweight="bold",
            color=res_c,
            alpha=0.9,
            zorder=7,
        )
        ax_price.text(
            label_x,
            sup - 0.05 * box_span,
            f"S ₹{sup:,.2f}",
            ha="left",
            va="top",
            fontsize=7.8,
            fontweight="bold",
            color=sup_c,
            alpha=0.9,
            zorder=7,
        )

        # Breakout directional arrow marker
        if breakout_direction == "UPSIDE":
            marker_y = float(sub["Low"].iloc[-1]) - 0.14 * box_span
            ax_price.plot(
                pos_x0,
                marker_y,
                marker="^",
                markersize=10.5,
                color=up_c,
                markeredgecolor=bg,
                markeredgewidth=0.8,
                zorder=7,
            )
        else:
            marker_y = float(sub["High"].iloc[-1]) + 0.14 * box_span
            ax_price.plot(
                pos_x0,
                marker_y,
                marker="v",
                markersize=10.5,
                color=dn_c,
                markeredgecolor=bg,
                markeredgewidth=0.8,
                zorder=7,
            )

        # Ensure T1, SL, R, S, and arrow all fit cleanly with breathing room
        ymin, ymax = ax_price.get_ylim()
        pad_y = 0.22 * box_span
        new_ymin = min(ymin, sl_px - pad_y, t1_px - pad_y, sup - pad_y, marker_y - 0.10 * box_span)
        new_ymax = max(ymax, sl_px + pad_y, t1_px + pad_y, res + pad_y, marker_y + 0.10 * box_span)
        ax_price.set_ylim(new_ymin, new_ymax)
        ax_price.set_xlim(-0.8, x_lim_right)

        # Right-axis price tags for T1, Entry, and SL (clean, non-overlapping)
        for price, col, prefix in [(t1_px, up_c, "T1 "), (entry_px, entry_c, "E "), (sl_px, dn_c, "SL ")]:
            ax_price.text(
                1.005,
                price,
                f" {prefix}{price:,.2f} ",
                transform=trans,
                va="center",
                ha="left",
                fontsize=8.5,
                fontweight="bold",
                color="#ffffff",
                bbox=dict(boxstyle="round,pad=0.22", facecolor=col, edgecolor="none"),
                clip_on=False,
            )
    else:
        ax_price.axhline(last_c, color=last_col, linestyle=":", linewidth=1.0, alpha=0.8)
        ax_price.set_xlim(-0.8, n_sub - 1 + max(2.0, n_sub * 0.02))

        for price, col, prefix in [(res, res_c, "R "), (sup, sup_c, "S "), (last_c, last_col, "")]:
            ax_price.text(
                1.005,
                price,
                f" {prefix}{price:,.2f} ",
                transform=trans,
                va="center",
                ha="left",
                fontsize=8.5,
                fontweight="bold",
                color="#ffffff",
                bbox=dict(boxstyle="round,pad=0.22", facecolor=col, edgecolor="none"),
                clip_on=False,
            )

    ax_vol.set_ylabel("")
    ax_vol.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v/1e3:.0f}K" if v < 1e6 else f"{v/1e6:.1f}M"))
    ax_price.set_ylabel("")

    print(f"📸 Rendering dark-theme {tf.upper()} chart for {tv_symbol}...")
    fig.savefig(output_path, dpi=130, bbox_inches="tight", facecolor=bg)
    plt.close(fig)
    return output_path


# ==============================================================================
# DISCORD DELIVERY (DAY 1 FULL CHARTS + DAY 2+ COMPACT RADAR)
# ==============================================================================
def send_day1_chart_to_discord(q, image_path):
    if not DISCORD_WATCHLIST_WEBHOOK:
        if image_path and os.path.exists(image_path):
            os.remove(image_path)
        return False

    tf = q["timeframe"]
    seg = q.get("segment", "F&O")
    tv_interval = TF_CONFIG[tf]["tv_interval"]
    formatted_symbol = q["tv_symbol"].replace(":", "%3A")
    tv_link = f"<https://www.tradingview.com/chart/?symbol={formatted_symbol}&interval={tv_interval}>"

    content = (
        f"📦 **NEW HORIZONTAL CHANNEL [{tf.upper()}] [{seg}]: {q['symbol']}** | Score: **{q['score']}/100**\n\n"
        f"**LEVELS & GEOMETRY**\n"
        f"• Last Close: ₹{q['current_price']:,.2f}\n"
        f"• Resistance Zone: ₹{q['resistance']:,.2f} ({q['dist_res_pct']:.2f}% away)\n"
        f"• Support Zone: ₹{q['support']:,.2f} ({q['dist_sup_pct']:.2f}% away)\n"
        f"• Box Height: {q['height_pct']:.2f}% | Length: {q['bars']} bars | Alternating Touches: {q['touches']}\n\n"
        f"**CHART**\n*Attached: {TF_CONFIG[tf]['label']} ({tf.upper()}) dark-theme channel chart.*\n\n"
        f"📊 **Interactive Chart:** {tv_link}"
    )

    sent_ok = False
    try:
        if image_path and os.path.exists(image_path):
            with open(image_path, "rb") as f:
                files = {"file": (os.path.basename(image_path), f, "image/png")}
                res = requests.post(
                    DISCORD_WATCHLIST_WEBHOOK,
                    data={"content": content},
                    files=files,
                    timeout=25,
                )
        else:
            res = requests.post(DISCORD_WATCHLIST_WEBHOOK, json={"content": content}, timeout=15)

        if res.status_code in [200, 204]:
            sent_ok = True
            print(f"[+] Sent Day 1 {tf.upper()} [{seg}] chart alert for {q['symbol']}")
        else:
            send_error_to_discord(
                f"Watchlist webhook returned {res.status_code} for {q['symbol']}: {res.text}",
                context="Discord Day 1 Delivery",
            )
    except Exception as e:
        send_error_to_discord(
            f"Failed to post Day 1 chart for {q['symbol']}: {e}",
            context="Discord Day 1 Delivery",
        )
    finally:
        if image_path and os.path.exists(image_path):
            os.remove(image_path)

    return sent_ok


def send_daily_radar_to_discord(radar_items, tf):
    if not radar_items or not DISCORD_WATCHLIST_WEBHOOK:
        return

    sorted_items = sorted(radar_items, key=lambda x: x["nearest_edge_pct"])
    tv_interval = TF_CONFIG[tf]["tv_interval"]
    header = f"📋 **ACTIVE CHANNEL RADAR — {tf.upper()} ({len(sorted_items)} Armed)**\n"

    lines = []
    for idx, q in enumerate(sorted_items, start=1):
        seg = q.get("segment", "F&O")
        formatted_symbol = q["tv_symbol"].replace(":", "%3A")
        tv_url = f"https://www.tradingview.com/chart/?symbol={formatted_symbol}&interval={tv_interval}"
        name_str = f"**[{q['symbol']}](<{tv_url}>)**" if CLICKABLE_RADAR_LINKS else f"**{q['symbol']}**"
        tag = "*(Re-entered)*" if q.get("is_reentry") else f"Day {q.get('days_in_zone', 2)}"
        lines.append(
            f"{idx}. {name_str} [{seg}] (Score {q['score']}) — ₹{q['current_price']:,.2f} | "
            f"**{q['nearest_edge_pct']:.2f}% from {q['nearest_edge']}** | "
            f"Box: ₹{q['support']:,.2f}–₹{q['resistance']:,.2f} ({q['height_pct']:.1f}%) | {tag}"
        )

    chunks = []
    current_msg = header
    for line in lines:
        if len(current_msg) + len(line) + 1 > 1900:
            chunks.append(current_msg.rstrip())
            current_msg = line + "\n"
        else:
            current_msg += line + "\n"
    if current_msg.strip():
        chunks.append(current_msg.rstrip())

    for msg in chunks:
        try:
            res = requests.post(DISCORD_WATCHLIST_WEBHOOK, json={"content": msg}, timeout=15)
            if res.status_code not in [200, 204]:
                send_error_to_discord(
                    f"Radar webhook returned {res.status_code}: {res.text}",
                    context=f"Channel Radar ({tf.upper()})",
                )
        except Exception as e:
            send_error_to_discord(f"Failed to post Channel Radar ({tf.upper()}): {e}", context="Channel Radar")


# ==============================================================================
# MAIN PIPELINE
# ==============================================================================
def run_scan():
    ist_now = datetime.now(tz=IST)
    today_date = ist_now.date()
    today_str = today_date.strftime("%Y-%m-%d")

    symbols, fno_set = fetch_live_universe()
    open_symbols = load_open_journal_symbols()
    if open_symbols:
        print(
            f"[*] Open-trade guard active: excluding {len(open_symbols)} symbol(s) currently OPEN "
            f"in {JOURNAL_FILE}: {', '.join(sorted(open_symbols))}"
        )
    scan_symbols = [s for s in symbols if s.upper() not in open_symbols]

    history = load_alert_history()
    all_qualified = []
    ohlcv_by_tf = {}

    for tf in ["1h", "15m"]:
        cfg = TF_CONFIG[tf]
        print(f"\n[Pass {tf.upper()}] Downloading {tf.upper()} candles for {len(scan_symbols)} eligible NSE F&O stocks...")
        ohlcv_map = download_batch_ohlcv(scan_symbols, tf, ist_now)
        ohlcv_by_tf[tf] = ohlcv_map
        print(f"[Pass {tf.upper()}] Scoring {len(ohlcv_map)} valid F&O datasets...")

        candidates = []
        for sym, df in ohlcv_map.items():
            try:
                res = detect_best_channel(df, tf)
                if res:
                    tv_sym = to_tv_symbol(sym)
                    box_bars = min(len(df), int(res["bars"]))
                    res["symbol"] = sym
                    res["segment"] = "F&O"
                    res["tv_symbol"] = tv_sym
                    res["yf_symbol"] = to_yf_symbol(sym)
                    res["key"] = f"{tv_sym}|{tf}"
                    res["box_start_ts"] = df.index[-box_bars].isoformat()
                    candidates.append(res)
            except Exception as e:
                print(f"[-] Scoring error for {sym} ({tf}): {e}")

        candidates.sort(key=lambda x: x["score"], reverse=True)
        top_list = candidates[: cfg["max_results"]]
        print(f"[Pass {tf.upper()}] Shortlisted {len(top_list)} textbook F&O channel(s) (Score >= {cfg['min_score']}).")
        all_qualified.extend(top_list)

    # Attach 15m average channel volume to every setup (enables accurate 15m breakout confirmation on 1H channels)
    ohlcv_15m = ohlcv_by_tf.get("15m", {})
    for q in all_qualified:
        if q["timeframe"] == "15m":
            q["avg_vol_15m"] = q["avg_vol"]
        else:
            q["avg_vol_15m"] = compute_15m_avg_vol(
                ohlcv_15m.get(q["symbol"]),
                q.get("box_start_ts"),
                q["avg_vol"],
            )

    qualified_keys = set()
    new_full_alerts = []
    radar_by_tf = {"1h": [], "15m": []}

    for q in all_qualified:
        key = q["key"]
        qualified_keys.add(key)
        record = history.get(key)

        needs_full_chart = True
        if record and record.get("first_alert_date"):
            try:
                first_dt = datetime.strptime(record["first_alert_date"], "%Y-%m-%d").date()
                days_since = (today_date - first_dt).days
                if ALERT_RESET_DAYS is None or days_since < ALERT_RESET_DAYS:
                    needs_full_chart = False
            except Exception:
                needs_full_chart = True

        if needs_full_chart:
            new_full_alerts.append(q)
        else:
            was_active = record.get("active", False)
            last_seen = record.get("last_seen_date", "")
            if not was_active:
                days_in_zone = 1
                is_reentry = True
            elif last_seen == today_str:
                days_in_zone = int(record.get("days_in_zone", 1))
                is_reentry = bool(record.get("reentered_today", False))
            else:
                days_in_zone = int(record.get("days_in_zone", 1)) + 1
                is_reentry = False

            record.update({
                "symbol": q["symbol"],
                "segment": "F&O",
                "timeframe": q["timeframe"],
                "last_seen_date": today_str,
                "days_in_zone": days_in_zone,
                "active": True,
                "reentered_today": is_reentry,
                "resistance": q["resistance"],
                "support": q["support"],
            })
            history[key] = record

            q["days_in_zone"] = days_in_zone
            q["is_reentry"] = is_reentry
            radar_by_tf[q["timeframe"]].append(q)

    expired_keys = []
    for key, record in history.items():
        # Preserve internal watchdog metadata keys (e.g. _meta_eod_recap)
        if key.startswith("_meta") or not isinstance(record, dict):
            continue

        # Purge any legacy Cash-segment records under F&O-only mode
        if (record.get("segment") or "").strip().lower() == "cash":
            expired_keys.append(key)
            continue

        if key not in qualified_keys:
            record["active"] = False
            record["reentered_today"] = False
            if ALERT_RESET_DAYS is not None and record.get("first_alert_date"):
                try:
                    first_dt = datetime.strptime(record["first_alert_date"], "%Y-%m-%d").date()
                    if (today_date - first_dt).days >= ALERT_RESET_DAYS:
                        expired_keys.append(key)
                except Exception:
                    pass
    for key in expired_keys:
        del history[key]

    if new_full_alerts and DISCORD_WATCHLIST_WEBHOOK:
        print(f"\n[!] Rendering pure Python dark-theme charts for {len(new_full_alerts)} Day 1 F&O channel(s)...")
        for q in new_full_alerts:
            try:
                df_chart = ohlcv_by_tf.get(q["timeframe"], {}).get(q["symbol"])
                img_path = render_channel_chart(df_chart, q)
                sent_ok = send_day1_chart_to_discord(q, img_path)
                if sent_ok:
                    history[q["key"]] = {
                        "symbol": q["symbol"],
                        "segment": "F&O",
                        "timeframe": q["timeframe"],
                        "first_alert_date": today_str,
                        "last_seen_date": today_str,
                        "days_in_zone": 1,
                        "active": True,
                        "reentered_today": False,
                        "resistance": q["resistance"],
                        "support": q["support"],
                    }
            except Exception as e:
                print(f"[-] Chart render failed for {q['symbol']} ({q['timeframe']}): {e}")
                send_error_to_discord(
                    traceback.format_exc(),
                    context=f"Channel Chart Render ({q['symbol']} {q['timeframe']})",
                )
    else:
        if new_full_alerts and not DISCORD_WATCHLIST_WEBHOOK:
            print(f"\n[*] DISCORD_WATCHLIST_WEBHOOK not set. Skipping Discord delivery for {len(new_full_alerts)} Day 1 chart(s).")
        else:
            print("\n[*] No Day 1 chart alerts needed.")

    for tf in ["1h", "15m"]:
        if radar_by_tf[tf]:
            send_daily_radar_to_discord(radar_by_tf[tf], tf)

    if not all_qualified:
        print("\n0 F&O channels met strict V3 textbook criteria today. Silent exit (no Discord post).")

    save_watchlist(all_qualified)
    save_alert_history(history)

    # Export updated dashboard snapshot (docs/dashboard_data.json)
    try:
        from dashboard_exporter import export_dashboard_data
        export_dashboard_data(source="scanner", ist_now=ist_now)
    except Exception:
        send_error_to_discord(traceback.format_exc(), context="Dashboard Export (Scanner)")


if __name__ == "__main__":
    try:
        bypass_guards = os.environ.get("BYPASS_GUARDS", "").strip().lower() == "true"
        if ENABLE_HOLIDAY_INTERCEPTOR and not bypass_guards:
            today_str = datetime.now(tz=IST).strftime("%Y-%m-%d")
            status = get_indian_market_status(today_str)
            if status["is_weekend"] or not status["is_open"]:
                reason = "a weekend" if status["is_weekend"] else f"an Indian market holiday ({status['reason']})"
                print(f"Today ({today_str}) is {reason}. Exiting silently.")
                sys.exit(0)

        run_scan()
    except SystemExit:
        raise
    except Exception:
        crit_err = traceback.format_exc()
        print("CRITICAL SCANNER CRASH:\n", crit_err)
        send_error_to_discord(crit_err, context="Main Scanner Execution")
        sys.exit(1)
