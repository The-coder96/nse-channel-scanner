"""
DASHBOARD DATA EXPORTER (docs/dashboard_data.json)
==================================================
Shared lightweight exporter called by both scanner.py and watchdog.py.
Merges trade_journal.csv (including live cmp), watchlist.json, and
alert_history.json into a single F&O-only JSON snapshot
(docs/dashboard_data.json) served by Cloudflare Workers.
"""

import csv
import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime, time as dt_time, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")

WATCHLIST_FILE = "watchlist.json"
ALERT_HISTORY_FILE = "alert_history.json"
JOURNAL_FILE = "trade_journal.csv"
DASHBOARD_DIR = "docs"
DASHBOARD_DATA_FILE = os.path.join(DASHBOARD_DIR, "dashboard_data.json")
LIVE_CHARTS_FILE = os.path.join(DASHBOARD_DIR, "live_charts.json")
CLOSED_CHARTS_DIR = os.path.join(DASHBOARD_DIR, "closed_charts")
CLOSED_CHART_MAX_BARS = 250
CLOSED_CHART_LEAD_BARS = 15

TV_INTERVAL_MAP = {"1h": "60", "15m": "15"}


def _safe_float(val, default=0.0):
    try:
        if val is None or str(val).strip() == "":
            return default
        return float(val)
    except Exception:
        return default


def _safe_int(val, default=0):
    try:
        if val is None or str(val).strip() == "":
            return default
        return int(float(val))
    except Exception:
        return default


def _parse_iso_ist(ts_str):
    raw = str(ts_str or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=IST)
        return dt.astimezone(IST)
    except Exception:
        return None


def _compute_t1_duration(entry_ts_str, t1_hit_ts_str):
    """
    Compute elapsed time from entry to Target 1 hit (IST calendar basis):
    - Same calendar day: hours rounded to nearest whole hour, minimum 1H ('1H', '3H')
    - 1 to 29 calendar days: days ('1D', '10D')
    - 30+ calendar days: months ('1M', '2M')
    Returns (label, cal_days, elapsed_hours).
    """
    entry_dt = _parse_iso_ist(entry_ts_str)
    t1_dt = _parse_iso_ist(t1_hit_ts_str)
    if entry_dt is None or t1_dt is None:
        return "", None, None

    delta_secs = max(0.0, (t1_dt - entry_dt).total_seconds())
    elapsed_hours = round(delta_secs / 3600.0, 1)
    cal_days = max(0, (t1_dt.date() - entry_dt.date()).days)

    if cal_days == 0:
        hrs = max(1, int(round(delta_secs / 3600.0)))
        label = f"{hrs}H"
    elif cal_days < 30:
        label = f"{cal_days}D"
    else:
        months = cal_days // 30
        label = f"{months}M"

    return label, cal_days, elapsed_hours


def _to_tv_url(symbol, tf):
    clean = str(symbol or "").strip().upper().replace("&", "_").replace("-", "_")
    interval = TV_INTERVAL_MAP.get(str(tf or "1h").lower(), "60")
    return f"https://www.tradingview.com/chart/?symbol=NSE%3A{clean}&interval={interval}"


def _load_json_safe(path, fallback):
    if not os.path.exists(path):
        return fallback
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
            return json.loads(raw) if raw else fallback
    except Exception:
        return fallback


def _extract_live_cmp(candles_map, symbol, tf):
    """Get freshest closed price from watchdog's candles_map (prefers 15m sub-bar, then tf)."""
    if not candles_map or not symbol:
        return None
    yf_sym = f"{symbol}.NS"
    for check_tf in ("15m", tf):
        df = candles_map.get(check_tf, {}).get(yf_sym)
        if df is not None and not df.empty:
            try:
                return round(float(df["Close"].iloc[-1]), 2)
            except Exception:
                pass
    return None


def _compute_group_stats(rows):
    """
    Compute T1-based strategy performance stats for a group of trades.
    - Win: any trade (open trailing or closed) that cleared Target 1 (t1_hit == True)
    - Loss: any closed trade stopped out before Target 1 (STOPPED_SL)
    - Protected (Neutral): closed trades exited via PROTECTED_SL (excluded from WR denominator)
    - Pending: open trades that have not hit T1 or SL yet (excluded from win-rate denominator)
    """
    total = len(rows)
    closed = [r for r in rows if r["status"] == "CLOSED"]
    open_rows = [r for r in rows if r["status"] == "OPEN"]

    t1_hits = sum(1 for r in rows if r["t1_hit"])
    trailing_wins = sum(1 for r in open_rows if r["t1_hit"])
    closed_wins = sum(1 for r in closed if r["t1_hit"])
    protected_exits = sum(
        1 for r in closed
        if not r["t1_hit"] and str(r.get("exit_reason", "")).strip().upper() == "PROTECTED_SL"
    )
    losses = sum(
        1 for r in closed
        if not r["t1_hit"] and str(r.get("exit_reason", "")).strip().upper() != "PROTECTED_SL"
    )
    pending = len(open_rows) - trailing_wins
    resolved = t1_hits + losses

    win_rate = round((t1_hits / resolved) * 100.0, 1) if resolved else 0.0
    closed_resolved = closed_wins + losses
    closed_win_rate = round((closed_wins / closed_resolved) * 100.0, 1) if closed_resolved else 0.0

    closed_net = round(sum(r["return_pct"] for r in closed), 2)
    open_net = round(sum(r["return_pct"] for r in open_rows), 2)
    total_net = round(closed_net + open_net, 2)
    avg_ret = round(total_net / total, 2) if total else 0.0

    return {
        "total": total,
        "closed": len(closed),
        "open": len(open_rows),
        "wins": t1_hits,
        "trailing_wins": trailing_wins,
        "closed_wins": closed_wins,
        "losses": losses,
        "protected_exits": protected_exits,
        "pending": pending,
        "resolved": resolved,
        "win_rate_pct": win_rate,
        "closed_win_rate_pct": closed_win_rate,
        "t1_hits": t1_hits,
        "closed_net_pct": closed_net,
        "open_net_pct": open_net,
        "net_mtm_pct": total_net,
        "avg_ret_pct": avg_ret,
    }


