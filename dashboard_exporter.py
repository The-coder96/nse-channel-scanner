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
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")

WATCHLIST_FILE = "watchlist.json"
ALERT_HISTORY_FILE = "alert_history.json"
JOURNAL_FILE = "trade_journal.csv"
DASHBOARD_DIR = "docs"
DASHBOARD_DATA_FILE = os.path.join(DASHBOARD_DIR, "dashboard_data.json")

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
- Pending: open trades that have not hit T1 or SL yet (excluded from win-rate denominator)
    """
    total = len(rows)
    closed = [r for r in rows if r["status"] == "CLOSED"]
    open_rows = [r for r in rows if r["status"] == "OPEN"]

    t1_hits = sum(1 for r in rows if r["t1_hit"])
    trailing_wins = sum(1 for r in open_rows if r["t1_hit"])
    closed_wins = sum(1 for r in closed if r["t1_hit"])
    losses = sum(1 for r in closed if not r["t1_hit"])
    pending = len(open_rows) - trailing_wins
    resolved = t1_hits + losses

    win_rate = round((t1_hits / resolved) * 100.0, 1) if resolved else 0.0
    closed_win_rate = round((closed_wins / len(closed)) * 100.0, 1) if closed else 0.0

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
        "generated_at_iso": sync_iso,
        "generated_at_ist": sync_label,
        "last_source": source,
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
