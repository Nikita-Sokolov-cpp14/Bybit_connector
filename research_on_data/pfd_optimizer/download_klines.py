#!/usr/bin/env python3
"""Download Binance USDT-M futures 1m klines for a few symbols -> CSV.

Proxy for the quick multi-symbol screen (pure pz uses price only, so the
exchange does not change the signal). Output:
  research_on_data/multisymbol/<SYMBOL>_1m.csv
  columns: ts,open,high,low,close,volume,turnover   (ts = bar start, ms UTC)
"""
from __future__ import annotations

import csv
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT"]
DAYS = 400
LIMIT = 1500
SLEEP = 0.1
OUT = Path(__file__).resolve().parent / ".." / "multisymbol"
URL = "https://fapi.binance.com/fapi/v1/klines"


def fetch(symbol: str, end_ms: int):
    params = {"symbol": symbol, "interval": "1m", "limit": LIMIT, "endTime": end_ms}
    for attempt in range(6):
        try:
            r = requests.get(URL, params=params, timeout=20)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (418, 429):
                time.sleep(2.0 * (attempt + 1))
                continue
        except Exception as e:  # noqa: BLE001
            print(f"  {symbol} error {e}", flush=True)
        time.sleep(1.0 + attempt)
    return []


def download(symbol: str, start_ms: int) -> int:
    out = OUT / f"{symbol}_1m.csv"
    OUT.mkdir(parents=True, exist_ok=True)
    end = int(datetime.now(timezone.utc).timestamp() * 1000)
    seen: dict[int, list] = {}
    pages = 0
    while end > start_ms:
        rows = fetch(symbol, end)
        if not rows:
            break
        pages += 1
        oldest = end
        for row in rows:
            ts = int(row[0])
            if ts < oldest:
                oldest = ts
            if ts >= start_ms:
                seen[ts] = [ts, row[1], row[2], row[3], row[4], row[5], row[7]]
        if pages % 50 == 0:
            print(f"  {symbol}: pages={pages} rows={len(seen)} oldest={oldest}", flush=True)
        if oldest <= start_ms:
            break
        end = oldest - 1
        time.sleep(SLEEP)
    ordered = [seen[k] for k in sorted(seen)]
    with out.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["ts", "open", "high", "low", "close", "volume", "turnover"])
        for row in ordered:
            w.writerow(row)
    print(f"{symbol}: {len(ordered)} bars, pages={pages} -> {out}", flush=True)
    return len(ordered)


def main() -> None:
    from concurrent.futures import ThreadPoolExecutor, as_completed

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=DAYS)
    start_ms = int(start.timestamp() * 1000)
    print(f"target {start.date()} .. {end.date()} ({DAYS}d), "
          f"{len(SYMBOLS)} symbols in parallel", flush=True)
    results = {}
    with ThreadPoolExecutor(max_workers=min(5, len(SYMBOLS))) as ex:
        futs = {ex.submit(download, sym, start_ms): sym for sym in SYMBOLS}
        for fut in as_completed(futs):
            sym = futs[fut]
            try:
                results[sym] = fut.result()
            except Exception as e:  # noqa: BLE001
                print(f"{sym}: FAILED {e}", flush=True)
                results[sym] = 0
    print(f"done, total bars={sum(results.values())}, per-symbol={results}", flush=True)


if __name__ == "__main__":
    main()