def _safe_trade_key(trade_id):
    """Sanitize a trade_id (e.g. 'NYKAA|1h|20261208_0915') into a URL-safe filename stem."""
    raw = str(trade_id or "").strip().upper()
    safe = re.sub(r"[^A-Z0-9_-]+", "_", raw)
    safe = re.sub(r"_+", "_", safe).strip("_")
    return safe or "TRADE"


def _detect_box_start_idx_bars(bars, entry_idx, sup, res):
    """Pure-Python equivalent of watchdog's _detect_box_start_idx for [ts, o, h, l, c, v] bars."""
    if entry_idx <= 1:
        return 0
    box_h = max(res - sup, res * 0.002)
    tol = box_h * 0.20
    floor_idx = max(0, entry_idx - 65)
    last_in_idx = entry_idx - 1
    outside_streak = 0
    for i in range(entry_idx - 1, floor_idx - 1, -1):
        c = float(bars[i][4])
        if (sup - tol) <= c <= (res + tol):
            last_in_idx = i
            outside_streak = 0
        else:
            outside_streak += 1
            if outside_streak >= 3:
                break
    if entry_idx - last_in_idx < 12:
        last_in_idx = max(0, entry_idx - 15)
    if entry_idx - last_in_idx > 60:
        last_in_idx = entry_idx - 60
    return last_in_idx


def _find_bar_idx_le(bars, target_unix):
    """Return index of the last bar with timestamp <= target_unix (or 0 if all later)."""
    idx = 0
    for i, bar in enumerate(bars):
        if bar[0] <= target_unix:
            idx = i
        else:
            break
    return idx


def _normalize_bar_list(raw_bars, tf, ist_now, exit_dt=None, freeze=False):
    """
    Deduplicate, sort, drop post-close 15:30 zero-volume ticks and forming bars,
    and clamp to exit_dt's trading day 15:30 IST close.
    """
    by_ts = {}
    for b in raw_bars:
        try:
            ts = int(b[0])
            o, h, l, c = float(b[1]), float(b[2]), float(b[3]), float(b[4])
            v = int(round(float(b[5]))) if b[5] is not None else 0
            if any(x != x for x in (o, h, l, c)):  # NaN guard
                continue
        except Exception:
            continue
        dt = datetime.fromtimestamp(ts, tz=IST)
        # Exclude Yahoo's flat 15:30 post-close auction print
        if dt.time() >= dt_time(15, 30):
            continue
        if exit_dt is not None and dt.date() > exit_dt.date():
            continue
        if not freeze and dt.date() == ist_now.date():
            is_1h_stub = (tf == "1h") and (dt.hour == 15 and dt.minute == 15)
            bar_mins = 15 if (tf == "15m" or is_1h_stub) else 60
            if (ist_now - dt).total_seconds() < bar_mins * 60:
                continue
        by_ts[ts] = [ts, round(o, 2), round(h, 2), round(l, 2), round(c, 2), v]
    return [by_ts[k] for k in sorted(by_ts.keys())]


def _extract_bars_from_df(df):
    """Extract raw [unix_sec, o, h, l, c, v] rows from a pandas DataFrame if available."""
    if df is None or getattr(df, "empty", True):
        return []
    out = []
    try:
        for ts, row in df.iterrows():
            out.append([
                int(ts.timestamp()),
                float(row["Open"]),
                float(row["High"]),
                float(row["Low"]),
                float(row["Close"]),
                float(row["Volume"]) if "Volume" in row else 0.0,
            ])
    except Exception:
        return []
    return out


