#!/usr/bin/env python3
"""Generate the static GitHub Pages dashboard (docs/index.html, docs/data.json) from spreads.db."""

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from signals import build_v2

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "spreads.db")
DOCS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs")

HISTORY_DAYS = 90
CALENDAR_DAYS_AHEAD = 30
CALENDAR_HEADLINE_DAYS_BACK = 7
TOP_HEADLINES_COUNT = 10

# Acute-panic override: an isolated extreme VIX close forces High Alert on its
# own, regardless of the other flags. Added because backtesting against full
# VIX history (CBOE, 1990-2026) showed the 2008 GFC (VIX 80.86) and 2020 COVID
# crash (VIX 82.69, the all-time record) both only reached "Elevated" under
# the normal 2+ flags rule -- the yield curve wasn't inverted on either peak
# day, since the Fed cuts hard during acute panics, steepening rather than
# inverting the curve. 40 sits just above the 97.5th percentile (38.87) of
# that 36-year history and captures 33 distinct crisis episodes averaging
# about one per year, including both 2008's and 2020's peaks, while excluding
# most routine single-day spikes.
CRISIS_VIX_THRESHOLD = 40


def status_t10y2y(v):
    if v is None:
        return None
    if v > 0.25:
        return "Calm"
    if v >= 0:
        return "Watch"
    return "Alert"


def status_hy(v_pct):
    if v_pct is None:
        return None
    bps = v_pct * 100
    if bps < 400:
        return "Calm"
    if bps <= 500:
        return "Watch"
    return "Alert"


def status_vix(v):
    if v is None:
        return None
    if v < 15:
        return "Calm"
    if v < 20:
        return "Normal"
    if v < 25:
        return "Elevated"
    return "High"


def status_vix_term(spread):
    """spread = VIX3M - VIX9D. Calibrated against CBOE history since 2015:
    ~70% of days sit at spread >= 2 (normal contango), ~17% land 0-2
    (flattening), ~13% go negative (backwardation/inversion) -- which
    historically clusters around acute stress episodes."""
    if spread is None:
        return None
    if spread >= 2:
        return "Calm"
    if spread >= 0:
        return "Watch"
    return "Alert"


def status_momentum(pct_change, calm_bound, watch_bound):
    """Generic rate-of-change status: |pct_change| below calm_bound is Calm,
    up to watch_bound is Watch, beyond that is Alert. Used for DXY and gold,
    which don't have an inherent "crisis level" the way spreads/VIX do --
    large, fast moves are the more meaningful stress signal for these two."""
    if pct_change is None:
        return None
    abs_change = abs(pct_change)
    if abs_change < calm_bound:
        return "Calm"
    if abs_change <= watch_bound:
        return "Watch"
    return "Alert"


def pct_change_over(history, periods=20):
    """Percent change from `periods` readings ago to the latest reading."""
    if len(history) <= periods:
        return None
    old = history[-(periods + 1)]["value"]
    new = history[-1]["value"]
    if not old:
        return None
    return (new - old) / old * 100


# Maps each indicator's own status vocabulary onto the shared calm/watch/alert
# scale the composite formula counts against. VIX's Normal tier counts as calm;
# Elevated/High count as watch/alert respectively.
WATCH_ALERT_MAP = {
    "t10y2y": {"Calm": "calm", "Watch": "watch", "Alert": "alert"},
    "hy": {"Calm": "calm", "Watch": "watch", "Alert": "alert"},
    "vix": {"Calm": "calm", "Normal": "calm", "Elevated": "watch", "High": "alert"},
}


def composite_status(flags):
    alerts = flags.count("alert")
    watches = flags.count("watch")
    if alerts >= 2:
        return "High Alert"
    if alerts == 1 or watches >= 3:
        return "Elevated"
    if watches >= 1:
        return "Mild Watch"
    return "Calm"


def apply_vix_term_modifier(vix_flag, term_status):
    """VIX close and VIX term structure both measure volatility -- just from
    different angles (current level vs. shape of the curve). Giving both a
    fully independent vote in the composite would silently over-weight vol
    relative to rates/credit (a single vol event could swing the composite by
    2 flags out of what's really still 3 underlying signal sources). Instead,
    term structure acts as a severity modifier on the existing VIX flag:
      - contango (not inverted): no change, regardless of VIX level
      - VIX watch (Elevated) + inverted: escalate watch -> alert, since
        inversion confirms the stress is acute, not just elevated
      - VIX already alert (High): no change, already at max severity
      - VIX calm + inverted: term structure can occasionally lead a VIX
        spike, so rather than being silently suppressed by the calm VIX
        reading, this becomes its own standalone watch flag.
    Returns (effective_vix_flag, extra_flag_or_None, note_or_None).
    """
    if term_status != "Alert":  # not inverted (Alert == spread < 0 == backwardation)
        return vix_flag, None, None

    if vix_flag == "watch":
        return "alert", None, (
            "VIX term structure is inverted (VIX9D > VIX3M), confirming acute stress — "
            "escalated the VIX flag from watch to alert in the composite."
        )
    if vix_flag == "alert":
        return "alert", None, (
            "VIX term structure inversion confirms already-flagged stress; "
            "no further escalation (already at max severity)."
        )
    return vix_flag, "watch", (
        "VIX term structure is inverted while VIX close is still calm — flagged as its own "
        "standalone watch in the composite, since inversion can occasionally lead a VIX spike."
    )


def apply_crisis_override(composite, vix_val):
    """Acute-panic override: an isolated extreme VIX close forces High Alert
    on its own, as an OR alongside the normal 2+ flags path -- not a
    replacement for it. Without this, an isolated vol shock can get stuck at
    "Elevated" just because the curve/credit spread haven't caught up yet
    (see CRISIS_VIX_THRESHOLD's docstring for the backtest that motivated
    this). Returns (final_composite, note_or_None)."""
    if vix_val is None or vix_val < CRISIS_VIX_THRESHOLD:
        return composite, None
    if composite == "High Alert":
        return composite, None
    return "High Alert", (
        f"VIX crisis override: VIX closed at {vix_val:.2f}, above the acute-panic threshold of "
        f"{CRISIS_VIX_THRESHOLD} — forced to High Alert regardless of the other flags."
    )


