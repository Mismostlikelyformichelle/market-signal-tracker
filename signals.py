#!/usr/bin/env python3
"""v2 signals and the "trend of trends" roll-up, computed from spreads.db.

Reads the fred_series and market_prices tables (filled by fetch_fred_signals.py
and fetch_market_prices.py) and returns plain dicts for build_dashboard.py to
drop into docs/data.json. Nothing here writes to the database.

Two layers:

1. Signals. Each one is a daily series with a level-based status
   (Calm / Watch / Alert), grouped as: recession & credit, equity internals,
   funding & repo, margin drivers, trading activity.

2. Trend of trends. For every signal, the 20-trading-day change is scored
   against that signal's own 20-day changes over the past year (a z-score,
   flipped so that positive always means "getting worse"). A score above
   +0.5 counts as deteriorating, below -0.5 as improving, in between as
   steady. Counting deteriorating signals each day gives a breadth reading:
   when stress spreads across many signals at once, the count climbs even if
   no single signal has reached an alarming level yet.

These signals do NOT feed the existing composite status; that formula was
backtested on its own three inputs and is left as it was. The breadth count is
the v2 summary.
"""

import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd

CHANGE_WINDOW = 20        # trading days: "how has this moved over the past month"
YEAR_WINDOW = 252         # trading days in a year
MIN_YEAR_OBS = 120        # need at least ~6 months of moves to score a signal
Z_THRESHOLD = 0.5         # |z| above this counts as a real move, not noise
ACCEL_LOOKBACK = 10       # compare today's score with two weeks ago
BREADTH_COMPARE_DAYS = 21 # "a month ago" for the breadth headline
CHART_DAYS = 90           # matches build_dashboard.HISTORY_DAYS
BREADTH_CHART_DAYS = 180
WATCH_SHARE = 0.3         # breadth panel: Watch when 30% of signals are deteriorating
ALERT_SHARE = 0.5         # ...and Alert at 50%


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def _table_exists(conn, name):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def load_fred(conn, series_id):
    if not _table_exists(conn, "fred_series"):
        return pd.Series(dtype=float)
    rows = conn.execute(
        "SELECT date, value FROM fred_series WHERE series_id = ? AND value IS NOT NULL ORDER BY date",
        (series_id,),
    ).fetchall()
    if not rows:
        return pd.Series(dtype=float)
    return pd.Series([r[1] for r in rows], index=pd.to_datetime([r[0] for r in rows]), dtype=float)


def load_price(conn, ticker, column="close"):
    if not _table_exists(conn, "market_prices"):
        return pd.Series(dtype=float)
    rows = conn.execute(
        f"SELECT date, {column} FROM market_prices WHERE ticker = ? AND {column} IS NOT NULL ORDER BY date",
        (ticker,),
    ).fetchall()
    if not rows:
        return pd.Series(dtype=float)
    return pd.Series([r[1] for r in rows], index=pd.to_datetime([r[0] for r in rows]), dtype=float)


def align(series, index, limit):
    """Put a series onto the shared trading-day index, carrying the last
    reading forward for at most `limit` rows (so weekly claims fill the week,
    and a FRED holiday doesn't leave a gap) but never inventing data beyond."""
    if series.empty:
        return pd.Series(np.nan, index=index)
    combined = series.reindex(series.index.union(index)).ffill(limit=limit)
    return combined.reindex(index)


# ---------------------------------------------------------------------------
# Derived series
# ---------------------------------------------------------------------------

def realized_vol(prices, window=CHANGE_WINDOW):
    """Annualized realized volatility of daily log returns, in percent."""
    returns = np.log(prices / prices.shift(1))
    return returns.rolling(window).std() * math.sqrt(YEAR_WINDOW) * 100


def realized_bp_vol(yields_pct, window=CHANGE_WINDOW):
    """Annualized realized volatility of daily yield changes, in basis points.
    Same units as the MOVE index, so the two can sit on one chart."""
    changes_bps = yields_pct.diff() * 100
    return changes_bps.rolling(window).std() * math.sqrt(YEAR_WINDOW)