def _fetch_yf_chart_bars(symbol, tf, timeout=15):
    """Fetch native-timeframe OHLCV bars from Yahoo Finance v8 chart API (stdlib only)."""
    yf_sym = f"{symbol}.NS"
    ranges = ["60d", "1mo"] if tf == "15m" else ["3mo", "6mo"]
    last_err = None
    for rng in ranges:
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{urllib.parse.quote(yf_sym)}?range={rng}&interval={urllib.parse.quote(tf)}"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            results = (data.get("chart") or {}).get("result") or []
            if not results:
                continue
            r0 = results[0]
            timestamps = r0.get("timestamp") or []
            quotes = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
            opens = quotes.get("open") or []
            highs = quotes.get("high") or []
            lows = quotes.get("low") or []
            closes = quotes.get("close") or []
            vols = quotes.get("volume") or []
            bars = []
            for i, ts in enumerate(timestamps):
                o = opens[i] if i < len(opens) else None
                h = highs[i] if i < len(highs) else None
                l = lows[i] if i < len(lows) else None
                c = closes[i] if i < len(closes) else None
                v = vols[i] if i < len(vols) else 0
                if None in (ts, o, h, l, c):
                    continue
                bars.append([ts, o, h, l, c, v or 0])
            if bars:
                return bars
        except Exception as exc:
            last_err = exc
    if last_err is not None:
        raise last_err
    return []


def _load_valid_closed_chart(path):
    """Return parsed closed-chart dict if file exists and has non-empty candles, else None."""
    if not os.path.exists(path):
        return None
    data = _load_json_safe(path, None)
    if (
        isinstance(data, dict)
        and isinstance(data.get("candles"), list)
        and len(data["candles"]) > 0
    ):
        return data
    return None


def _build_closed_chart_payload(trade, safe_key, bars, frozen, ist_now):
    """Slice native-TF bars and assemble self-contained closed-trade chart JSON payload."""
    entry_dt = _parse_iso_ist(trade.get("entry_ts"))
    exit_dt = _parse_iso_ist(trade.get("exit_ts"))
    t1_dt = _parse_iso_ist(trade.get("t1_hit_ts")) if trade.get("t1_hit") else None

    entry_px = round(_safe_float(trade.get("entry_price")), 2)
    res = round(_safe_float(trade.get("resistance")), 2)
    sup = round(_safe_float(trade.get("support")), 2)
    sl_px = round(_safe_float(trade.get("sl_price")), 2)
    active_sl = round(_safe_float(trade.get("active_sl"), sl_px), 2)
    t1_px = round(_safe_float(trade.get("target1_price")), 2)
    exit_px = round(_safe_float(trade.get("exit_price"), trade.get("cmp")), 2)

    entry_idx = _find_bar_idx_le(bars, int(entry_dt.timestamp())) if entry_dt else 0
    box_start_idx = _detect_box_start_idx_bars(bars, entry_idx, sup, res)
    box_bars_count = max(0, entry_idx - box_start_idx)

    start_idx = max(0, box_start_idx - CLOSED_CHART_LEAD_BARS)
    if len(bars) - start_idx > CLOSED_CHART_MAX_BARS:
        start_idx = len(bars) - CLOSED_CHART_MAX_BARS
        box_start_idx = max(box_start_idx, start_idx)
        entry_idx = max(entry_idx, start_idx)

    sliced = bars[start_idx:]
    if not sliced:
        return None

    box_start_unix = bars[box_start_idx][0]
    entry_unix = bars[entry_idx][0]
    exit_unix = (
        sliced[_find_bar_idx_le(sliced, int(exit_dt.timestamp()))][0]
        if exit_dt
        else sliced[-1][0]
    )
    t1_hit_unix = (
        sliced[_find_bar_idx_le(sliced, int(t1_dt.timestamp()))][0]
        if (trade.get("t1_hit") and t1_dt)
        else None
    )

    return {
        "trade_key": safe_key,
        "trade_id": trade["trade_id"],
        "symbol": trade["symbol"],
        "timeframe": trade["timeframe"],
        "direction": trade["direction"],
        "side_label": trade["side_label"],
        "resistance": res,
        "support": sup,
        "entry_price": entry_px,
        "entry_ts": trade.get("entry_ts", ""),
        "entry_unix": entry_unix,
        "box_start_unix": box_start_unix,
        "t1_price": t1_px,
        "target1_price": t1_px,
        "t1_hit": bool(trade.get("t1_hit")),
        "t1_hit_ts": trade.get("t1_hit_ts", ""),
        "t1_hit_unix": t1_hit_unix,
        "sl_price": sl_px,
        "trail_sl": active_sl,
        "active_sl": active_sl,
        "exit_price": exit_px,
        "exit_ts": trade.get("exit_ts", ""),
        "exit_unix": exit_unix,
        "exit_reason": trade.get("exit_reason", ""),
        "cmp": exit_px,
        "return_pct": round(_safe_float(trade.get("return_pct")), 2),
        "peak_pct": round(_safe_float(trade.get("peak_pct")), 2),
        "peak_2w_pct": round(_safe_float(trade.get("peak_2w_pct")), 2),
        "max_drawdown_pct": round(_safe_float(trade.get("max_drawdown_pct")), 2),
        "score": round(_safe_float(trade.get("score")), 1),
        "bars": box_bars_count,
        "bars_held": _safe_int(trade.get("bars_held")),
        "tv_url": trade.get("tv_url", _to_tv_url(trade["symbol"], trade["timeframe"])),
        "frozen": bool(frozen),
        "synced_at": ist_now.isoformat(),
        "synced_at_ist": ist_now.strftime("%d %b %Y, %I:%M %p IST"),
        "candles": sliced,
    }