def fetch_history(conn, table, date_col, value_col, since):
    rows = conn.execute(
        f"SELECT {date_col}, {value_col} FROM {table} WHERE {date_col} >= ? AND {value_col} IS NOT NULL ORDER BY {date_col}",
        (since,),
    ).fetchall()
    return [{"date": r[0], "value": r[1]} for r in rows]


def fetch_latest(conn, table, date_col, value_col):
    row = conn.execute(
        f"SELECT {date_col}, {value_col} FROM {table} WHERE {value_col} IS NOT NULL ORDER BY {date_col} DESC LIMIT 1"
    ).fetchone()
    if not row:
        return None, None
    return row[0], row[1]


def fetch_top_headlines(conn, limit):
    rows = conn.execute(
        "SELECT headline, source, link, published_at FROM headlines ORDER BY published_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [{"headline": r[0], "source": r[1], "link": r[2], "published_at": r[3]} for r in rows]


def fetch_upcoming_calendar(conn, days_ahead, headline_days_back):
    today_date = datetime.now(timezone.utc).date()
    today = today_date.isoformat()
    start = (today_date - timedelta(days=headline_days_back)).isoformat()
    cutoff = (today_date + timedelta(days=days_ahead)).isoformat()
    rows = conn.execute(
        """
        SELECT c.event_date, c.event_name, h.headline, h.source, h.link
        FROM econ_calendar c
        LEFT JOIN event_headlines h
            ON h.event_date = c.event_date AND h.event_name = c.event_name
        WHERE c.event_date >= ? AND c.event_date <= ?
        ORDER BY c.event_date, c.event_name
        """,
        (start, cutoff),
    ).fetchall()
    events = []
    for event_date, event_name, headline, source, link in rows:
        entry = {"date": event_date, "name": event_name, "is_past": event_date < today, "headline": None}
        if headline:
            entry["headline"] = {"text": headline, "source": source, "link": link}
        events.append(entry)
    return events


def fetch_latest_multi(conn, table, date_col, value_cols):
    cols = ", ".join(value_cols)
    row = conn.execute(
        f"SELECT {date_col}, {cols} FROM {table} ORDER BY {date_col} DESC LIMIT 1"
    ).fetchone()
    if not row:
        return None, {c: None for c in value_cols}
    return row[0], dict(zip(value_cols, row[1:]))


def fetch_history_multi(conn, table, date_col, value_cols, since):
    cols = ", ".join(value_cols)
    rows = conn.execute(
        f"SELECT {date_col}, {cols} FROM {table} WHERE {date_col} >= ? ORDER BY {date_col}",
        (since,),
    ).fetchall()
    result = []
    for r in rows:
        entry = {"date": r[0]}
        entry.update(dict(zip(value_cols, r[1:])))
        result.append(entry)
    return result


def fetch_latest_intraday_session(conn):
    """Returns the most recent day of vix_intraday readings -- not necessarily
    today's, since the hourly workflow only runs on weekday market hours. On
    weekends/holidays this naturally falls back to the last trading day's data."""
    latest_ts = conn.execute(
        "SELECT MAX(timestamp) FROM vix_intraday"
    ).fetchone()[0]
    if not latest_ts:
        return None, [], None
    session_date = latest_ts[:10]
    rows = conn.execute(
        "SELECT timestamp, vix_value FROM vix_intraday WHERE timestamp LIKE ? ORDER BY timestamp",
        (f"{session_date}%",),
    ).fetchall()
    series = [{"timestamp": r[0], "value": r[1]} for r in rows]
    latest = series[-1] if series else None
    return latest, series, session_date


def build_data(conn):
    since = (datetime.now(timezone.utc) - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")

    t10y2y_date, t10y2y_val = fetch_latest(conn, "spreads", "date", "t10y2y")
    hy_date, hy_val = fetch_latest(conn, "spreads", "date", "bamlh0a0hym2")
    vix_date, vix_val = fetch_latest(conn, "vix_eod", "date", "vix_close")

    t10y2y_status = status_t10y2y(t10y2y_val)
    hy_status = status_hy(hy_val)
    vix_status = status_vix(vix_val)

    vixterm_date, vixterm_vals = fetch_latest_multi(conn, "vix_term", "date", ["vix9d", "vix", "vix3m"])
    vixterm_history = fetch_history_multi(conn, "vix_term", "date", ["vix9d", "vix", "vix3m"], since)
    vixterm_spread = None
    if vixterm_vals.get("vix3m") is not None and vixterm_vals.get("vix9d") is not None:
        vixterm_spread = vixterm_vals["vix3m"] - vixterm_vals["vix9d"]
    vixterm_status = status_vix_term(vixterm_spread)

    vix_flag_raw = WATCH_ALERT_MAP["vix"][vix_status] if vix_status else "calm"
    if vixterm_status:
        vix_flag_effective, vixterm_extra_flag, vixterm_note = apply_vix_term_modifier(vix_flag_raw, vixterm_status)
    else:
        vix_flag_effective, vixterm_extra_flag, vixterm_note = vix_flag_raw, None, None

    flags = [
        WATCH_ALERT_MAP["t10y2y"][t10y2y_status] if t10y2y_status else "calm",
        WATCH_ALERT_MAP["hy"][hy_status] if hy_status else "calm",
        vix_flag_effective,
    ]
    if vixterm_extra_flag:
        flags.append(vixterm_extra_flag)
    composite = composite_status(flags)
    composite, crisis_override_note = apply_crisis_override(composite, vix_val)

    intraday_latest, intraday_series, intraday_session_date = fetch_latest_intraday_session(conn)
    today_str = datetime.now(timezone.utc).date().isoformat()
    intraday_is_stale = intraday_session_date is not None and intraday_session_date != today_str

    dxy_date, dxy_val = fetch_latest(conn, "dxy", "date", "dxy_close")
    dxy_history = fetch_history(conn, "dxy", "date", "dxy_close", since)
    dxy_pct20 = pct_change_over(dxy_history, 20)
    dxy_status = status_momentum(dxy_pct20, 2, 4)

    gold_date, gold_val = fetch_latest(conn, "gold", "date", "gold_close")
    gold_history = fetch_history(conn, "gold", "date", "gold_close", since)
    gold_pct20 = pct_change_over(gold_history, 20)
    gold_status = status_momentum(gold_pct20, 6, 12)

    upcoming_events = fetch_upcoming_calendar(conn, CALENDAR_DAYS_AHEAD, CALENDAR_HEADLINE_DAYS_BACK)
    top_headlines = fetch_top_headlines(conn, TOP_HEADLINES_COUNT)
    calendar_last_refreshed = conn.execute("SELECT MAX(updated_at) FROM econ_calendar").fetchone()[0]

    data = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "composite": {
            "status": composite,
            "watches": flags.count("watch"),
            "alerts": flags.count("alert"),
            "vix_term_note": vixterm_note,
            "crisis_override_note": crisis_override_note,
        },
        "indicators": {
            "t10y2y": {
                "label": "10Y-2Y Treasury Spread",
                "latest_date": t10y2y_date,
                "latest_value": t10y2y_val,
                "unit": "pp",
                "status": t10y2y_status,
                "thresholds": "Calm >0.25 · Watch 0–0.25 · Alert <0",
                "history": fetch_history(conn, "spreads", "date", "t10y2y", since),
            },
            "hy": {
                "label": "ICE BofA High Yield Spread",
                "latest_date": hy_date,
                "latest_value": hy_val,
                "latest_value_bps": (hy_val * 100) if hy_val is not None else None,
                "unit": "pp",
                "status": hy_status,
                "thresholds": "Calm <400bps · Watch 400–500bps · Alert >500bps",
                "history": fetch_history(conn, "spreads", "date", "bamlh0a0hym2", since),
            },
            "vix": {
                "label": "VIX (Close)",
                "latest_date": vix_date,
                "latest_value": vix_val,
                "unit": "",
                "status": vix_status,
                "thresholds": "Calm <15 · Normal 15–20 · Elevated 20–25 · High >25",
                "history": fetch_history(conn, "vix_eod", "date", "vix_close", since),
            },
            "vix_term": {
                "label": "VIX Term Structure (VIX3M − VIX9D)",
                "subtitle": "Longer-dated minus near-term VIX; below zero means fear is concentrated in the next few days.",
                "latest_date": vixterm_date,
                "vix9d": vixterm_vals.get("vix9d"),
                "vix": vixterm_vals.get("vix"),
                "vix3m": vixterm_vals.get("vix3m"),
                "spread": vixterm_spread,
                "unit": "",
                "status": vixterm_status,
                "thresholds": "Calm: spread ≥2 (contango) · Watch 0–2 (flattening) · Alert <0 (inverted)",
                "history": vixterm_history,
            },
            "dxy": {
                "label": "US Dollar Index (DXY)",
                "latest_date": dxy_date,
                "latest_value": dxy_val,
                "pct_change_20d": dxy_pct20,
                "unit": "",
                "status": dxy_status,
                "thresholds": "Based on 20-day move: Calm <2% · Watch 2–4% · Alert >4%",
                "history": dxy_history,
            },
            "gold": {
                "label": "Gold (GC=F)",
                "latest_date": gold_date,
                "latest_value": gold_val,
                "pct_change_20d": gold_pct20,
                "unit": "$",
                "status": gold_status,
                "thresholds": "Based on 20-day move: Calm <6% · Watch 6–12% · Alert >12%",
                "history": gold_history,
            },
        },
        "vix_intraday": {
            "latest": intraday_latest,
            "series": intraday_series,
            "session_date": intraday_session_date,
            "is_stale": intraday_is_stale,
        },
        "econ_calendar": {
            "days_ahead": CALENDAR_DAYS_AHEAD,
            "events": upcoming_events,
            "last_refreshed": calendar_last_refreshed,
        },
        "headlines": top_headlines,
        # v2: extra signals by theme plus the trend-of-trends roll-up. Kept
        # separate from "composite" on purpose -- see signals.py.
        "v2": build_v2(conn),
    }
    return data


HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Market Signal Tracker</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
<style>
  :root {
    --bg: #0b0f14;
    --card: #151b23;
    --border: #2a313c;
    --text: #e6edf3;
    --muted: #8b949e;
    --calm: #2ea043;
    --watch: #d29922;
    --alert: #f85149;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    padding: 24px;
  }
  h1 { font-size: 1.4rem; margin: 0 0 4px; }
  .updated { color: var(--muted); font-size: 0.85rem; margin-bottom: 20px; }
  .composite {
    display: inline-block;
    padding: 10px 18px;
    border-radius: 8px;
    font-weight: 600;
    font-size: 1.1rem;
    margin-bottom: 24px;
    border: 1px solid var(--border);
  }
  .composite-note {
    color: var(--muted);
    font-size: 0.8rem;
    max-width: 480px;
    margin: -16px 0 24px;
    line-height: 1.4;
  }
  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    gap: 16px;
    margin-bottom: 28px;
  }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px;
    position: relative;
    cursor: pointer;
  }
  .card h3 { margin: 0 0 6px; font-size: 0.95rem; color: var(--muted); font-weight: 500; }
  .card .value { font-size: 1.8rem; font-weight: 700; margin-bottom: 6px; }
  .pill {
    display: inline-block;
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 0.8rem;
    font-weight: 600;
  }
  .card .thresholds {
    color: var(--muted);
    font-size: 0.75rem;
    margin-top: 8px;
    display: none;
  }
  .card:hover .thresholds, .card.expanded .thresholds { display: block; }
  .info-hint {
    position: absolute;
    top: 12px;
    right: 14px;
    color: var(--muted);
    font-size: 0.8rem;
    opacity: 0.6;
  }
  .card:hover .info-hint, .card.expanded .info-hint { opacity: 0; }
  .stale-note { color: var(--muted); font-size: 0.75rem; margin-top: 4px; }
  .as-of { color: var(--muted); font-size: 0.78rem; margin: 2px 0 8px; }
  .section-as-of { color: var(--muted); font-size: 0.78rem; font-weight: 400; margin-left: 8px; }
  .status-Calm, .status-Normal { background: rgba(46,160,67,0.15); color: var(--calm); }
  .status-Watch, .status-Elevated { background: rgba(210,153,34,0.15); color: var(--watch); }
  .status-Alert, .status-High { background: rgba(248,81,73,0.15); color: var(--alert); }
  .composite-Calm { background: rgba(46,160,67,0.15); color: var(--calm); border-color: var(--calm); }
  .composite-Mild-Watch { background: rgba(210,153,34,0.15); color: var(--watch); border-color: var(--watch); }
  .composite-Elevated { background: rgba(210,153,34,0.25); color: var(--watch); border-color: var(--watch); }
  .composite-High-Alert { background: rgba(248,81,73,0.2); color: var(--alert); border-color: var(--alert); }
  .charts {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
    gap: 16px;
  }
  .chart-card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px;
  }
  .chart-card h3 { margin: 0 0 10px; font-size: 0.95rem; color: var(--muted); font-weight: 500; }
  .no-data { color: var(--muted); font-size: 0.85rem; }
  .section-title { font-size: 1rem; font-weight: 600; margin: 28px 0 12px; }
  .calendar-card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 4px 16px;
    max-width: 600px;
  }
  .calendar-row {
    padding: 10px 0;
    border-bottom: 1px solid var(--border);
  }
  .calendar-row:last-child { border-bottom: none; }
  .calendar-row-main { display: flex; justify-content: space-between; gap: 16px; }
  .calendar-date { color: var(--muted); font-size: 0.85rem; white-space: nowrap; }
  .calendar-name { font-size: 0.9rem; text-align: right; }
  .calendar-headline { margin-top: 6px; font-size: 0.8rem; text-align: right; }
  .calendar-headline a { color: var(--text); text-decoration: none; }
  .calendar-headline a:hover { text-decoration: underline; }
  .calendar-headline .source { color: var(--muted); }
  .headlines-card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 4px 16px;
    max-width: 600px;
    max-height: 360px;
    overflow-y: auto;
  }
  .headline-row {
    padding: 10px 0;
    border-bottom: 1px solid var(--border);
  }
  .headline-row:last-child { border-bottom: none; }
  .headline-row a { color: var(--text); text-decoration: none; font-size: 0.9rem; }
  .headline-row a:hover { text-decoration: underline; }
  .headline-meta { color: var(--muted); font-size: 0.75rem; margin-top: 3px; }
  .card .about { color: var(--muted); font-size: 0.75rem; margin-top: 8px; line-height: 1.4; display: none; }
  .card:hover .about, .card.expanded .about { display: block; }
  .card .subtitle { color: var(--muted); font-size: 0.78rem; margin: -2px 0 8px; line-height: 1.35; }
  .card .detail { color: var(--muted); font-size: 0.8rem; margin: 6px 0 0; }
  .group-title { font-size: 1rem; font-weight: 600; margin: 36px 0 12px; }
  .trend-card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px;
    margin-bottom: 28px;
  }
  .trend-headline { font-size: 1.15rem; font-weight: 600; margin: 8px 0 4px; }
  .trend-method { color: var(--muted); font-size: 0.78rem; line-height: 1.4; max-width: 720px; margin-bottom: 12px; }
  .trend-layout { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 20px; }
  .trend-table { width: 100%; border-collapse: collapse; font-size: 0.85rem; }
  .trend-table th { text-align: left; color: var(--muted); font-weight: 500; padding: 6px 8px; border-bottom: 1px solid var(--border); }
  .trend-table td { padding: 6px 8px; border-bottom: 1px solid var(--border); }
  .trend-table tr:last-child td { border-bottom: none; }
  .trend-chart-title { color: var(--muted); font-size: 0.8rem; margin-bottom: 6px; }
  .trend-key { margin-top: 16px; border-top: 1px solid var(--border); padding-top: 12px; max-width: 820px; }
  .trend-key-title { font-size: 0.85rem; font-weight: 600; margin-bottom: 6px; }
  .trend-key ul { margin: 0; padding-left: 18px; color: var(--muted); font-size: 0.8rem; line-height: 1.45; }
  .trend-key li { margin-bottom: 4px; }
  .trend-key b { color: var(--text); font-weight: 600; }
  .trend-toggles { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; }
  .trend-toggle {
    background: transparent;
    color: var(--muted);
    border: 1px solid var(--border);
    border-radius: 999px;
    padding: 5px 12px;
    font-size: 0.8rem;
    cursor: pointer;
    font-family: inherit;
  }
  .trend-toggle.on { background: rgba(88,166,255,0.15); color: var(--text); border-color: #58a6ff; }
  .trend-toggle-count { color: var(--muted); margin-left: 4px; font-variant-numeric: tabular-nums; }
  .trend-toggle-all { border-style: dashed; }
  .state-deteriorating { background: rgba(248,81,73,0.15); color: var(--alert); }
  .state-steady { background: rgba(139,148,158,0.15); color: var(--muted); }
  .state-improving { background: rgba(46,160,67,0.15); color: var(--calm); }
</style>
</head>
<body>
  <h1>Market Signal Tracker</h1>
  <div class="updated" id="updated"></div>

  <div class="section-title" id="calendar-title" style="margin-top: 0;"></div>
  <div class="calendar-card" id="calendar-list"></div>

  <div class="section-title">Top Headlines<span class="section-as-of" id="headlines-as-of"></span></div>
  <div class="headlines-card" id="headlines-list"></div>

  <div class="composite" id="composite" style="margin-top: 28px;"></div>

  <div class="section-title" style="margin-top: 0;">Trend of Trends<span class="section-as-of" id="trend-as-of"></span></div>
  <div class="trend-card" id="trend"></div>

  <div class="grid" id="cards"></div>

  <div class="charts">
    <div class="chart-card"><h3>10Y-2Y Treasury Spread</h3><canvas id="chart-t10y2y" height="180"></canvas></div>
    <div class="chart-card"><h3>ICE BofA High Yield Spread</h3><canvas id="chart-hy" height="180"></canvas></div>
    <div class="chart-card"><h3>VIX (Daily Close)</h3><canvas id="chart-vix" height="180"></canvas></div>
    <div class="chart-card"><h3>VIX Intraday (most recent session)</h3><canvas id="chart-intraday" height="180"></canvas></div>
    <div class="chart-card"><h3>VIX Term Structure (VIX9D / VIX / VIX3M)</h3><canvas id="chart-vixterm" height="180"></canvas></div>
    <div class="chart-card"><h3>US Dollar Index (DXY)</h3><canvas id="chart-dxy" height="180"></canvas></div>
    <div class="chart-card"><h3>Gold (GC=F)</h3><canvas id="chart-gold" height="180"></canvas></div>
  </div>

  <div id="v2-groups"></div>

<script>
const DATA = __DATA_JSON__;

document.getElementById("updated").textContent =
  "Last updated: " + new Date(DATA.generated_at).toLocaleString();

const compositeEl = document.getElementById("composite");
compositeEl.textContent = DATA.composite.status;
compositeEl.className = "composite composite-" + DATA.composite.status.replace(/ /g, "-");

const compositeNotes = [DATA.composite.crisis_override_note, DATA.composite.vix_term_note].filter(Boolean);
let anchorEl = compositeEl;
for (const note of compositeNotes) {
  const noteEl = document.createElement("div");
  noteEl.className = "composite-note";
  noteEl.textContent = note;
  anchorEl.insertAdjacentElement("afterend", noteEl);
  anchorEl = noteEl;
}

function formatAsOfDate(dateStr) {
  if (!dateStr) return "";
  const d = new Date(dateStr + "T00:00:00");
  return d.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
}
function formatAsOfDateTime(isoStr) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  return d.toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

const cardsEl = document.getElementById("cards");
function renderCard(ind, valueText) {
  if (!ind.status) {
    return `<div class="card"><h3>${ind.label}</h3><div class="no-data">No data available</div></div>`;
  }
  return `<div class="card">
    <span class="info-hint">ⓘ</span>
    <h3>${ind.label}</h3>
    <div class="value">${valueText}</div>
    <div class="as-of">As of ${formatAsOfDate(ind.latest_date)}</div>
    <span class="pill status-${ind.status.replace(/ /g, "-")}">${ind.status}</span>
    <div class="thresholds">${ind.thresholds}</div>
  </div>`;
}
cardsEl.innerHTML =
  renderCard(DATA.indicators.t10y2y, DATA.indicators.t10y2y.latest_value !== null ? DATA.indicators.t10y2y.latest_value.toFixed(2) : "") +
  renderCard(DATA.indicators.hy, DATA.indicators.hy.latest_value !== null ? DATA.indicators.hy.latest_value.toFixed(2) + "% (" + Math.round(DATA.indicators.hy.latest_value_bps) + " bps)" : "") +
  renderCard(DATA.indicators.vix, DATA.indicators.vix.latest_value !== null ? DATA.indicators.vix.latest_value.toFixed(2) : "") +
  (function() {
    const iv = DATA.vix_intraday.latest;
    if (!iv) return `<div class="card"><h3>VIX Intraday (latest)</h3><div class="no-data">No reading available (outside market hours)</div></div>`;
    let staleNote = "";
    if (DATA.vix_intraday.is_stale && DATA.vix_intraday.session_date) {
      const d = new Date(DATA.vix_intraday.session_date + "T00:00:00");
      const label = d.toLocaleDateString(undefined, { weekday: "long", month: "short", day: "numeric" });
      staleNote = `<div class="stale-note">Showing ${label} — markets closed</div>`;
    }
    return `<div class="card"><h3>VIX Intraday (latest)</h3><div class="value">${iv.value.toFixed(2)}</div><div class="as-of">As of ${formatAsOfDateTime(iv.timestamp)}</div>${staleNote}</div>`;
  })() +
  (function() {
    const vt = DATA.indicators.vix_term;
    if (!vt.status) return `<div class="card"><h3>${vt.label}</h3><div class="no-data">No data available</div></div>`;
    return `<div class="card">
      <span class="info-hint">ⓘ</span>
      <h3>${vt.label}</h3>
      ${vt.subtitle ? `<div class="subtitle">${vt.subtitle}</div>` : ""}
      <div class="value">${vt.spread.toFixed(2)}</div>
      <div class="as-of">As of ${formatAsOfDate(vt.latest_date)}</div>
      <span class="pill status-${vt.status}">${vt.status}</span>
      <div class="thresholds">VIX9D ${vt.vix9d.toFixed(2)} · VIX ${vt.vix.toFixed(2)} · VIX3M ${vt.vix3m.toFixed(2)}<br>${vt.thresholds}</div>
    </div>`;
  })() +
  renderMomentumCard(DATA.indicators.dxy, v => v.toFixed(2)) +
  renderMomentumCard(DATA.indicators.gold, v => "$" + v.toFixed(2));

// Hover reveals details on desktop (CSS-only). This click handler adds
// tap-to-toggle support for touch devices, where :hover doesn't apply.
cardsEl.addEventListener("click", (e) => {
  const card = e.target.closest(".card");
  if (card) card.classList.toggle("expanded");
});

function renderMomentumCard(ind, formatValue) {
  if (ind.latest_value === null || ind.latest_value === undefined) {
    return `<div class="card"><h3>${ind.label}</h3><div class="no-data">No data available</div></div>`;
  }
  if (!ind.status) {
    return `<div class="card">
      <span class="info-hint">ⓘ</span>
      <h3>${ind.label}</h3>
      <div class="value">${formatValue(ind.latest_value)}</div>
      <div class="as-of">As of ${formatAsOfDate(ind.latest_date)}</div>
      <div class="thresholds">Status pending — needs 20 trading days of history to compute a 20-day move<br>${ind.thresholds}</div>
    </div>`;
  }
  const chg = ind.pct_change_20d !== null ? (ind.pct_change_20d >= 0 ? "+" : "") + ind.pct_change_20d.toFixed(1) + "% (20d)" : "";
  return `<div class="card">
    <span class="info-hint">ⓘ</span>
    <h3>${ind.label}</h3>
    <div class="value">${formatValue(ind.latest_value)}</div>
    <div class="as-of">As of ${formatAsOfDate(ind.latest_date)}</div>
    <span class="pill status-${ind.status}">${ind.status}</span>
    <div class="thresholds">${chg}<br>${ind.thresholds}</div>
  </div>`;
}

// Daily charts get "Jul 20" only on the first tick or when the month changes,
// just the day number ("21") otherwise. The intraday chart (full timestamps,
// all within one session) shows time-of-day instead, since date never
// changes within a single day's readings.
function formatChartAxisLabel(rawLabel, index, allLabels) {
  const isTimestamp = rawLabel.includes("T");
  const d = new Date(isTimestamp ? rawLabel : rawLabel + "T00:00:00");
  if (isTimestamp) {
    return d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  }
  if (index === 0) {
    return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  }
  const prev = new Date(allLabels[index - 1] + "T00:00:00");
  if (prev.getMonth() !== d.getMonth()) {
    return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  }
  return String(d.getDate());
}

function axisTickCallback(value) {
  const label = this.getLabelForValue(value);
  return formatChartAxisLabel(label, value, this.chart.data.labels);
}

// Axis titles: every chart says what its y-axis measures and what the x-axis is.
function axisTitle(text) {
  return { display: !!text, text: text || "", color: "#8b949e", font: { size: 11 } };
}
function chartScales(axes = {}, tickCallback = axisTickCallback) {
  return {
    x: { title: axisTitle(axes.x || "Date"), ticks: { color: "#8b949e", callback: tickCallback }, grid: { color: "#2a313c" } },
    y: { title: axisTitle(axes.y), beginAtZero: !!axes.zero, ticks: { color: "#8b949e", precision: axes.integer ? 0 : undefined }, grid: { color: "#2a313c" } },
  };
}

function renderLineChart(canvasId, history, labelKey, valueKey, color, axes) {
  const canvas = document.getElementById(canvasId);
  if (!history || history.length === 0) {
    canvas.parentElement.innerHTML += '<div class="no-data">No data available</div>';
    return;
  }
  new Chart(canvas, {
    type: "line",
    options: { responsive: true, plugins: { legend: { display: false } }, scales: chartScales(axes) },
    data: {
      labels: history.map(r => r[labelKey]),
      datasets: [{
        data: history.map(r => r[valueKey]),
        borderColor: color,
        backgroundColor: color,
        pointRadius: 0,
        borderWidth: 2,
        tension: 0.15,
      }],
    },
  });
}

function renderMultiLineChart(canvasId, history, labelKey, series, axes) {
  const canvas = document.getElementById(canvasId);
  if (!history || history.length === 0) {
    canvas.parentElement.innerHTML += '<div class="no-data">No data available</div>';
    return;
  }
  new Chart(canvas, {
    type: "line",
    data: {
      labels: history.map(r => r[labelKey]),
      datasets: series.map(s => ({
        label: s.name,
        data: history.map(r => r[s.key]),
        borderColor: s.color,
        backgroundColor: s.color,
        pointRadius: 0,
        borderWidth: 2,
        tension: 0.15,
      })),
    },
    options: {
      responsive: true,
      plugins: { legend: { display: true, labels: { color: "#e6edf3" } } },
      scales: chartScales(axes),
    },
  });
}

renderLineChart("chart-t10y2y", DATA.indicators.t10y2y.history, "date", "value", "#58a6ff", { y: "Spread (percentage points)" });
renderLineChart("chart-hy", DATA.indicators.hy.history, "date", "value", "#d2a8ff", { y: "Spread (%)" });
renderLineChart("chart-vix", DATA.indicators.vix.history, "date", "value", "#ffa657", { y: "VIX level" });
renderLineChart("chart-intraday", DATA.vix_intraday.series, "timestamp", "value", "#7ee787", { y: "VIX level", x: "Time" });
renderMultiLineChart("chart-vixterm", DATA.indicators.vix_term.history, "date", [
  { name: "VIX9D", key: "vix9d", color: "#f85149" },
  { name: "VIX", key: "vix", color: "#ffa657" },
  { name: "VIX3M", key: "vix3m", color: "#7ee787" },
], { y: "Index level" });
renderLineChart("chart-dxy", DATA.indicators.dxy.history, "date", "value", "#58a6ff", { y: "Index level" });
renderLineChart("chart-gold", DATA.indicators.gold.history, "date", "value", "#e3b341", { y: "US$ per ounce" });

// ---------------------------------------------------------------------------
// v2: trend of trends + themed signal groups
// ---------------------------------------------------------------------------
const PALETTE = ["#58a6ff", "#ffa657", "#7ee787", "#d2a8ff", "#e3b341", "#f85149"];
const STATE_LABEL = { deteriorating: "Deteriorating", steady: "Steady", improving: "Improving" };

let trendChart = null;
let trendSelected = null;

function trendSummary(t, keys) {
  // Recount deteriorating / improving for just the selected signals, from the
  // per-signal daily states the build step exported.
  const n = t.history.length;
  const counts = t.history.map((h, i) => {
    let det = 0, imp = 0, total = 0;
    for (const k of keys) {
      const v = (t.state_history[k] || [])[i];
      if (v === null || v === undefined) continue;
      total++;
      if (v === 1) det++;
      else if (v === -1) imp++;
    }
    return { date: h.date, deteriorating: det, improving: imp, total };
  });
  const now = counts[n - 1];
  const before = n > t.compare_days ? counts[n - 1 - t.compare_days] : null;
  return { counts, now, before };
}

function trendHeadline(now, before, scope) {
  // scope: { noun: "signals" | "selected signals", group: title-or-null }
  let text = scope.group
    ? `${now.deteriorating} of ${now.total} deteriorating in ${scope.group}`
    : `${now.deteriorating} of ${now.total} ${scope.noun} deteriorating`;
  if (before) {
    if (now.deteriorating > before.deteriorating) text += `, up from ${before.deteriorating} a month ago`;
    else if (now.deteriorating < before.deteriorating) text += `, down from ${before.deteriorating} a month ago`;
    else text += ", same as a month ago";
  }
  return text;
}

function trendStatus(t, now) {
  if (!now.total) return null;
  const share = now.deteriorating / now.total;
  if (share >= t.alert_share) return "Alert";
  if (share >= t.watch_share) return "Watch";
  return "Calm";
}

function renderTrend() {
  const t = DATA.v2 && DATA.v2.trend_of_trends;
  const el = document.getElementById("trend");
  if (!t || !t.available) {
    el.innerHTML = '<div class="no-data">Not enough history yet — needs about six months of readings per signal.</div>';
    return;
  }
  document.getElementById("trend-as-of").textContent = `As of ${formatAsOfDate(t.as_of)}`;
  if (!trendSelected) trendSelected = new Set(t.groups.map(g => g.key));

  const keysFor = groups => t.signals.filter(r => groups.has(r.group)).map(r => r.key);
  const toggles = t.groups.map(g => {
    const { now } = trendSummary(t, keysFor(new Set([g.key])));
    const on = trendSelected.has(g.key);
    return `<button class="trend-toggle${on ? " on" : ""}" data-group="${g.key}" aria-pressed="${on}">
      ${g.title} <span class="trend-toggle-count">${now.deteriorating}/${now.total}</span></button>`;
  }).join("");
  const allOn = trendSelected.size === t.groups.length;

  let body;
  if (trendSelected.size === 0) {
    body = '<div class="no-data">Pick at least one group above.</div>';
  } else {
    const { counts, now, before } = trendSummary(t, keysFor(trendSelected));
    const scope = allOn ? { noun: "signals" } : (trendSelected.size === 1
      ? { group: t.groups.find(g => trendSelected.has(g.key)).title } : { noun: "selected signals" });
    const status = trendStatus(t, now);
    const rows = t.signals.filter(r => trendSelected.has(r.group)).map(r => {
      if (!r.state) {
        return `<tr><td>${r.label}</td><td colspan="4" class="no-data">Not enough history yet</td></tr>`;
      }
      const pace = r.pace ? (r.pace === "same pace" ? "Same pace" : (r.pace === "faster" ? "Faster" : "Slower")) : "";
      return `<tr>
        <td>${r.label}</td>
        <td><span class="pill state-${r.state}">${STATE_LABEL[r.state]}</span></td>
        <td>${r.score > 0 ? "+" : ""}${r.score.toFixed(1)}</td>
        <td>${pace}</td>
        <td>${r.stress_percentile !== null ? r.stress_percentile.toFixed(0) : ""}</td>
      </tr>`;
    }).join("");
    body = `
      ${status ? `<span class="pill status-${status}">${status}</span>` : ""}
      <div class="trend-headline">${trendHeadline(now, before, scope)}</div>
      <div class="trend-layout">
        <div>
          <div class="trend-chart-title">How many signals are deteriorating vs improving, day by day</div>
          <canvas id="chart-breadth" height="200"></canvas>
        </div>
        <div style="overflow-x: auto;">
          <table class="trend-table">
            <thead><tr><th>Signal</th>
              <th title="Which way it moved over the past 20 trading days">Direction</th>
              <th title="Size of that move vs its typical monthly move; + is toward stress">Score</th>
              <th title="Is the move speeding up or slowing vs 2 weeks ago">Pace</th>
              <th title="Where today's level sits in its past-year range; 100 = most stressed">Stress pctl</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>`;
    body = { html: body, counts };
  }

  el.innerHTML = `
    <div class="trend-toggles">${toggles}
      <button class="trend-toggle trend-toggle-all" data-group="__all">${allOn ? "Clear all" : "Select all"}</button>
    </div>
    ${typeof body === "string" ? body : body.html}
    <div class="trend-key">
      <div class="trend-key-title">How to read this</div>
      <ul>
        <li><b>Chart:</b> each day over roughly the past six months (x-axis), the number of selected signals
          that were deteriorating (red) or improving (green) (y-axis). A rising red line means stress is
          spreading across more signals; the rest were steady or didn't have enough history yet.</li>
        <li><b>Direction:</b> compares each signal's move over the past 20 trading days (about a month) with its
          typical monthly move over the past year. Deteriorating means it moved toward stress by more than half a
          typical move; improving means the same toward calm; steady is anything smaller.</li>
        <li><b>Score:</b> the size of that move in "typical moves". +1.0 is a normal-sized month toward stress,
          +2.0 twice that; negative numbers are moves toward calm.</li>
        <li><b>Pace:</b> whether the move is getting bigger (faster) or smaller (slower) than two weeks ago.</li>
        <li><b>Stress pctl:</b> where today's level sits in its past-year range. 100 is the most stressed reading
          of the year, 0 the calmest. This is about level, while Direction is about the recent move.</li>
        <li><b>Group buttons:</b> deteriorating out of scored signals in that group. <b>Status:</b> Watch when 30%
          or more of the selected signals are deteriorating, Alert at 50%.</li>
      </ul>
    </div>`;

  if (trendChart) { trendChart.destroy(); trendChart = null; }
  if (typeof body !== "string") {
    const canvas = document.getElementById("chart-breadth");
    trendChart = new Chart(canvas, {
      type: "line",
      data: {
        labels: body.counts.map(r => r.date),
        datasets: [
          { label: "Deteriorating", data: body.counts.map(r => r.deteriorating), borderColor: "#f85149", backgroundColor: "#f85149", pointRadius: 0, borderWidth: 2, tension: 0.15 },
          { label: "Improving", data: body.counts.map(r => r.improving), borderColor: "#2ea043", backgroundColor: "#2ea043", pointRadius: 0, borderWidth: 2, tension: 0.15 },
        ],
      },
      options: {
        responsive: true,
        animation: false,
        plugins: { legend: { display: true, labels: { color: "#e6edf3" } } },
        scales: chartScales({ y: "Number of signals", x: "Trading day (past ~6 months)", zero: true, integer: true }),
      },
    });
  }
}

document.getElementById("trend").addEventListener("click", (e) => {
  const btn = e.target.closest(".trend-toggle");
  if (!btn) return;
  const t = DATA.v2 && DATA.v2.trend_of_trends;
  if (!t || !t.available) return;
  const g = btn.dataset.group;
  if (g === "__all") {
    trendSelected = trendSelected.size === t.groups.length ? new Set() : new Set(t.groups.map(x => x.key));
  } else if (trendSelected.has(g)) {
    trendSelected.delete(g);
  } else {
    trendSelected.add(g);
  }
  renderTrend();
});

function renderV2Card(c) {
  if (!c.status && !c.value_text) {
    return `<div class="card"><h3>${c.label}</h3><div class="no-data">No data available</div></div>`;
  }
  const asOf = c.latest_date || (c.latest && c.latest.date);
  const pill = c.status ? `<span class="pill status-${c.status}">${c.status}</span>` : "";
  const detail = c.detail ? `<div class="detail">${c.detail}</div>` : "";
  const nextTurn = c.next_turn
    ? `<div class="detail">Next ${c.next_is_quarter_end ? "quarter-end" : "month-end"}: ${formatAsOfDate(c.next_turn)}</div>` : "";
  return `<div class="card">
    <span class="info-hint">ⓘ</span>
    <h3>${c.label}</h3>
    ${c.subtitle ? `<div class="subtitle">${c.subtitle}</div>` : ""}
    <div class="value">${c.value_text}</div>
    <div class="as-of">As of ${formatAsOfDate(asOf)}</div>
    ${pill}${detail}${nextTurn}
    <div class="thresholds">${c.thresholds || ""}</div>
    <div class="about">${c.about || ""}</div>
  </div>`;
}

function renderBarChart(canvasId, rows, labelKey, valueKey, axes) {
  const canvas = document.getElementById(canvasId);
  if (!rows || rows.length === 0) {
    canvas.parentElement.innerHTML += '<div class="no-data">No data available</div>';
    return;
  }
  new Chart(canvas, {
    type: "bar",
    data: {
      labels: rows.map(r => new Date(r[labelKey] + "T00:00:00").toLocaleDateString(undefined, { month: "short", year: "2-digit" })),
      datasets: [{
        data: rows.map(r => r[valueKey]),
        backgroundColor: rows.map(r => r.quarter_end ? "#ffa657" : "#58a6ff"),
      }],
    },
    options: {
      responsive: true,
      plugins: { legend: { display: false } },
      scales: chartScales(axes, function (value) { return this.getLabelForValue(value); }),
    },
  });
}

// y-axis title for each new card's chart
const V2_Y_AXIS = {
  t10y3m: "Spread (percentage points)",
  ccc: "Spread (bps)",
  claims: "Claims (thousands)",
  spx_200d: "% above (+) / below (−) 200-day avg",
  breadth: "RSP ÷ SPY price ratio",
  sofr_effr: "Overnight rate (%)",
  sofr_tbill: "SOFR minus bill (bps)",
  sofr_turn: "SOFR jump vs prior 5 days (bps)",
  move: "MOVE level",
  rv_spx: "Annualized volatility (%)",
  rv_ust: "Annualized volatility (bps)",
  rv_dxy: "Annualized volatility (%)",
  spy_volume: "× normal volume (1.0 = normal)",
  zn_volume: "× normal volume (1.0 = normal)",
};

function renderGroups() {
  const container = document.getElementById("v2-groups");
  if (!DATA.v2) return;
  const pending = [];
  container.innerHTML = DATA.v2.groups.map(g => {
    if (!g.cards.length) return "";
    const cards = g.cards.map(renderV2Card).join("");
    const charts = g.cards.map(c => {
      const id = `chart-v2-${c.key}`;
      pending.push({ id, card: c });
      const title = c.key === "sofr_turn" ? `${c.label} (orange = quarter-end)`
        : (c.key === "claims" ? "Jobless Claims, past year (thousands)" : c.label);
      return `<div class="chart-card"><h3>${title}</h3><canvas id="${id}" height="180"></canvas></div>`;
    }).join("");
    return `<div class="group-title">${g.title}</div>
      <div class="grid v2-cards">${cards}</div>
      <div class="charts">${charts}</div>`;
  }).join("");

  pending.forEach(({ id, card }, i) => {
    const axes = { y: V2_Y_AXIS[card.key] };
    if (card.key === "claims") axes.x = "Week";
    if (card.key === "sofr_turn") {
      renderBarChart(id, card.turns, "date", "spike_bps", { y: axes.y, x: "Month-end" });
    } else if (card.chart && card.chart.type === "multi") {
      renderMultiLineChart(id, card.chart.history, "date",
        card.chart.series.map((s, j) => ({ ...s, color: PALETTE[j % PALETTE.length] })), axes);
    } else if (card.chart) {
      renderLineChart(id, card.chart.history, "date", "value", PALETTE[i % PALETTE.length], axes);
    }
  });

  container.addEventListener("click", (e) => {
    const c = e.target.closest(".card");
    if (c) c.classList.toggle("expanded");
  });
}

renderTrend();
renderGroups();

const headlinesEl = document.getElementById("headlines-list");
if (!DATA.headlines || DATA.headlines.length === 0) {
  headlinesEl.innerHTML = '<div class="no-data" style="padding: 12px 0;">No headlines yet</div>';
} else {
  headlinesEl.innerHTML = DATA.headlines.map(h => {
    const t = new Date(h.published_at).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
    return `<div class="headline-row">
      <a href="${h.link}" target="_blank" rel="noopener">${h.headline}</a>
      <div class="headline-meta">${h.source} · ${t}</div>
    </div>`;
  }).join("");
  document.getElementById("headlines-as-of").textContent = `As of ${formatAsOfDateTime(DATA.headlines[0].published_at)}`;
}

document.getElementById("calendar-title").innerHTML =
  `Economic Calendar (next ${DATA.econ_calendar.days_ahead} days, recent releases included)` +
  (DATA.econ_calendar.last_refreshed ? `<span class="section-as-of">Last refreshed ${formatAsOfDateTime(DATA.econ_calendar.last_refreshed)}</span>` : "");
const calendarEl = document.getElementById("calendar-list");
if (!DATA.econ_calendar.events || DATA.econ_calendar.events.length === 0) {
  calendarEl.innerHTML = '<div class="no-data" style="padding: 12px 0;">No releases scheduled in this window</div>';
} else {
  calendarEl.innerHTML = DATA.econ_calendar.events.map(ev => {
    const d = new Date(ev.date + "T00:00:00");
    const label = d.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
    let headlineHtml = "";
    if (ev.headline) {
      const sourceHtml = ev.headline.source ? ` <span class="source">(${ev.headline.source})</span>` : "";
      headlineHtml = `<div class="calendar-headline"><a href="${ev.headline.link}" target="_blank" rel="noopener">${ev.headline.text}</a>${sourceHtml}</div>`;
    }
    return `<div class="calendar-row">
      <div class="calendar-row-main"><span class="calendar-date">${label}</span><span class="calendar-name">${ev.name}</span></div>
      ${headlineHtml}
    </div>`;
  }).join("");
}
</script>
</body>
</html>
"""


def main():
    conn = sqlite3.connect(DB_PATH)
    data = build_data(conn)
    conn.close()

    os.makedirs(DOCS_DIR, exist_ok=True)

    data_json_path = os.path.join(DOCS_DIR, "data.json")
    with open(data_json_path, "w") as f:
        json.dump(data, f, indent=2)

    html = HTML_TEMPLATE.replace("__DATA_JSON__", json.dumps(data))
    index_path = os.path.join(DOCS_DIR, "index.html")
    with open(index_path, "w") as f:
        f.write(html)

    print(f"Wrote {data_json_path}")
    print(f"Wrote {index_path}")
    print(f"Composite status: {data['composite']['status']}")


if __name__ == "__main__":
    main()