def volume_ratio(volume, short=5):
    """Recent activity vs normal: 5-day average volume over its trailing
    one-year median. 1.0 = a normal week; 2.0 = twice the usual volume."""
    recent = volume.rolling(short, min_periods=3).mean()
    baseline = volume.rolling(YEAR_WINDOW, min_periods=60).median()
    return recent / baseline


def pct_change(series, periods):
    return (series / series.shift(periods) - 1) * 100


# ---------------------------------------------------------------------------
# Status rules
# ---------------------------------------------------------------------------

def band(value, calm_below, watch_below, higher_is_worse=True):
    """Three-band status. For higher-is-worse signals: below calm_below is
    Calm, below watch_below is Watch, else Alert. For lower-is-worse signals
    pass the bounds as "above calm_below is Calm, above watch_below is Watch"."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    if higher_is_worse:
        if value < calm_below:
            return "Calm"
        if value <= watch_below:
            return "Watch"
        return "Alert"
    if value > calm_below:
        return "Calm"
    if value >= watch_below:
        return "Watch"
    return "Alert"


def percentile_status(series, value):
    """For signals whose 'normal' level drifts with the rate regime: Calm
    below the 80th percentile of its past year, Watch up to the 95th, Alert
    above. Returns (status, percentile)."""
    window = series.dropna().iloc[-YEAR_WINDOW:]
    if value is None or len(window) < MIN_YEAR_OBS:
        return None, None
    pct = float((window <= value).mean() * 100)
    if pct < 80:
        return "Calm", pct
    if pct <= 95:
        return "Watch", pct
    return "Alert", pct


# ---------------------------------------------------------------------------
# Helpers for output
# ---------------------------------------------------------------------------

def _num(x, digits=4):
    if x is None:
        return None
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    if math.isnan(x) or math.isinf(x):
        return None
    return round(x, digits)


def _latest(series):
    s = series.dropna()
    if s.empty:
        return None, None
    return s.index[-1].strftime("%Y-%m-%d"), float(s.iloc[-1])


def _history(series, days=CHART_DAYS):
    s = series.dropna().iloc[-days:]
    return [{"date": d.strftime("%Y-%m-%d"), "value": _num(v)} for d, v in s.items()]


def _history_multi(frame, days=CHART_DAYS):
    f = frame.dropna(how="all").iloc[-days:]
    out = []
    for d, row in f.iterrows():
        entry = {"date": d.strftime("%Y-%m-%d")}
        for col in f.columns:
            entry[col] = _num(row[col])
        out.append(entry)
    return out


# ---------------------------------------------------------------------------
# Signal definitions
# ---------------------------------------------------------------------------

def build_signal_series(conn):
    """Returns (trading-day index, dict of raw series used by the signals)."""
    spx = load_price(conn, "^GSPC")
    index = spx.index
    if index.empty:
        # Fall back to whatever daily FRED data exists so the page still builds.
        index = load_fred(conn, "T10Y2Y").index
    raw = {
        "t10y2y": load_fred(conn, "T10Y2Y"),
        "t10y3m": load_fred(conn, "T10Y3M"),
        "hy_bps": load_fred(conn, "BAMLH0A0HYM2") * 100,
        "ccc_bps": load_fred(conn, "BAMLH0A3HYC") * 100,
        "claims_weekly_k": load_fred(conn, "ICSA") / 1000,
        "claims_4wk_k": load_fred(conn, "ICSA").rolling(4).mean() / 1000,
        "sofr": load_fred(conn, "SOFR"),
        "effr": load_fred(conn, "EFFR"),
        "tbill3m": load_fred(conn, "DTB3"),
        "spx": spx,
        "spy": load_price(conn, "SPY"),
        "rsp": load_price(conn, "RSP"),
        "vix": load_price(conn, "^VIX"),
        "move": load_price(conn, "^MOVE"),
        "tnx": load_price(conn, "^TNX"),
        "dxy": load_price(conn, "DX-Y.NYB"),
        "spy_volume": load_price(conn, "SPY", "volume"),
        "zn_volume": load_price(conn, "ZN=F", "volume"),
    }
    return index, raw


def define_signals(index, raw):
    """Each signal: key, group, label, polarity (+1 = higher is worse),
    the aligned daily series used for trend scoring, and a function that
    produces its card (status, display text, chart)."""
    a = lambda s, limit=5: align(s, index, limit)

    sofr_effr = (raw["sofr"] - raw["effr"]).dropna() * 100
    sofr_tbill = (raw["sofr"] - raw["tbill3m"]).dropna() * 100
    spx_200d = (raw["spx"] / raw["spx"].rolling(200).mean() - 1) * 100
    ew_ratio = (raw["rsp"] / raw["spy"]).dropna()
    rv_spx = realized_vol(raw["spx"])
    rv_ust = realized_bp_vol(raw["tnx"])
    rv_dxy = realized_vol(raw["dxy"])
    spy_vr = volume_ratio(raw["spy_volume"])
    zn_vr = volume_ratio(raw["zn_volume"])

    return [
        # --- Recession & credit -------------------------------------------
        dict(key="t10y2y", group="existing", label="10Y-2Y Treasury Spread", polarity=-1,
             series=a(raw["t10y2y"])),
        dict(key="t10y3m", group="recession", label="10Y-3M Treasury Spread", polarity=-1,
             series=a(raw["t10y3m"]), raw=raw["t10y3m"], unit="pp",
             status=lambda v: band(v, 0.25, 0, higher_is_worse=False),
             fmt=lambda v: f"{v:.2f}",
             thresholds="Calm >0.25 · Watch 0–0.25 · Alert <0 (inverted)",
             about="The Fed's preferred recession gauge. When 3-month bills pay more than "
                   "10-year notes, markets expect rate cuts ahead because growth is slowing."),
        dict(key="hy", group="existing", label="High Yield Spread", polarity=1,
             series=a(raw["hy_bps"])),
        dict(key="ccc", group="recession", label="CCC Credit Spread", polarity=1,
             series=a(raw["ccc_bps"]), raw=raw["ccc_bps"], unit="bps",
             status=lambda v: band(v, 1000, 1300),
             fmt=lambda v: f"{v:.0f} bps",
             thresholds="Calm <1000bps · Watch 1000–1300bps · Alert >1300bps",
             subtitle="Extra yield investors demand to hold the riskiest junk bonds.",
             about="Extra yield on the weakest junk bonds. These borrowers feel tighter money "
                   "first, so this spread usually widens before the broad high-yield one."),
        dict(key="claims", group="recession", label="Jobless Claims (4-week avg)", polarity=1,
             series=a(raw["claims_4wk_k"], limit=8), raw=raw["claims_4wk_k"], unit="k",
             card="claims", weekly=raw["claims_weekly_k"],
             subtitle="New unemployment filings each week, a fast read on layoffs.",
             status=lambda v: band(v, 250, 300),
             fmt=lambda v: f"{v:.0f}k",
             thresholds="Calm <250k · Watch 250–300k · Alert >300k",
             about="New unemployment filings each week. The fastest read on layoffs; a steady "
                   "climb off the lows has preceded every recent recession."),
        # --- Equity internals ---------------------------------------------
        dict(key="spx_200d", group="equity", label="S&P 500 vs 200-day Average", polarity=-1,
             series=a(spx_200d), raw=spx_200d, unit="%",
             status=lambda v: band(v, 3, 0, higher_is_worse=False),
             fmt=lambda v: f"{v:+.1f}%",
             thresholds="Calm >3% above · Watch 0–3% above · Alert below the 200-day",
             about="Where the index sits against its long-run trend line. Trading below it "
                   "has marked most drawn-out sell-offs."),
        dict(key="breadth", group="equity", label="Equal-weight vs S&P 500 (RSP/SPY)", polarity=-1,
             subtitle="Equal-weight vs regular S&P; falling means a few giant stocks are carrying the market.",
             series=a(ew_ratio), raw=ew_ratio, unit="ratio",
             card="breadth"),
        dict(key="vix", group="existing", label="VIX", polarity=1, series=a(raw["vix"])),
        dict(key="dxy", group="existing", label="US Dollar Index", polarity=1, series=a(raw["dxy"])),
        # --- Funding & repo -----------------------------------------------
        dict(key="sofr_effr", group="funding", label="SOFR minus Fed Funds", polarity=1,
             subtitle="Secured vs unsecured overnight cash; above zero means cash is tight relative to collateral.",
             series=a(sofr_effr), raw=sofr_effr, unit="bps",
             card="sofr_effr",
             status=lambda v: band(v, 5, 15),
             thresholds="Calm <5bps · Watch 5–15bps · Alert >15bps",
             about="SOFR is what it costs to borrow cash against Treasuries overnight; fed funds is "
                   "unsecured bank lending. When secured cash costs more than unsecured, collateral is "
                   "plentiful and cash is scarce, which pushes up repo and margin funding costs."),
        dict(key="sofr_tbill", group="funding", label="SOFR minus 3-month T-bill", polarity=1,
             subtitle="Overnight repo vs the 3-month bill; a wider gap points to funding strain.",
             series=a(sofr_tbill), raw=sofr_tbill, unit="bps",
             card="sofr_tbill",
             about="Overnight repo vs. the 3-month bill. A widening gap means overnight cash is "
                   "getting pricier than term money, a sign of balance-sheet or reserve strain."),
        # --- Margin drivers -----------------------------------------------
        dict(key="move", group="margin", label="MOVE Index", polarity=1,
             subtitle="Options-implied Treasury volatility, the bond market's VIX.",
             series=a(raw["move"]), raw=raw["move"], unit="",
             status=lambda v: band(v, 100, 130),
             fmt=lambda v: f"{v:.1f}",
             thresholds="Calm <100 · Watch 100–130 · Alert >130",
             about="Options-implied Treasury volatility, the bond market's VIX."),
        dict(key="rv_spx", group="margin", label="S&P 500 Realized Vol (20d)", polarity=1,
             subtitle="How much the S&P actually moved over 20 days, annualized, vs what VIX priced in.",
             series=a(rv_spx), raw=rv_spx, unit="%", card="rv_vs_implied",
             implied=raw["vix"], implied_label="VIX",
             status=lambda v: band(v, 15, 25),
             fmt=lambda v: f"{v:.1f}%",
             thresholds="Calm <15% · Watch 15–25% · Alert >25%",
             about="How much the S&P has actually moved over the past month, annualized. "
                   "Clearinghouse margin models key off realized moves, so a rise here tends to come "
                   "before higher initial margin. Realized above VIX means the market is moving more "
                   "than options priced in."),
        dict(key="rv_ust", group="margin", label="Treasury Realized Vol (10Y, 20d)", polarity=1,
             subtitle="Actual swings in the 10-year yield, in bps a year, the same units as MOVE.",
             series=a(rv_ust), raw=rv_ust, unit="bps", card="rv_vs_implied",
             implied=raw["move"], implied_label="MOVE",
             status=lambda v: band(v, 90, 120),
             fmt=lambda v: f"{v:.0f} bps",
             thresholds="Calm <90bps · Watch 90–120bps · Alert >120bps (annualized)",
             about="Realized volatility of the 10-year yield in basis points a year, the same units "
                   "as MOVE. Drives margin on Treasury futures and rates swaps."),
        dict(key="rv_dxy", group="margin", label="Dollar Realized Vol (20d)", polarity=1,
             subtitle="How much the dollar index actually moved over 20 days, annualized.",
             series=a(rv_dxy), raw=rv_dxy, unit="%",
             status=lambda v: band(v, 8, 11),
             fmt=lambda v: f"{v:.1f}%",
             thresholds="Calm <8% · Watch 8–11% · Alert >11%",
             about="How much the dollar index has moved over the past month, annualized. Matters for "
                   "FX margin and for the value of non-dollar collateral."),
        # --- Trading activity ---------------------------------------------
        dict(key="spy_volume", group="activity", label="SPY Volume vs Normal", polarity=1,
             subtitle="This week's average daily volume vs a normal week over the past year.",
             series=a(spy_vr), raw=spy_vr, unit="x", volume=raw["spy_volume"],
             status=lambda v: band(v, 1.25, 1.75),
             fmt=lambda v: f"{v:.2f}x",
             thresholds="5-day avg vs 1-year median · Calm <1.25x · Watch 1.25–1.75x · Alert >1.75x",
             about="Heavy equity trading means more trades to clear and settle, and more margin moving."),
        dict(key="zn_volume", group="activity", label="10Y Treasury Futures Volume vs Normal", polarity=1,
             subtitle="This week's average daily volume vs a normal week over the past year.",
             series=a(zn_vr), raw=zn_vr, unit="x", volume=raw["zn_volume"],
             status=lambda v: band(v, 1.25, 1.75),
             fmt=lambda v: f"{v:.2f}x",
             thresholds="5-day avg vs 1-year median · Calm <1.25x · Watch 1.25–1.75x · Alert >1.75x",
             about="Volume in the front 10-year note future (ZN). Dips briefly around the quarterly "
                   "contract roll, when trading moves to the next contract."),
    ]


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------

def build_card(sig, raw):
    """Turn a signal definition into the dict the dashboard renders."""
    kind = sig.get("card")
    series = sig["raw"]
    latest_date, latest_value = _latest(series)
    card = {
        "key": sig["key"],
        "group": sig["group"],
        "label": sig["label"],
        "latest_date": latest_date,
        "latest_value": _num(latest_value),
        "unit": sig.get("unit", ""),
        "about": sig.get("about"),
        "subtitle": sig.get("subtitle"),
        "status": None,
        "value_text": None,
        "detail": None,
        "thresholds": sig.get("thresholds"),
        "chart": {"type": "line", "history": _history(series)},
    }
    if latest_value is None:
        return card

    if kind == "breadth":
        chg_3m = pct_change(series, 63).dropna()
        chg = float(chg_3m.iloc[-1]) if not chg_3m.empty else None
        card["status"] = band(chg, -2, -5, higher_is_worse=False)
        card["value_text"] = f"{chg:+.1f}% (3m)" if chg is not None else f"{latest_value:.3f}"
        card["detail"] = f"RSP/SPY ratio {latest_value:.3f}"
        card["thresholds"] = ("3-month change in the ratio · Calm better than −2% · "
                              "Watch −2% to −5% · Alert worse than −5%")
        card["about"] = ("Equal-weight S&P against the regular, cap-weighted one. When the equal-weight "
                         "version lags, gains are coming from a handful of giant stocks, so the rally "
                         "is narrow and more fragile.")
        return card

    if kind == "sofr_effr":
        card["status"] = sig["status"](latest_value)
        card["value_text"] = f"{latest_value:+.0f} bps"
        _, sofr = _latest(raw["sofr"])
        _, effr = _latest(raw["effr"])
        if sofr is not None and effr is not None:
            card["detail"] = f"SOFR {sofr:.2f}% · Fed funds {effr:.2f}%"
        card["chart"] = {
            "type": "multi",
            "series": [{"name": "SOFR", "key": "sofr"}, {"name": "Fed funds", "key": "effr"}],
            "history": _history_multi(pd.DataFrame({"sofr": raw["sofr"], "effr": raw["effr"]})),
        }
        return card

    if kind == "sofr_tbill":
        status, pct = percentile_status(series, latest_value)
        card["status"] = status
        card["value_text"] = f"{latest_value:+.0f} bps"
        _, bill = _latest(raw["tbill3m"])
        card["detail"] = (f"3M bill {bill:.2f}% · " if bill is not None else "") + (
            f"{pct:.0f}th percentile of past year" if pct is not None else "needs ~6 months of history")
        card["thresholds"] = ("Judged against its own past year, since the normal gap moves with "
                              "Fed policy · Calm below 80th percentile · Watch 80–95th · Alert above 95th")
        return card

    card["status"] = sig["status"](latest_value)
    card["value_text"] = sig["fmt"](latest_value)

    if kind == "claims":
        # Trend, not just the latest print: the 4-week average now vs 3 months
        # (13 weeks) ago, plus a year of weekly prints with the average on top.
        weekly = sig["weekly"].dropna()
        avg = series.dropna()
        trend = ""
        if len(avg) > 13:
            change = latest_value - float(avg.iloc[-14])
            pct = change / float(avg.iloc[-14]) * 100
            if abs(pct) < 3:
                word, arrow = "Flat", "→"
            elif change > 0:
                word, arrow = "Up", "↑"
            else:
                word, arrow = "Down", "↓"
            card["value_text"] = f"{latest_value:.0f}k {arrow}"
            card["trend_3m"] = {"change_k": _num(change, 1), "pct": _num(pct, 1)}
            trend = f"{word} {abs(change):.0f}k ({pct:+.0f}%) over 3 months"
        latest_week = f"latest week {float(weekly.iloc[-1]):.0f}k" if not weekly.empty else ""
        card["detail"] = " · ".join(x for x in (trend, latest_week) if x)
        card["chart"] = {
            "type": "multi",
            "series": [{"name": "Weekly", "key": "weekly"}, {"name": "4-week avg", "key": "avg"}],
            "history": _history_multi(pd.DataFrame({"weekly": weekly, "avg": avg}), days=52),
        }
    elif kind == "rv_vs_implied":
        _, implied = _latest(sig["implied"])
        if implied is not None:
            gap = latest_value - implied
            card["detail"] = (f"{sig['implied_label']} {implied:.1f} · realized is "
                              f"{abs(gap):.1f} {'above' if gap > 0 else 'below'} implied")
        card["chart"] = {
            "type": "multi",
            "series": [{"name": "Realized", "key": "realized"},
                       {"name": sig["implied_label"], "key": "implied"}],
            "history": _history_multi(pd.DataFrame({"realized": series, "implied": sig["implied"]})),
        }
    elif "volume" in sig:
        _, vol = _latest(sig["volume"])
        if vol is not None:
            card["detail"] = f"Latest day {vol / 1e6:.1f}M contracts" if sig["key"] == "zn_volume" \
                else f"Latest day {vol / 1e6:.1f}M shares"
    return card


def month_end_turns(sofr, count=12):
    """Repo pressure around month-ends: SOFR on the last published day of each
    month minus its average over the five readings before it. Quarter- and
    year-ends are when dealers shrink balance sheets for reporting, so spikes
    cluster there."""
    s = sofr.dropna()
    if len(s) < 10:
        return None
    turns = []
    by_month = s.groupby([s.index.year, s.index.month])
    for _, group in by_month:
        last_date = group.index[-1]
        pos = s.index.get_loc(last_date)
        if pos < 5:
            continue
        # Skip the current month if its last business day hasn't happened yet.
        bm_end = (last_date + pd.offsets.BMonthEnd(0)).normalize()
        if last_date.normalize() < bm_end:
            continue
        prior = s.iloc[pos - 5:pos].mean()
        spike = (s.iloc[pos] - prior) * 100
        turns.append({
            "date": last_date.strftime("%Y-%m-%d"),
            "spike_bps": _num(spike, 1),
            "quarter_end": last_date.month in (3, 6, 9, 12),
        })
    turns = turns[-count:]
    if not turns:
        return None

    today = pd.Timestamp(datetime.now(timezone.utc).date())
    next_end = (today + pd.offsets.BMonthEnd(0)).normalize()
    latest = turns[-1]
    q_spikes = [t["spike_bps"] for t in turns if t["quarter_end"] and t["spike_bps"] is not None]
    return {
        "label": "Month-end Repo Spike (SOFR)",
        "subtitle": "How much SOFR jumps on the last day of the month, when dealers trim balance sheets.",
        "group": "funding",
        "key": "sofr_turn",
        "latest": latest,
        "status": band(latest["spike_bps"], 5, 15),
        "value_text": f"{latest['spike_bps']:+.0f} bps",
        "detail": (f"{'Quarter-end' if latest['quarter_end'] else 'Month-end'} "
                   f"{pd.Timestamp(latest['date']).strftime('%b %d')} vs prior 5 days"
                   + (f" · avg quarter-end {np.mean(q_spikes):+.0f} bps" if q_spikes else "")),
        "next_turn": next_end.strftime("%Y-%m-%d"),
        "next_is_quarter_end": next_end.month in (3, 6, 9, 12),
        "thresholds": "SOFR jump on the last day of the month · Calm <5bps · Watch 5–15bps · Alert >15bps",
        "about": "Banks and dealers trim their balance sheets at month- and especially quarter-end for "
                 "reporting, so less cash is lent in repo and SOFR jumps. Big turns mean costlier funding "
                 "for margin and collateral on those days.",
        "turns": turns,
    }


# ---------------------------------------------------------------------------
# Trend of trends
# ---------------------------------------------------------------------------

def trend_scores(series, polarity):
    """Per-day z-score of the 20-day change against the past year of 20-day
    changes, signed so positive = worsening."""
    change = series - series.shift(CHANGE_WINDOW)
    sd = change.rolling(YEAR_WINDOW, min_periods=MIN_YEAR_OBS).std()
    z = polarity * change / sd
    return z.replace([np.inf, -np.inf], np.nan)


def classify(z):
    if z is None or (isinstance(z, float) and math.isnan(z)):
        return None
    if z > Z_THRESHOLD:
        return "deteriorating"
    if z < -Z_THRESHOLD:
        return "improving"
    return "steady"


# The original dashboard signals sit in the trend-of-trends groups like this,
# so the group toggles cover all 17 signals.
EXISTING_TREND_GROUP = {"t10y2y": "recession", "hy": "recession", "vix": "margin", "dxy": "funding"}


def trend_group(sig):
    return EXISTING_TREND_GROUP.get(sig["key"], sig["group"])


def build_trend_of_trends(index, signals):
    scores = {}
    rows = []
    for sig in signals:
        z = trend_scores(sig["series"], sig["polarity"])
        scores[sig["key"]] = z
        valid = z.dropna()
        if valid.empty:
            rows.append({"key": sig["key"], "label": sig["label"], "group": trend_group(sig), "state": None})
            continue
        z_now = float(valid.iloc[-1])
        z_before = float(valid.iloc[-1 - ACCEL_LOOKBACK]) if len(valid) > ACCEL_LOOKBACK else None
        # Where today's level sits in its past year, flipped so 100 = most stressed.
        window = sig["series"].dropna().iloc[-YEAR_WINDOW:]
        last = window.iloc[-1]
        stress_pct = float(((window <= last) if sig["polarity"] > 0 else (window >= last)).mean() * 100)
        if z_before is None:
            pace = None
        elif abs(z_now) - abs(z_before) > 0.25:
            pace = "faster"
        elif abs(z_before) - abs(z_now) > 0.25:
            pace = "slower"
        else:
            pace = "same pace"
        rows.append({
            "key": sig["key"],
            "label": sig["label"],
            "group": trend_group(sig),
            "state": classify(z_now),
            "score": _num(z_now, 2),
            "score_2w_ago": _num(z_before, 2),
            "pace": pace,
            "stress_percentile": _num(stress_pct, 0),
            "as_of": valid.index[-1].strftime("%Y-%m-%d"),
        })

    frame = pd.DataFrame(scores, index=index)
    det = (frame > Z_THRESHOLD).sum(axis=1)
    imp = (frame < -Z_THRESHOLD).sum(axis=1)
    total = frame.notna().sum(axis=1)
    breadth = pd.DataFrame({"deteriorating": det, "improving": imp, "total": total})
    breadth = breadth[breadth["total"] > 0]

    if breadth.empty:
        return {"available": False, "signals": rows}

    now = breadth.iloc[-1]
    before = breadth.iloc[-1 - BREADTH_COMPARE_DAYS] if len(breadth) > BREADTH_COMPARE_DAYS else None
    n_now, total_now = int(now["deteriorating"]), int(now["total"])
    headline = f"{n_now} of {total_now} signals deteriorating"
    if before is not None:
        n_before = int(before["deteriorating"])
        if n_now > n_before:
            headline += f", up from {n_before} a month ago"
        elif n_now < n_before:
            headline += f", down from {n_before} a month ago"
        else:
            headline += ", same as a month ago"

    share = n_now / total_now if total_now else 0
    if share >= ALERT_SHARE:
        status = "Alert"
    elif share >= WATCH_SHARE:
        status = "Watch"
    else:
        status = "Calm"

    order = {"deteriorating": 0, "steady": 1, "improving": 2, None: 3}
    rows.sort(key=lambda r: (order[r["state"]], -(r.get("score") or 0)))

    hist = breadth.iloc[-BREADTH_CHART_DAYS:]
    # 1 = deteriorating, -1 = improving, 0 = steady, null = not enough history.
    hist_frame = frame.reindex(hist.index)
    state_history = {}
    for key in frame.columns:
        col = hist_frame[key]
        state_history[key] = [
            None if pd.isna(v) else (1 if v > Z_THRESHOLD else (-1 if v < -Z_THRESHOLD else 0))
            for v in col
        ]
    return {
        "available": True,
        "headline": headline,
        "status": status,
        "as_of": breadth.index[-1].strftime("%Y-%m-%d"),
        "deteriorating": n_now,
        "improving": int(now["improving"]),
        "total": total_now,
        "deteriorating_month_ago": int(before["deteriorating"]) if before is not None else None,
        "method": (f"Each signal's {CHANGE_WINDOW}-trading-day change is compared with its own "
                   f"{CHANGE_WINDOW}-day changes over the past year. More than {Z_THRESHOLD} standard "
                   f"deviations toward stress counts as deteriorating; the same toward calm counts as "
                   f"improving. Pace compares today's score with {ACCEL_LOOKBACK} trading days ago. "
                   f"Watch when 30% of signals are deteriorating, Alert at 50%."),
        "signals": rows,
        "groups": [{"key": k, "title": t} for k, t in GROUPS],
        "compare_days": BREADTH_COMPARE_DAYS,
        "watch_share": WATCH_SHARE,
        "alert_share": ALERT_SHARE,
        "state_history": state_history,
        "history": [
            {"date": d.strftime("%Y-%m-%d"), "deteriorating": int(r["deteriorating"]),
             "improving": int(r["improving"]), "total": int(r["total"])}
            for d, r in hist.iterrows()
        ],
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

GROUPS = [
    ("recession", "Recession & Credit"),
    ("equity", "Equity Internals"),
    ("funding", "Funding & Repo Stress"),
    ("margin", "Margin Drivers"),
    ("activity", "Trading Activity"),
]


def build_v2(conn):
    index, raw = build_signal_series(conn)
    signals = define_signals(index, raw)

    cards = [build_card(sig, raw) for sig in signals if sig["group"] != "existing"]
    turn = month_end_turns(raw["sofr"])
    if turn:
        cards.append(turn)

    groups = []
    for key, title in GROUPS:
        groups.append({"key": key, "title": title, "cards": [c for c in cards if c["group"] == key]})

    return {
        "groups": groups,
        "trend_of_trends": build_trend_of_trends(index, signals),
    }
