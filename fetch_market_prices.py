#!/usr/bin/env python3
"""Fetch daily closes and volume from Yahoo Finance (via yfinance) into the
market_prices table, for the v2 signals:

  ^GSPC     S&P 500: 200-day average and realized volatility
  SPY, RSP  cap-weight vs equal-weight S&P 500 (market breadth); SPY volume
  ^VIX      implied S&P volatility, set next to realized volatility
  ^MOVE     implied Treasury volatility (ICE BofA MOVE index)
  ^TNX      10-year Treasury yield, for realized Treasury volatility in bps
  ZN=F      10-year Treasury note futures: trading volume
  DX-Y.NYB  US Dollar Index: realized volatility

Re-fetches two years every run (cheap, and picks up any late corrections);
the upsert makes repeats harmless. Indices report no volume, so volume is
stored as NULL for them.
"""

import math
import os
import sqlite3
import sys
from datetime import datetime, timezone

import yfinance as yf

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "spreads.db")

TICKERS = ["^GSPC", "SPY", "RSP", "^VIX", "^MOVE", "^TNX", "ZN=F", "DX-Y.NYB"]
PERIOD = "2y"


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS market_prices (
            ticker TEXT NOT NULL,
            date TEXT NOT NULL,
            close REAL,
            volume REAL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (ticker, date)
        )
        """
    )
    conn.commit()


def clean(value):
    if value is None:
        return None
    value = float(value)
    if math.isnan(value):
        return None
    return value


def main():
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)
    now = datetime.now(timezone.utc).isoformat()

    failures = 0
    for ticker in TICKERS:
        try:
            history = yf.Ticker(ticker).history(period=PERIOD, interval="1d")
        except Exception as exc:  # yfinance raises a variety of error types
            print(f"Failed to fetch {ticker}: {exc}", file=sys.stderr)
            failures += 1
            continue
        if history.empty:
            print(f"yfinance returned no data for {ticker}", file=sys.stderr)
            failures += 1
            continue

        rows = []
        for ts, row in history.iterrows():
            close = clean(row.get("Close"))
            if close is None:
                continue
            volume = clean(row.get("Volume"))
            if volume == 0:
                volume = None  # indices report 0 rather than no volume
            rows.append((ticker, ts.strftime("%Y-%m-%d"), close, volume, now))

        conn.executemany(
            """
            INSERT INTO market_prices (ticker, date, close, volume, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(ticker, date) DO UPDATE SET
                close = excluded.close, volume = excluded.volume, updated_at = excluded.updated_at
            """,
            rows,
        )
        conn.commit()
        print(f"{ticker}: upserted {len(rows)} row(s); latest {rows[-1][1]} close={rows[-1][2]}")

    conn.close()
    if failures == len(TICKERS):
        sys.exit("Every ticker failed to fetch.")


if __name__ == "__main__":
    main()
