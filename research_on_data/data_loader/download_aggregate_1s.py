#!/usr/bin/env python3
"""
Загрузка исторических фьючерсных сделок Bybit и агрегация в 1-секундные бары.

Пример:
    python3 download_aggregate_1s.py BTCUSDT 01.11.2024 15.11.2026
    python3 download_aggregate_1s.py ETHUSDT 01.11.2024 15.11.2026
    python3 download_aggregate_1s.py SOLUSDT 01.11.2024 15.11.2026

Результат:
    research_on_data/data_loader/<SYMBOL>/aggregate_1s.csv

По умолчанию файл создаётся заново (с заголовком). Для дозаписи в уже
существующий файл используйте --append.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib import error, request

import numpy as np
import pandas as pd

SCRIPT_DIR = Path(__file__).resolve().parent
PUBLIC_DATA_BASE = "https://public.bybit.com/trading"
INSTRUMENTS_API = "https://api.bybit.com/v5/market/instruments-info?category=linear&symbol={symbol}"
OUTPUT_FILE_NAME = "aggregate_1s.csv"
HEADER = "ts\topen\thigh\tlow\tclose\tbuy_vol\tsell_vol\ttrade_count\tvwap"
REQUIRED_COLUMNS = ("timestamp", "side", "size", "price", "tickDirection")
CHUNK_SIZE = 2_000_000
USER_AGENT = "HFT-bybit-historical-loader/1.0"
REQUEST_TIMEOUT = 120
DOWNLOAD_RETRIES = 4

DATE_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")
SYMBOL_RE = re.compile(r"^[A-Z0-9]+$")


@dataclass
class SecondBar:
    open_ts: float
    open: float
    high: float
    low: float
    close_ts: float
    close: float
    buy_volume: float
    sell_volume: float
    volume: float
    price_volume: float
    trade_count: int


def parse_date(value: str) -> date:
    if not DATE_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(
            f"неверный формат даты '{value}', ожидается DD.MM.YYYY, например 01.11.2024"
        )
    try:
        parsed = datetime.strptime(value, "%d.%m.%Y").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"неверная дата '{value}': {exc}") from exc
    if parsed.strftime("%d.%m.%Y") != value:
        raise argparse.ArgumentTypeError(
            f"неверная дата '{value}', ожидается реальная дата в формате DD.MM.YYYY"
        )
    return parsed


def parse_symbol(value: str) -> str:
    symbol = value.strip().upper()
    if not SYMBOL_RE.fullmatch(symbol):
        raise argparse.ArgumentTypeError(
            f"неверный формат торговой пары '{value}', ожидается например BTCUSDT"
        )
    return symbol


def http_json(url: str) -> dict:
    req = request.Request(url, headers={"User-Agent": USER_AGENT})
    with request.urlopen(req, timeout=30) as response:
        return json.load(response)


def validate_futures_symbol(symbol: str) -> None:
    """Проверяет, что символ существует в linear futures/perp Bybit."""
    try:
        payload = http_json(INSTRUMENTS_API.format(symbol=symbol))
    except (error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"не удалось проверить торговую пару {symbol}: {exc}") from exc

    if payload.get("retCode") != 0:
        raise RuntimeError(
            f"торговая пара {symbol} не найдена среди фьючерсов Bybit "
            f"(API: {payload.get('retCode')} {payload.get('retMsg')})"
        )

    instruments = payload.get("result", {}).get("list", [])
    if not any(item.get("symbol") == symbol for item in instruments):
        raise RuntimeError(
            f"торговая пара {symbol} не найдена среди фьючерсов Bybit (category=linear)"
        )


def date_range(start: date, end: date) -> list[date]:
    days = []
    current = start
    while current <= end:
        days.append(current)
        current += timedelta(days=1)
    return days


def download_day(symbol: str, day: date, target_path: Path) -> bool:
    """Скачивает один дневной файл. Возвращает False, если файла нет (404)."""
    date_str = day.strftime("%Y-%m-%d")
    url = f"{PUBLIC_DATA_BASE}/{symbol}/{symbol}{date_str}.csv.gz"

    for attempt in range(1, DOWNLOAD_RETRIES + 1):
        try:
            req = request.Request(url, headers={"User-Agent": USER_AGENT})
            with request.urlopen(req, timeout=REQUEST_TIMEOUT) as response:
                total = int(response.headers.get("Content-Length", "0") or 0)
                downloaded = 0
                with target_path.open("wb") as output:
                    while True:
                        chunk = response.read(1 << 20)
                        if not chunk:
                            break
                        output.write(chunk)
                        downloaded += len(chunk)
                print(
                    f"  downloaded {downloaded / (1 << 20):.1f} MB"
                    + (f" / {total / (1 << 20):.1f} MB" if total else ""),
                    flush=True,
                )
            return True
        except error.HTTPError as exc:
            if exc.code == 404:
                return False
            if exc.code in (403, 429, 500, 502, 503, 504) and attempt < DOWNLOAD_RETRIES:
                wait = 2 ** (attempt - 1)
                print(f"  HTTP {exc.code}, повтор через {wait} с...", flush=True)
                time.sleep(wait)
                continue
            raise RuntimeError(f"HTTP {exc.code} при загрузке {url}") from exc
        except (error.URLError, TimeoutError, OSError) as exc:
            if attempt < DOWNLOAD_RETRIES:
                wait = 2 ** (attempt - 1)
                print(f"  ошибка загрузки ({exc}), повтор через {wait} с...", flush=True)
                time.sleep(wait)
                continue
            raise RuntimeError(f"не удалось скачать {url}: {exc}") from exc

    return False


def update_bar(bars: dict[int, SecondBar], second: int, row: tuple) -> None:
    (
        open_ts,
        open_price,
        high,
        low,
        close_ts,
        close_price,
        buy_volume,
        sell_volume,
        volume,
        price_volume,
        trade_count,
    ) = row

    bar = bars.get(second)
    if bar is None:
        bars[second] = SecondBar(
            open_ts=open_ts,
            open=open_price,
            high=high,
            low=low,
            close_ts=close_ts,
            close=close_price,
            buy_volume=buy_volume,
            sell_volume=sell_volume,
            volume=volume,
            price_volume=price_volume,
            trade_count=trade_count,
        )
        return

    # Устойчивая сортировка по timestamp: при равном времени open остаётся
    # первым в файле, close — последним.
    if open_ts < bar.open_ts:
        bar.open_ts = open_ts
        bar.open = open_price
    if close_ts >= bar.close_ts:
        bar.close_ts = close_ts
        bar.close = close_price

    bar.high = max(bar.high, high)
    bar.low = min(bar.low, low)
    bar.buy_volume += buy_volume
    bar.sell_volume += sell_volume
    bar.volume += volume
    bar.price_volume += price_volume
    bar.trade_count += trade_count


def process_day_file(path: Path) -> dict[int, SecondBar]:
    """Читает дневной csv.gz чанками и агрегирует сделки по секундам."""
    bars: dict[int, SecondBar] = {}

    try:
        reader = pd.read_csv(
            path,
            sep=",",
            usecols=list(REQUIRED_COLUMNS),
            dtype={
                "timestamp": "float64",
                "side": "string",
                "size": "float64",
                "price": "float64",
                "tickDirection": "string",
            },
            chunksize=CHUNK_SIZE,
            on_bad_lines="skip",
            encoding="utf-8-sig",
            compression="gzip",
        )
    except ValueError as exc:
        raise RuntimeError(f"в файле нет нужных колонок: {exc}") from exc

    for chunk in reader:
        if chunk.empty:
            continue

        timestamp = pd.to_numeric(chunk["timestamp"], errors="coerce")
        price = pd.to_numeric(chunk["price"], errors="coerce")
        size = pd.to_numeric(chunk["size"], errors="coerce")

        valid = (
            np.isfinite(timestamp)
            & (timestamp > 0)
            & np.isfinite(price)
            & (price > 0)
            & np.isfinite(size)
            & (size >= 0)
        )
        if not valid.any():
            continue

        chunk = chunk.loc[valid].copy()
        timestamp = timestamp.loc[valid]
        price = price.loc[valid]
        size = size.loc[valid]

        side = chunk["side"].fillna("").astype(str).str.strip().str.lower()
        tick = chunk["tickDirection"].fillna("").astype(str).str.strip().str.lower()

        is_buy = side.eq("buy")
        is_sell = side.eq("sell")
        unresolved = ~(is_buy | is_sell)
        is_buy = is_buy | (unresolved & tick.isin(["plustick", "zeroplustick"]))
        is_sell = is_sell | (unresolved & tick.isin(["minustick", "zerominustick"]))

        chunk["second"] = np.floor(timestamp).astype(np.int64) * 1000
        chunk["buy_volume"] = np.where(is_buy, size, 0.0)
        chunk["sell_volume"] = np.where(is_sell, size, 0.0)
        chunk["volume"] = size
        chunk["price_volume"] = price * size

        if not chunk["timestamp"].is_monotonic_increasing:
            chunk.sort_values("timestamp", kind="mergesort", inplace=True)

        grouped = chunk.groupby("second", sort=False).agg(
            open_ts=("timestamp", "first"),
            open=("price", "first"),
            high=("price", "max"),
            low=("price", "min"),
            close_ts=("timestamp", "last"),
            close=("price", "last"),
            buy_volume=("buy_volume", "sum"),
            sell_volume=("sell_volume", "sum"),
            volume=("volume", "sum"),
            price_volume=("price_volume", "sum"),
            trade_count=("price", "size"),
        )

        for second, row in grouped.iterrows():
            update_bar(
                bars,
                int(second),
                (
                    float(row["open_ts"]),
                    float(row["open"]),
                    float(row["high"]),
                    float(row["low"]),
                    float(row["close_ts"]),
                    float(row["close"]),
                    float(row["buy_volume"]),
                    float(row["sell_volume"]),
                    float(row["volume"]),
                    float(row["price_volume"]),
                    int(row["trade_count"]),
                ),
            )

    return bars


def fmt(value: float) -> str:
    text = f"{value:.10f}".rstrip("0").rstrip(".")
    if text in ("", "-", "-0"):
        return "0"
    return text


def prepare_output(output_path: Path, append: bool) -> None:
    if append and output_path.exists() and output_path.stat().st_size > 0:
        return

    # Новый запуск без --append всегда создаёт файл заново с заголовком.
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as output:
        output.write(HEADER + "\n")


def write_bars(output_path: Path, bars: dict[int, SecondBar], append: bool) -> int:
    if not bars:
        return 0

    mode = "a" if append else "w"
    with output_path.open(mode, encoding="utf-8", newline="") as output:
        if not append:
            output.write(HEADER + "\n")

        for second in sorted(bars):
            bar = bars[second]
            vwap = bar.price_volume / bar.volume if bar.volume > 0 else 0.0
            output.write(
                "\t".join(
                    (
                        str(second),
                        fmt(bar.open),
                        fmt(bar.high),
                        fmt(bar.low),
                        fmt(bar.close),
                        fmt(bar.buy_volume),
                        fmt(bar.sell_volume),
                        str(bar.trade_count),
                        fmt(vwap),
                    )
                )
                + "\n"
            )

    return len(bars)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Скачивание и агрегация публичных фьючерсных сделок Bybit в 1s-бары."
    )
    parser.add_argument("symbol", type=parse_symbol, help="торговая пара, например BTCUSDT")
    parser.add_argument("start_date", type=parse_date, help="дата начала DD.MM.YYYY")
    parser.add_argument("end_date", type=parse_date, help="дата окончания DD.MM.YYYY")
    parser.add_argument(
        "--append",
        action="store_true",
        help="дописывать в существующий aggregate_1s.csv вместо создания нового",
    )
    args = parser.parse_args()

    symbol: str = args.symbol
    start: date = args.start_date
    end: date = args.end_date

    if end < start:
        print("Ошибка: дата окончания меньше даты начала.", file=sys.stderr)
        return 1

    last_available = datetime.now(timezone.utc).date() - timedelta(days=1)
    if end > last_available:
        print(
            f"Внимание: данные за {end.strftime('%d.%m.%Y')} ещё не опубликованы. "
            f"Диапазон будет ограничен {last_available.strftime('%d.%m.%Y')}.",
            file=sys.stderr,
        )
        end = last_available

    if start > end:
        print("Ошибка: в выбранном диапазоне ещё нет опубликованных дневных данных.", file=sys.stderr)
        return 1

    try:
        validate_futures_symbol(symbol)
    except RuntimeError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1

    symbol_dir = SCRIPT_DIR / symbol
    symbol_dir.mkdir(parents=True, exist_ok=True)
    output_path = symbol_dir / OUTPUT_FILE_NAME

    if output_path.exists() and not args.append:
        print(f"Файл {output_path} будет перезаписан.")
    elif args.append and output_path.exists():
        print(f"Дозапись в {output_path}.")

    days = date_range(start, end)
    print(
        f"Торговая пара: {symbol}; период: {start.strftime('%d.%m.%Y')} - "
        f"{end.strftime('%d.%m.%Y')}; дней: {len(days)}"
    )

    processed = 0
    skipped = []
    failed = []
    total_rows = 0

    try:
        prepare_output(output_path, append=args.append)
    except OSError as exc:
        print(f"Ошибка: не удалось создать {output_path}: {exc}", file=sys.stderr)
        return 1

    for index, day in enumerate(days, start=1):
        date_str = day.strftime("%Y-%m-%d")
        temp_path = symbol_dir / f".{symbol}_{date_str}.csv.gz.part"
        print(f"[{index}/{len(days)}] {date_str} ...", flush=True)

        try:
            available = download_day(symbol, day, temp_path)
            if not available:
                print("  пропуск: файла нет на public.bybit.com", flush=True)
                skipped.append(day)
                continue

            bars = process_day_file(temp_path)
            if not bars:
                print("  пропуск: нет валидных сделок", flush=True)
                skipped.append(day)
                continue

            rows = write_bars(output_path, bars, append=True)

            processed += 1
            total_rows += rows
            print(f"  OK: {rows:,} секунд", flush=True)
        except Exception as exc:  # noqa: BLE001 - нужен общий отчёт по дням
            print(f"  ОШИБКА: {exc}", flush=True)
            failed.append((day, str(exc)))
        finally:
            if temp_path.exists():
                temp_path.unlink()

    print("\n=== ИТОГ ===")
    print(f"Обработано дней: {processed}")
    print(f"Всего 1s-строк: {total_rows:,}")
    print(f"Пропущено дней: {len(skipped)}")
    if skipped:
        print("  " + ", ".join(day.strftime("%d.%m.%Y") for day in skipped[:20]))
        if len(skipped) > 20:
            print(f"  ... и ещё {len(skipped) - 20}")
    if failed:
        print(f"Ошибок загрузки: {len(failed)}")
        for day, message in failed[:20]:
            print(f"  {day.strftime('%d.%m.%Y')}: {message}")
        if len(failed) > 20:
            print(f"  ... и ещё {len(failed) - 20}")

    print(f"Файл: {output_path}")

    if failed:
        return 1
    if processed == 0:
        print("Ошибка: не удалось получить ни одного дня данных.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