def _write_json_atomic(path, payload):
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, separators=(",", ":"))
    os.replace(tmp_path, path)


def sync_closed_charts(closed_trades, candles_map=None, ist_now=None):
    """
    Generate/update per-trade closed chart snapshots in docs/closed_charts/ following
    the Exit-Day 3:30 PM IST freeze rule:
    - Already frozen on disk with valid candles -> skip completely (0 API calls, 0 writes).
    - Exit date == today IST and time < 15:30 IST -> refresh with frozen=false.
    - Exit date < today IST OR time >= 15:30 IST on exit date -> slice through 15:30 IST
      and write permanently with frozen=true.
    """
    if ist_now is None:
        ist_now = datetime.now(tz=IST)
    os.makedirs(CLOSED_CHARTS_DIR, exist_ok=True)

    skipped_frozen = 0
    written = 0
    newly_frozen = 0
    failed = 0

    for trade in closed_trades:
        safe_key = _safe_trade_key(trade.get("trade_id"))
        filename = f"{safe_key}.json"
        rel_path = f"./closed_charts/{filename}"
        abs_path = os.path.join(CLOSED_CHARTS_DIR, filename)

        existing = _load_valid_closed_chart(abs_path)
        if existing is not None and existing.get("frozen") is True:
            trade["chart_file"] = rel_path
            trade["chart_frozen"] = True
            skipped_frozen += 1
            continue

        exit_dt = _parse_iso_ist(trade.get("exit_ts"))
        entry_dt = _parse_iso_ist(trade.get("entry_ts"))
        if exit_dt is not None:
            should_freeze = (
                exit_dt.date() < ist_now.date()
                or (exit_dt.date() == ist_now.date() and (ist_now.hour, ist_now.minute) >= (15, 30))
            )
        else:
            should_freeze = False

        try:
            sym = str(trade.get("symbol") or "").strip().upper()
            tf = str(trade.get("timeframe") or "1h").strip().lower()
            yf_sym = f"{sym}.NS"

            # Try Watchdog's in-memory candles_map first to avoid redundant API calls
            raw_bars = []
            if candles_map:
                df = candles_map.get(tf, {}).get(yf_sym)
                raw_bars = _extract_bars_from_df(df)

            bars = _normalize_bar_list(raw_bars, tf, ist_now, exit_dt=exit_dt, freeze=should_freeze) if raw_bars else []

            # Fetch directly from Yahoo Finance if candles_map is absent or lacks coverage
            needs_fetch = (
                not bars
                or (entry_dt is not None and bars[0][0] > int(entry_dt.timestamp()))
                or (should_freeze and exit_dt is not None and datetime.fromtimestamp(bars[-1][0], tz=IST).date() < exit_dt.date())
            )
            if needs_fetch:
                fetched = _fetch_yf_chart_bars(sym, tf)
                fetched_bars = _normalize_bar_list(fetched, tf, ist_now, exit_dt=exit_dt, freeze=should_freeze)
                if fetched_bars:
                    bars = fetched_bars

            if not bars:
                raise ValueError("No candle bars returned")

            payload = _build_closed_chart_payload(trade, safe_key, bars, should_freeze, ist_now)
            if payload is None or not payload.get("candles"):
                raise ValueError("Empty sliced candle payload")

            _write_json_atomic(abs_path, payload)
            trade["chart_file"] = rel_path
            trade["chart_frozen"] = bool(should_freeze)
            written += 1
            if should_freeze:
                newly_frozen += 1
        except Exception as exc:
            failed += 1
            print(f"[!] Closed chart warning for {safe_key}: {exc}")
            if existing is not None:
                trade["chart_file"] = rel_path
                trade["chart_frozen"] = bool(existing.get("frozen") is True)
            else:
                trade["chart_file"] = None
                trade["chart_frozen"] = False

    print(
        f"[+] Closed charts sync: {written} written ({newly_frozen} frozen), "
        f"{skipped_frozen} already frozen (skipped), {failed} failed."
    )


