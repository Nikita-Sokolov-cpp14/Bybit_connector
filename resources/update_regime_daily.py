#!/usr/bin/env python3
"""Проверка и обновление resources/regime/<SYMBOL>.csv.

Что делает:
  1. Читает seed-файл режима и проверяет, что в нём есть все завершённые
     UTC-дни до вчерашнего включительно.
  2. Недостающие дни сначала пытается получить с Bybit (дневные klines
     выбранного символа, UTC).
  3. Если биржа не отдала день, берёт 1s-бары из
     log_files/<SYMBOL>/aggregated_1s.csv и агрегирует их в дневной OHLC.
  4. Если день не найден нигде — печатает ошибку и завершается с кодом 1.

Если файла нет или он пуст, seed строится с нуля: все завершённые дни
скачиваются с Bybit (или берутся из лога) за диапазон --start .. вчера.
Текущий (незавершённый) UTC-день добавляется/обновляется из
log_files/<SYMBOL>/aggregated_1s.csv, если там уже есть данные; иначе файл
создаётся без сегодняшней строки. C++ использует его только как начало
сегодняшнего дневного OHLC; в автомат режима день попадает после
завершения (после 00:00 UTC).

Примеры:
    python3 resources/update_regime_daily.py        (по умолчанию BTCUSDT)
    python3 resources/update_regime_daily.py --symbol ETHUSDT
    python3 resources/update_regime_daily.py --as-of 2026-11-27
    python3 resources/update_regime_daily.py --no-api
    python3 resources/update_regime_daily.py --file /tmp/regime.csv --start 2026-11-01
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib import error, request

import pandas as pd

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
DEFAULT_REGIME_DIR = SCRIPT_DIR / "regime"
DEFAULT_LOG_DIR = PROJECT_ROOT / "log_files"
KLINE_URL = "https://api.bybit.com/v5/market/kline"
DEFAULT_SYMBOL = "BTCUSDT"
DEFAULT_START = date(2024, 9, 1)
MAX_KLINE_DAYS = 1000


def utc_day_start_ms(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp() * 1000)


def parse_day(value: str) -> date:
    text = value.strip()
    # "2024-09-01" или "2024-09-01 00:00:00+00:00"
    return date.fromisoformat(text[:10])


def fmt_price(value: float) -> str:
    text = f"{float(value):.10f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def fmt_date(value: date) -> str:
    # Сохраняем формат исходного файла.
    return f"{value.isoformat()} 00:00:00+00:00"


def load_existing(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        frame = pd.read_csv(path)
    except pd.errors.EmptyDataError:
        # Пустой файл считаем отсутствующим: его нужно построить с нуля.
        return []
    required = {"date", "open", "high", "low", "close"}
    if not required.issubset(frame.columns):
        raise ValueError(f"{path}: нужны колонки date,open,high,low,close")
    rows = []
    for _, row in frame.iterrows():
        try:
            day = parse_day(str(row["date"]))
            open_ = float(row["open"])
            high = float(row["high"])
            low = float(row["low"])
            close = float(row["close"])
        except (TypeError, ValueError):
            continue
        if not all(pd.notna([open_, high, low, close])):
            continue
        rows.append({"date": day, "open": open_, "high": high, "low": low, "close": close})
    rows.sort(key=lambda r: r["date"])
    # duplicates: last wins
    dedup = {}
    for row in rows:
        dedup[row["date"]] = row
    return [dedup[d] for d in sorted(dedup)]


def fetch_api(symbol: str, missing: list[date]) -> dict[date, dict]:
    """Дневные klines Bybit. Возвращает {date: OHLC}."""
    result: dict[date, dict] = {}
    if not missing:
        return result

    start = missing[0]
    end = missing[-1]
    cursor = start
    while cursor <= end:
        chunk_end = min(end, cursor + timedelta(days=MAX_KLINE_DAYS - 1))
        params = (
            f"category=linear&symbol={symbol}&interval=D"
            f"&start={utc_day_start_ms(cursor)}"
            f"&end={utc_day_start_ms(chunk_end + timedelta(days=1)) - 1}"
            f"&limit={MAX_KLINE_DAYS}"
        )
        url = f"{KLINE_URL}?{params}"
        req = request.Request(url, headers={"User-Agent": "HFT-regime-updater/1.0"})
        try:
            with request.urlopen(req, timeout=30) as response:
                payload = json.load(response)
        except (error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Bybit API недоступен: {exc}") from exc

        if payload.get("retCode") != 0:
            raise RuntimeError(
                f"Bybit API retCode={payload.get('retCode')} {payload.get('retMsg')}"
            )
        for item in payload.get("result", {}).get("list", []):
            try:
                day = datetime.fromtimestamp(int(item[0]) / 1000, tz=timezone.utc).date()
                open_, high, low, close = map(float, item[1:5])
            except (ValueError, TypeError, IndexError):
                continue
            result[day] = {"date": day, "open": open_, "high": high, "low": low, "close": close}
        cursor = chunk_end + timedelta(days=1)
    return result


def load_from_log(log_path: Path, missing: list[date]) -> dict[date, dict]:
    if not log_path.exists():
        return {}
    frame = pd.read_csv(
        log_path,
        sep="\t",
        usecols=["ts", "open", "high", "low", "close"],
        dtype={"ts": "int64", "open": "float64", "high": "float64",
               "low": "float64", "close": "float64"},
        on_bad_lines="skip",
    )
    if frame.empty:
        return {}
    frame["day"] = (frame["ts"] // 86400000).astype("int64")
    wanted = {utc_day_start_ms(d) // 86400000: d for d in missing}
    frame = frame[frame["day"].isin(wanted.keys())]
    if frame.empty:
        return {}

    grouped = frame.groupby("day", sort=True).agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
    )
    result: dict[date, dict] = {}
    for day_number, row in grouped.iterrows():
        day = wanted[int(day_number)]
        result[day] = {
            "date": day,
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
        }
    return result


def write_file(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        fh.write("date,open,high,low,close\n")
        for row in sorted(rows, key=lambda r: r["date"]):
            fh.write(
                f"{fmt_date(row['date'])},{fmt_price(row['open'])},"
                f"{fmt_price(row['high'])},{fmt_price(row['low'])},"
                f"{fmt_price(row['close'])}\n"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Проверить и обновить seed режима")
    parser.add_argument("--file", type=Path, default=None,
                        help="по умолчанию resources/regime/<SYMBOL>.csv")
    parser.add_argument("--log-file", type=Path, default=None,
                        help="по умолчанию log_files/<SYMBOL>/aggregated_1s.csv")
    parser.add_argument("--symbol", default=DEFAULT_SYMBOL)
    parser.add_argument("--start", type=parse_day, default=DEFAULT_START,
                        help="с какой даты строить файл, если он отсутствует")
    parser.add_argument("--as-of", type=parse_day, default=None,
                        help="дата запуска (UTC); по умолчанию сегодня")
    parser.add_argument("--no-api", action="store_true", help="не обращаться к Bybit")
    parser.add_argument("--exclude-today", action="store_true",
                        help="не добавлять текущий незавершённый день из лога")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    as_of = args.as_of or datetime.now(timezone.utc).date()
    target_end = as_of - timedelta(days=1)  # последний завершённый UTC-день
    if target_end < args.start:
        target_end = args.start
    current_day = as_of
    include_today = not args.exclude_today

    path = args.file or (DEFAULT_REGIME_DIR / f"{args.symbol}.csv")
    log_file = args.log_file or (DEFAULT_LOG_DIR / args.symbol / "aggregated_1s.csv")
    try:
        existing = load_existing(path)
    except Exception as exc:
        print(f"ERROR: не удалось прочитать {path}: {exc}", file=sys.stderr)
        return 1

    existing_by_date = {row["date"]: row for row in existing}
    if existing:
        print(f"{path}: последняя дата {existing[-1]['date']}, "
              f"завершённые дни нужны до {target_end}", flush=True)
    else:
        print(f"{path}: файл отсутствует/пуст, строим с {args.start} по {target_end}",
              flush=True)

    missing_completed = []
    cursor = args.start
    while cursor <= target_end:
        if cursor not in existing_by_date:
            missing_completed.append(cursor)
        cursor += timedelta(days=1)

    #! Последний завершённый день всегда перечитываем: вчера он мог быть
    #! добавлен как частичный "текущий" день из лога.
    refresh_days = {target_end} if target_end >= args.start else set()
    api_needed = sorted(set(missing_completed) | refresh_days)

    sources: dict[date, str] = {}
    resolved: dict[date, dict] = {}

    if api_needed and not args.no_api:
        try:
            api_rows = fetch_api(args.symbol, api_needed)
            for day in api_needed:
                if day in api_rows:
                    resolved[day] = api_rows[day]
                    sources[day] = "bybit"
        except Exception as exc:
            print(f"WARNING: Bybit API не сработал: {exc}", file=sys.stderr)

    log_needed = [d for d in api_needed if d not in resolved]
    if include_today and current_day >= args.start:
        log_needed.append(current_day)
    log_needed = sorted(set(log_needed))

    if log_needed:
        try:
            log_rows = load_from_log(log_file, log_needed)
            for day in log_needed:
                if day in log_rows:
                    resolved[day] = log_rows[day]
                    sources[day] = "log_today" if day == current_day else "log"
        except Exception as exc:
            print(f"WARNING: не удалось прочитать {log_file}: {exc}", file=sys.stderr)

    unresolved_completed = [d for d in missing_completed if d not in resolved]
    if unresolved_completed:
        dates = ", ".join(d.isoformat() for d in unresolved_completed)
        print(
            f"ERROR: нет данных за {dates}. "
            f"Bybit API и {log_file} не содержат эти дни.",
            file=sys.stderr,
        )
        return 1

    today_added_or_updated = False
    if include_today and current_day >= args.start:
        if current_day in resolved:
            today_added_or_updated = True
        elif current_day in existing_by_date:
            #! Лог сегодня пуст, но строка уже есть — оставляем как есть.
            print(f"WARNING: за текущий день {current_day} нет новых данных в "
                  f"{log_file}; оставлена прежняя строка.", file=sys.stderr)
        else:
            #! Сегодняшний день ещё может быть пустым в логе. Это не повод
            #! отказываться создавать/обновлять файл завершёнными днями:
            #! строка за сегодня появится при следующем запуске, когда лог
            #! накопит данные.
            print(
                f"WARNING: за текущий день {current_day} нет данных в "
                f"{log_file}; файл будет создан/обновлён без сегодняшней строки.",
                file=sys.stderr,
            )

    def same_row(a: dict, b: dict) -> bool:
        return all(abs(float(a[k]) - float(b[k])) <= 1e-9
                   for k in ("open", "high", "low", "close"))

    changed_days = []
    for day, row in resolved.items():
        old = existing_by_date.get(day)
        if old is None or not same_row(old, row):
            changed_days.append(day)
    changed_days.sort()

    if not changed_days:
        msg = (f"OK: {path} свежий. Завершённые дни до {target_end}"
               f" уже есть.")
        if include_today and current_day in existing_by_date:
            msg += f" Текущий день {current_day} в файле есть."
        print(msg)
        return 0

    merged = dict(existing_by_date)
    merged.update(resolved)
    rows = [merged[d] for d in sorted(merged)]

    if args.dry_run:
        added = [d for d in changed_days if d not in existing_by_date]
        updated = [d for d in changed_days if d in existing_by_date]
        print(f"DRY-RUN: добавить {len(added)} дн., обновить {len(updated)} дн. "
              f"Диапазон: {changed_days[0]} .. {changed_days[-1]}")
        return 0

    write_file(path, rows)
    added = [d for d in changed_days if d not in existing_by_date]
    updated = [d for d in changed_days if d in existing_by_date]
    src_counts = {}
    for day in changed_days:
        src = sources.get(day, "unknown")
        src_counts[src] = src_counts.get(src, 0) + 1
    src_text = ", ".join(f"{k}: {v}" for k, v in sorted(src_counts.items()))

    parts = [f"добавлено {len(added)}", f"обновлено {len(updated)}"]
    if include_today and current_day in resolved:
        parts.append(f"текущий день {current_day} из лога")
    print(
        f"OK: {path} обновлён ({', '.join(parts)}). "
        f"Источники: {src_text}. Последняя дата: {rows[-1]['date']}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
