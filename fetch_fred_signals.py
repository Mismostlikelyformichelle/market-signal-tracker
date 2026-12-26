#!/usr/bin/env python3
"""Fetch the extra FRED series behind the v2 signals into the fred_series table.

Covers the recession/credit signals (10Y-3M curve, CCC spread, jobless
claims), funding and repo stress (SOFR, effective fed funds, 3-month T-bill),
plus a longer history of the original 10Y-2Y and high-yield spreads so the
trend-of-trends view has a full year of past readings to compare against.

The table is "long" (one row per series per date) rather than one column per
series, because these series publish on different calendars (claims are
weekly, the rest daily) and new series can be added without a schema change.

Reads FRED_API_KEY from the environment like fetch_spreads.py. If the key is
missing (e.g. a local run), it falls back to FRED's public fredgraph CSV
download, which serves the same observations without a key.
"""

import csv
import io
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone

import requests

FRED_API_URL = "https://api.stlouisfed.org/fred/series/observations"
FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"

SERIES = {
    "T10Y2Y": "10Y-2Y Treasury yield spread (pp)",
    "T10Y3M": "10Y-3M Treasury yield spread (pp)",
    "BAMLH0A0HYM2": "ICE BofA US High Yield OAS (%)",
    "BAMLH0A3HYC": "ICE BofA CCC & Lower US High Yield OAS (%)",
    "ICSA": "Initial jobless claims, weekly, seasonally adjusted",
    "SOFR": "Secured Overnight Financing Rate (%)",
    "EFFR": "Effective federal funds rate (%)",
    "DTB3": "3-month Treasury bill, secondary market (%)",
}

# Two years of history: the trend-of-trends view compares each signal's
# recent move against its own past year, so it needs a year of moves, which
# takes a year of readings on top of the year being judged.
LOOKBACK_DAYS = 800

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "spreads.db")


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fred_series (
            series_id TEXT NOT NULL,
            date TEXT NOT NULL,
            value REAL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (series_id, date)
        )
        """
    )
    conn.commit()


def fetch_via_api(series_id: str, api_key: str, start_date: str) -> list:
    params = {
        "series_id": series_id,
        "api_key": api_key,
        "file_type": "json",
        "observation_start": start_date,
        "observation_end": date.today().isoformat(),
    }
    response = requests.get(FRED_API_URL, params=params, timeout=20)
    response.raise_for_status()
    result = []
    for obs in response.json().get("observations", []):
        if obs["value"] in (".", ""):
            continue  # FRED uses "." for dates with no published reading
        result.append((obs["date"], float(obs["value"])))
    return result


def fetch_via_csv(series_id: str, start_date: str) -> list:
    params = {"id": series_id, "cosd": start_date}
    response = requests.get(FRED_CSV_URL, params=params, timeout=20)
    response.raise_for_status()
    reader = csv.reader(io.StringIO(response.text))
    next(reader, None)  # header: observation_date (or DATE), SERIES_ID
    result = []
    for row in reader:
        if len(row) < 2 or row[1] in (".", ""):
            continue
        result.append((row[0], float(row[1])))
    return result


def upsert(conn: sqlite3.Connection, series_id: str, observations: list) -> int:
    now = datetime.now(timezone.utc).isoformat()
    conn.executemany(
        """
        INSERT INTO fred_series (series_id, date, value, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(series_id, date) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        [(series_id, d, v, now) for d, v in observations],
    )
    conn.commit()
    return len(observations)


def main():
    api_key = os.environ.get("FRED_API_KEY")
    if not api_key:
        print("FRED_API_KEY not set — using FRED's public CSV download instead.", file=sys.stderr)

    start_date = (date.today() - timedelta(days=LOOKBACK_DAYS)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    failures = 0
    for series_id, label in SERIES.items():
        try:
            if api_key:
                observations = fetch_via_api(series_id, api_key, start_date)
            else:
                observations = fetch_via_csv(series_id, start_date)
        except (requests.RequestException, ValueError) as exc:
            print(f"Failed to fetch {series_id} ({label}): {exc}", file=sys.stderr)
            failures += 1
            continue
        n = upsert(conn, series_id, observations)
        latest = observations[-1] if observations else None
        print(f"{label} [{series_id}]: upserted {n} observation(s); latest {latest}")

    conn.close()
    if failures == len(SERIES):
        sys.exit("Every FRED series failed to fetch.")


if __name__ == "__main__":
    main()