def sync_radar_live_charts(radar_items, candles_map=None, ist_now=None):
    """
    Keep `radar_charts` inside docs/live_charts.json aligned with current Active Radar
    (watchlist.json) setups while preserving existing Open Position `charts`.
    Dropped radar stocks are automatically removed; newly scanned stocks are fetched.
    Never writes anything into docs/closed_charts/.
    """
    if ist_now is None:
        ist_now = datetime.now(tz=IST)

    existing = _load_json_safe(LIVE_CHARTS_FILE, {})
    if not isinstance(existing, dict):
        existing = {}
    prev_charts = existing.get("charts") if isinstance(existing.get("charts"), dict) else {}
    prev_radar = existing.get("radar_charts") if isinstance(existing.get("radar_charts"), dict) else {}

    new_radar = {}
    fetched_count = 0
    failed = 0

    for item in radar_items:
        key = str(item.get("key") or "").strip()
        sym = str(item.get("symbol") or "").strip().upper()
        tf = str(item.get("timeframe") or "1h").strip().lower()
        res = round(_safe_float(item.get("resistance")), 2)
        sup = round(_safe_float(item.get("support")), 2)
        if not key or not sym or res <= sup:
            continue

        try:
            yf_sym = f"{sym}.NS"
            raw_bars = _extract_bars_from_df(candles_map.get(tf, {}).get(yf_sym)) if candles_map else []
            bars = _normalize_bar_list(raw_bars, tf, ist_now, exit_dt=None, freeze=False) if raw_bars else []
            if not bars:
                fetched = _fetch_yf_chart_bars(sym, tf)
                bars = _normalize_bar_list(fetched, tf, ist_now, exit_dt=None, freeze=False)
                if bars:
                    fetched_count += 1
            if not bars:
                raise ValueError("No candle bars returned")

            box_bars = max(1, _safe_int(item.get("bars"), 20))
            box_start_idx = max(0, len(bars) - box_bars)
            start_idx = max(0, box_start_idx - 15)
            if len(bars) - start_idx > 220:
                start_idx = len(bars) - 220
                box_start_idx = max(box_start_idx, start_idx)
            sliced = bars[start_idx:]
            if not sliced:
                raise ValueError("Empty sliced candle payload")

            box_start_unix = bars[box_start_idx][0]
            cmp_px = round(_safe_float(item.get("current_price"), sliced[-1][4]), 2)
            trig_buf = 0.15
            new_radar[key] = {
                "mode": "radar",
                "key": key,
                "symbol": sym,
                "timeframe": tf,
                "score": round(_safe_float(item.get("score")), 1),
                "resistance": res,
                "support": sup,
                "height_pct": round(_safe_float(item.get("height_pct")), 2),
                "bars": _safe_int(item.get("bars")),
                "touches": _safe_int(item.get("touches")),
                "days_in_zone": _safe_int(item.get("days_in_zone"), 1),
                "box_start_unix": box_start_unix,
                "cmp": cmp_px,
                "nearest_edge": item.get("nearest_edge") or "Resistance",
                "nearest_edge_pct": round(_safe_float(item.get("nearest_edge_pct")), 2),
                "breakout_buffer_pct": trig_buf,
                "up_trigger": round(res * (1.0 + trig_buf / 100.0), 2),
                "dn_trigger": round(sup * (1.0 - trig_buf / 100.0), 2),
                "candles": sliced,
            }
        except Exception as exc:
            failed += 1
            print(f"[!] Radar live chart warning for {key}: {exc}")
            prev_entry = prev_radar.get(key)
            if isinstance(prev_entry, dict) and isinstance(prev_entry.get("candles"), list) and prev_entry["candles"]:
                new_radar[key] = prev_entry

    out_payload = {
        "updated_ist": existing.get("updated_ist") or ist_now.strftime("%d %b %Y, %I:%M %p IST"),
        "updated_iso": existing.get("updated_iso") or ist_now.isoformat(),
        "charts": prev_charts,
        "radar_charts": new_radar,
    }
    if new_radar != prev_radar:
        os.makedirs(DASHBOARD_DIR, exist_ok=True)
        out_payload["radar_updated_ist"] = ist_now.strftime("%d %b %Y, %I:%M %p IST")
        out_payload["radar_updated_iso"] = ist_now.isoformat()
        _write_json_atomic(LIVE_CHARTS_FILE, out_payload)
        print(
            f"[+] Synced {LIVE_CHARTS_FILE} radar_charts: "
            f"{len(new_radar)} active ({fetched_count} fetched), {failed} failed."
        )
    else:
        print(f"[+] Radar live charts unchanged ({len(new_radar)} active).")


def export_dashboard_data(source="watchdog", candles_map=None, ist_now=None):
    """Build and write docs/dashboard_data.json for Cloudflare Workers static frontend."""
    if ist_now is None:
        ist_now = datetime.now(tz=IST)
    sync_iso = ist_now.isoformat()
    sync_label = ist_now.strftime("%d %b %Y, %I:%M %p IST")

    # Preserve prior sync timestamps and exact CMP values across scanner/watchdog runs
    prev_data = _load_json_safe(DASHBOARD_DATA_FILE, {})
    prev_meta = prev_data.get("meta", {}) if isinstance(prev_data, dict) else {}
    prev_cmp_map = {}
    if isinstance(prev_data, dict):
        for t in prev_data.get("open_trades", []):
            if isinstance(t, dict) and t.get("trade_id") and t.get("cmp") is not None:
                prev_cmp_map[t["trade_id"]] = _safe_float(t["cmp"], None)

    # 1. Load F&O-only Trade Journal
    raw_trades = []
    if os.path.exists(JOURNAL_FILE):
        with open(JOURNAL_FILE, "r", encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                if not r or not (r.get("trade_id") or "").strip():
                    continue
                if (r.get("segment") or "F&O").strip().lower() == "cash":
                    continue

                trade_id = r["trade_id"].strip()
                sym = (r.get("symbol") or "").strip().upper()
                tf = (r.get("timeframe") or "1h").strip().lower()
                direction = (r.get("direction") or "UPSIDE").strip().upper()
                status = (r.get("status") or "OPEN").strip().upper()
                entry_ts_str = (r.get("entry_ts") or "").strip()
                entry_px = round(_safe_float(r.get("entry_price")), 2)
                sl_px = round(_safe_float(r.get("sl_price")), 2)
                t1_px = round(_safe_float(r.get("target1_price")), 2)
                active_sl = round(_safe_float(r.get("active_sl"), sl_px), 2)
                ret_pct = round(_safe_float(r.get("return_pct")), 2)
                peak_pct = round(_safe_float(r.get("peak_pct")), 2)
                peak_px = round(_safe_float(r.get("peak_price"), entry_px), 2)
                max_dd = round(_safe_float(r.get("max_drawdown_pct")), 2)
                t1_hit = str(r.get("t1_hit", "")).strip().lower() == "true"
                t1_hit_ts = (r.get("t1_hit_ts") or "").strip()

                if t1_hit and t1_hit_ts:
                    t1_time_label, t1_days, t1_hours = _compute_t1_duration(entry_ts_str, t1_hit_ts)
                else:
                    t1_time_label, t1_days, t1_hours = "", None, None

                # Determine CMP for OPEN trades (live candle -> journal cmp column -> previous JSON CMP -> return_pct math)
                cmp_px = None
                if status == "OPEN":
                    cmp_px = _extract_live_cmp(candles_map, sym, tf)
                    if cmp_px is None and str(r.get("cmp", "")).strip():
                        parsed_cmp = _safe_float(r.get("cmp"), None)
                        if parsed_cmp is not None:
                            cmp_px = round(parsed_cmp, 2)
                    if cmp_px is None:
                        cmp_px = prev_cmp_map.get(trade_id)
                    if cmp_px is None and entry_px > 0:
                        if direction == "UPSIDE":
                            cmp_px = round(entry_px * (1.0 + ret_pct / 100.0), 2)
                        else:
                            cmp_px = round(entry_px * (1.0 - ret_pct / 100.0), 2)
                else:
                    cmp_px = round(_safe_float(r.get("exit_price"), _safe_float(r.get("cmp"), entry_px)), 2)

                # Progress & risk geometry for Open Positions UI
                t1_dist_total = abs(t1_px - entry_px)
                sl_dist_total = abs(entry_px - sl_px)
                if direction == "UPSIDE":
                    fav_move = (cmp_px - entry_px) if cmp_px is not None else 0.0
                    sl_move = active_sl - sl_px
                    dist_to_t1_pct = round(max(0.0, ((t1_px - cmp_px) / cmp_px) * 100.0), 2) if (cmp_px and cmp_px > 0) else 0.0
                    sl_buffer_pct = round(((cmp_px - active_sl) / cmp_px) * 100.0, 2) if (cmp_px and cmp_px > 0) else 0.0
                    sl_locked_pct = round(((active_sl - entry_px) / entry_px) * 100.0, 2) if entry_px > 0 else 0.0
                    t1_req_pct = round(((t1_px - entry_px) / entry_px) * 100.0, 2) if entry_px > 0 else 0.0
                    sl_req_pct = round(((entry_px - sl_px) / entry_px) * 100.0, 2) if entry_px > 0 else 0.0
                else:
                    fav_move = (entry_px - cmp_px) if cmp_px is not None else 0.0
                    sl_move = sl_px - active_sl
                    dist_to_t1_pct = round(max(0.0, ((cmp_px - t1_px) / cmp_px) * 100.0), 2) if (cmp_px and cmp_px > 0) else 0.0
                    sl_buffer_pct = round(((active_sl - cmp_px) / cmp_px) * 100.0, 2) if (cmp_px and cmp_px > 0) else 0.0
                    sl_locked_pct = round(((entry_px - active_sl) / entry_px) * 100.0, 2) if entry_px > 0 else 0.0
                    t1_req_pct = round(((entry_px - t1_px) / entry_px) * 100.0, 2) if entry_px > 0 else 0.0
                    sl_req_pct = round(((sl_px - entry_px) / entry_px) * 100.0, 2) if entry_px > 0 else 0.0

                # Scale: 0% = Initial SL, 33.3% = Entry, 100% = Target 1 (1:2 R:R)
                total_span = sl_dist_total + t1_dist_total
                if total_span > 0:
                    bar_pct = round(max(0.0, min(100.0, ((fav_move + sl_dist_total) / total_span) * 100.0)), 1)
                    active_sl_bar_pct = round(max(0.0, min(100.0, (sl_move / total_span) * 100.0)), 1)
                else:
                    bar_pct = 33.3
                    active_sl_bar_pct = 0.0

                to_t1_pct = round((fav_move / t1_dist_total) * 100.0, 1) if t1_dist_total > 0 else 0.0
                peak_2w_pct = round(_safe_float(r.get("peak_2w_pct"), peak_pct), 2)

                raw_trades.append({
                    "trade_id": trade_id,
                    "symbol": sym,
                    "segment": "F&O",
                    "timeframe": tf,
                    "direction": direction,
                    "side_label": "LONG" if direction == "UPSIDE" else "SHORT",
                    "resistance": round(_safe_float(r.get("resistance")), 2),
                    "support": round(_safe_float(r.get("support")), 2),
                    "height_pct": round(_safe_float(r.get("height_pct")), 2),
                    "score": round(_safe_float(r.get("score")), 1),
                    "entry_ts": entry_ts_str,
                    "entry_price": entry_px,
                    "cmp": cmp_px,
                    "sl_price": sl_px,
                    "active_sl": active_sl,
                    "target1_price": t1_px,
                    "t1_req_pct": t1_req_pct,
                    "sl_req_pct": sl_req_pct,
                    "vol_ratio": round(_safe_float(r.get("vol_ratio")), 2),
                    "gap_tag": (r.get("gap_tag") or "NONE").strip(),
                    "candle_strength": round(_safe_float(r.get("candle_strength")), 2),
                    "t1_hit": t1_hit,
                    "t1_hit_ts": t1_hit_ts,
                    "t1_time_label": t1_time_label,
                    "t1_days": t1_days,
                    "t1_hours": t1_hours,
                    "sl_locked_pct": sl_locked_pct,
                    "dist_to_t1_pct": dist_to_t1_pct,
                    "sl_buffer_pct": sl_buffer_pct,
                    "bar_pct": bar_pct,
                    "active_sl_bar_pct": active_sl_bar_pct,
                    "to_t1_pct": to_t1_pct,
                    "peak_price": peak_px,
                    "peak_pct": peak_pct,
                    "max_drawdown_pct": max_dd,
                    "exit_ts": (r.get("exit_ts") or "").strip(),
                    "exit_price": round(_safe_float(r.get("exit_price")), 2) if str(r.get("exit_price", "")).strip() else None,
                    "exit_reason": (r.get("exit_reason") or "").strip(),
                    "sl_protected": bool(
                        status == "OPEN"
                        and not t1_hit
                        and entry_px > 0
                        and (
                            (direction == "UPSIDE" and active_sl > entry_px)
                            or (direction != "UPSIDE" and active_sl < entry_px)
                        )
                    ),
                    "return_pct": ret_pct,
                    "bars_held": _safe_int(r.get("bars_held")),
                    "status": status,
                    "peak_2w_price": round(_safe_float(r.get("peak_2w_price"), peak_px), 2),
                    "peak_2w_pct": peak_2w_pct,
                    "peak_2w_date": (r.get("peak_2w_date") or "").strip(),
                    "track_2w_status": (r.get("track_2w_status") or "").strip(),
                    "hit_t1_in_2w": bool(t1_req_pct > 0 and peak_2w_pct >= t1_req_pct),
                    "tv_url": _to_tv_url(sym, tf),
                })

    open_trades = sorted(
        [t for t in raw_trades if t["status"] == "OPEN"],
        key=lambda x: (not x["t1_hit"], -x["return_pct"]),
    )
    closed_trades = sorted(
        [t for t in raw_trades if t["status"] == "CLOSED"],
        key=lambda x: x["exit_ts"] or x["entry_ts"],
        reverse=True,
    )
    sync_closed_charts(closed_trades, candles_map=candles_map, ist_now=ist_now)

    # 2. Load F&O-only Active Radar (watchlist.json + alert_history.json)
    watchlist = _load_json_safe(WATCHLIST_FILE, [])
    history = _load_json_safe(ALERT_HISTORY_FILE, {})
    if not isinstance(watchlist, list):
        watchlist = []
    if not isinstance(history, dict):
        history = {}

    radar_items = []
    for item in watchlist:
        if not isinstance(item, dict):
            continue
        if (item.get("segment") or "F&O").strip().lower() == "cash":
            continue
        sym = str(item.get("symbol") or "").strip().upper()
        tf = str(item.get("timeframe") or "1h").strip().lower()
        key = item.get("key") or f"NSE:{sym}|{tf}"
        rec = history.get(key, {}) if isinstance(history.get(key), dict) else {}

        res = round(_safe_float(item.get("resistance")), 2)
        sup = round(_safe_float(item.get("support")), 2)
        cur = round(_safe_float(item.get("current_price")), 2)
        box_pos = round(max(0.0, min(100.0, ((cur - sup) / (res - sup)) * 100.0)), 1) if res > sup else 50.0

        radar_items.append({
            "key": key,
            "symbol": sym,
            "segment": "F&O",
            "timeframe": tf,
            "current_price": cur,
            "resistance": res,
            "support": sup,
            "height_pct": round(_safe_float(item.get("height_pct")), 2),
            "bars": _safe_int(item.get("bars")),
            "touches": _safe_int(item.get("touches")),
            "score": round(_safe_float(item.get("score")), 1),
            "dist_res_pct": round(_safe_float(item.get("dist_res_pct")), 2),
            "dist_sup_pct": round(_safe_float(item.get("dist_sup_pct")), 2),
            "nearest_edge": item.get("nearest_edge") or "Resistance",
            "nearest_edge_pct": round(_safe_float(item.get("nearest_edge_pct")), 2),
            "box_position_pct": box_pos,
            "days_in_zone": _safe_int(rec.get("days_in_zone"), 1),
            "first_alert_date": rec.get("first_alert_date", ""),
            "is_reentry": bool(rec.get("reentered_today", False)),
            "tv_url": _to_tv_url(sym, tf),
        })

    radar_items.sort(key=lambda x: (x["nearest_edge_pct"], -x["score"]))
    sync_radar_live_charts(radar_items, candles_map=candles_map, ist_now=ist_now)

    # 3. Equity Curve (chronological closed trades + live MTM endpoint)
    closed_chrono = sorted(closed_trades, key=lambda x: x["exit_ts"] or x["entry_ts"])
    equity_curve = [{"label": "Start", "cum_pct": 0.0, "trade_pct": 0.0, "symbol": "", "type": "start"}]
    running = 0.0
    for t in closed_chrono:
        running = round(running + t["return_pct"], 2)
        dt_lbl = (t["exit_ts"] or t["entry_ts"])[5:10]
        equity_curve.append({
            "label": f"{t['symbol']} ({dt_lbl})",
            "cum_pct": running,
            "trade_pct": t["return_pct"],
            "symbol": t["symbol"],
            "timeframe": t["timeframe"],
            "side": t["side_label"],
            "type": "closed",
        })

    open_net_mtm = round(sum(t["return_pct"] for t in open_trades), 2)
    if open_trades:
        equity_curve.append({
            "label": f"Live (+{len(open_trades)} Open)",
            "cum_pct": round(running + open_net_mtm, 2),
            "trade_pct": open_net_mtm,
            "symbol": "OPEN MTM",
            "type": "open_mtm",
        })

    # 4. Summary & Breakdowns (T1-based Strategy Win Rate)
    overall = _compute_group_stats(raw_trades)
    t1_rate = round((overall["t1_hits"] / overall["total"]) * 100.0, 1) if overall["total"] else 0.0
    summary = {
        "total_trades": overall["total"],
        "open_count": len(open_trades),
        "open_green_count": sum(1 for t in open_trades if t["return_pct"] > 0),
        "closed_count": len(closed_trades),
        "closed_wins": overall["closed_wins"],
        "closed_losses": overall["losses"],
        "closed_win_rate_pct": overall["closed_win_rate_pct"],
        "strategy_wins": overall["wins"],
        "strategy_trailing_wins": overall["trailing_wins"],
        "strategy_losses": overall["losses"],
        "protected_exits": overall["protected_exits"],
        "strategy_pending": overall["pending"],
        "strategy_resolved": overall["resolved"],
        "strategy_win_rate_pct": overall["win_rate_pct"],
        "closed_net_return_pct": overall["closed_net_pct"],
        "closed_avg_return_pct": round(overall["closed_net_pct"] / len(closed_trades), 2) if closed_trades else 0.0,
        "open_net_mtm_pct": open_net_mtm,
        "all_net_mtm_pct": overall["net_mtm_pct"],
        "t1_hit_count": overall["t1_hits"],
        "t1_hit_rate_pct": t1_rate,
        "radar_count": len(radar_items),
        "radar_1h_count": sum(1 for r in radar_items if r["timeframe"] == "1h"),
        "radar_15m_count": sum(1 for r in radar_items if r["timeframe"] == "15m"),
        "stopped_then_t1_2w_count": sum(1 for t in closed_trades if not t["t1_hit"] and t["hit_t1_in_2w"]),
    }

    breakdowns = {
        "by_timeframe": {
            "1h": _compute_group_stats([t for t in raw_trades if t["timeframe"] == "1h"]),
            "15m": _compute_group_stats([t for t in raw_trades if t["timeframe"] == "15m"]),
        },
        "by_direction": {
            "UPSIDE": _compute_group_stats([t for t in raw_trades if t["direction"] == "UPSIDE"]),
            "DOWNSIDE": _compute_group_stats([t for t in raw_trades if t["direction"] == "DOWNSIDE"]),
        },
    }

    meta = {
        "generated_at_iso": prev_meta.get("generated_at_iso", sync_iso) if source == "backfill" else sync_iso,
        "generated_at_ist": prev_meta.get("generated_at_ist", sync_label) if source == "backfill" else sync_label,
        "last_source": prev_meta.get("last_source", source) if source == "backfill" else source,
        "last_watchdog_sync_ist": sync_label if source == "watchdog" else prev_meta.get("last_watchdog_sync_ist", "Pending"),
        "last_scanner_sync_ist": sync_label if source == "scanner" else prev_meta.get("last_scanner_sync_ist", "Pending"),
        "universe": "NSE F&O Only",
    }

    payload = {
        "meta": meta,
        "summary": summary,
        "breakdowns": breakdowns,
        "equity_curve": equity_curve,
        "open_trades": open_trades,
        "radar": radar_items,
        "closed_trades": closed_trades,
    }

    os.makedirs(DASHBOARD_DIR, exist_ok=True)
    with open(DASHBOARD_DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)

    print(
        f"[+] Exported {DASHBOARD_DATA_FILE} ({source}): "
        f"{len(open_trades)} open, {len(radar_items)} radar, {len(closed_trades)} closed."
    )
    return payload


if __name__ == "__main__":
    export_dashboard_data(source="backfill")
