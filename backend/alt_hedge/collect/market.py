"""삼성전자(005930) 현물 일봉 수집기.

- 출처: FinanceDataReader `fdr.DataReader(symbol, start, end)` (NH선물 API에는 현물 시세가 없음)
- 저장: market_daily(date, spot_open, spot_close) upsert → 재실행해도 결과가 같다
- 종가가 없거나 0인 행은 저장하지 않고 결과에 보고한다
- 누락 점검: exchange_calendars XKRX 거래일과 저장된 날짜를 비교한다
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Callable

import pandas as pd

from alt_hedge.collect.gdelt import KST, get_krx_sessions, parse_date
from alt_hedge.config import load_config
from alt_hedge.db import init_db

logger = logging.getLogger(__name__)

FetchFn = Callable[[str, str, str], pd.DataFrame]

DAILY_LOOKBACK_DAYS = 10


def fetch_fdr(symbol: str, start: str, end: str) -> pd.DataFrame:
    """FinanceDataReader로 일봉을 받는다."""
    import FinanceDataReader as fdr

    return fdr.DataReader(symbol, start, end)


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f):
        return None
    return f


def normalize_spot_frame(df: pd.DataFrame) -> tuple[list[tuple[str, float | None, float]], list[dict[str, Any]]]:
    """FDR 일봉 DataFrame을 (date, open, close) 행과 제외 행 목록으로 바꾼다."""
    rows: list[tuple[str, float | None, float]] = []
    skipped: list[dict[str, Any]] = []
    if df is None or df.empty:
        return rows, skipped
    for idx, rec in df.iterrows():
        d = pd.Timestamp(idx).date().isoformat()
        open_ = _to_float(rec.get("Open"))
        close = _to_float(rec.get("Close"))
        if close is None or close <= 0:
            skipped.append({"date": d, "open": open_, "close": close})
            continue
        if open_ is not None and open_ <= 0:
            open_ = None
        rows.append((d, open_, close))
    return rows, skipped


def upsert_spot_rows(conn: sqlite3.Connection, rows: list[tuple[str, float | None, float]]) -> int:
    """market_daily에 현물 시가·종가를 upsert한다."""
    if not rows:
        return 0
    with conn:
        conn.executemany(
            """
            INSERT INTO market_daily (date, spot_open, spot_close) VALUES (?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                spot_open = excluded.spot_open,
                spot_close = excluded.spot_close
            """,
            rows,
        )
    return len(rows)


def collect_spot(
    conn: sqlite3.Connection,
    start: str | date,
    end: str | date,
    cfg: dict[str, Any],
    *,
    fetch_fn: FetchFn | None = None,
) -> dict[str, Any]:
    """[start, end] 구간의 현물 일봉을 받아 market_daily에 저장한다."""
    symbol = str(cfg.get("spot_symbol", "005930"))
    s = parse_date(start).isoformat()
    e = parse_date(end).isoformat()
    fetch = fetch_fn or fetch_fdr
    df = fetch(symbol, s, e)
    rows, skipped = normalize_spot_frame(df)
    rows = [r for r in rows if s <= r[0] <= e]
    n = upsert_spot_rows(conn, rows)
    if skipped:
        logger.warning("종가 누락·0 행 %d건 제외: %s", len(skipped), [x["date"] for x in skipped])
    return {
        "symbol": symbol,
        "start": s,
        "end": e,
        "upserted": n,
        "first_date": rows[0][0] if rows else None,
        "last_date": rows[-1][0] if rows else None,
        "skipped": skipped,
    }


def collect_spot_daily(
    conn: sqlite3.Connection,
    trade_date: str | date,
    cfg: dict[str, Any],
    *,
    lookback_days: int = DAILY_LOOKBACK_DAYS,
    fetch_fn: FetchFn | None = None,
) -> dict[str, Any]:
    """거래일 T 기준 최근 lookback_days 달력일 구간을 받아 전 거래일 종가를 확보한다."""
    d = parse_date(trade_date)
    return collect_spot(conn, d - timedelta(days=lookback_days), d, cfg, fetch_fn=fetch_fn)


def missing_spot_sessions(conn: sqlite3.Connection, start: str | date, end: str | date) -> list[date]:
    """XKRX 거래일 중 market_daily에 종가가 없는 날짜를 반환한다."""
    s = parse_date(start).isoformat()
    e = parse_date(end).isoformat()
    stored = {
        r[0]
        for r in conn.execute(
            "SELECT date FROM market_daily WHERE date BETWEEN ? AND ? AND spot_close IS NOT NULL",
            (s, e),
        )
    }
    return [d for d in get_krx_sessions(s, e) if d.isoformat() not in stored]


def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="삼성전자 현물 일봉 수집기 (FinanceDataReader)")
    parser.add_argument("--config", default=None, help="config.yaml 경로")
    parser.add_argument("--verbose", action="store_true", help="상세 로그 출력")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_backfill = sub.add_parser("backfill", help="구간 일봉 백필 (upsert)")
    p_backfill.add_argument("--start", default=None, help="시작일 YYYY-MM-DD (기본 config spot_start)")
    p_backfill.add_argument("--end", default=None, help="종료일 YYYY-MM-DD (기본 오늘 KST)")

    p_daily = sub.add_parser("daily", help=f"거래일 T 기준 최근 {DAILY_LOOKBACK_DAYS}일 일봉 수집")
    p_daily.add_argument("--date", required=True, help="거래일 YYYY-MM-DD")

    p_check = sub.add_parser("check", help="XKRX 거래일 대비 누락 날짜 출력")
    p_check.add_argument("--start", required=True, help="시작일 YYYY-MM-DD")
    p_check.add_argument("--end", required=True, help="종료일 YYYY-MM-DD")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    cfg = load_config(args.config)
    conn = init_db(cfg["db_path"])
    try:
        if args.cmd == "backfill":
            start = args.start or cfg.get("spot_start", "2022-01-01")
            end = args.end or datetime.now(KST).date().isoformat()
            res = collect_spot(conn, start, end, cfg)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "daily":
            res = collect_spot_daily(conn, args.date, cfg)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "check":
            missing = missing_spot_sessions(conn, args.start, args.end)
            print(json.dumps(
                {"start": args.start, "end": args.end, "missing_count": len(missing),
                 "missing": [d.isoformat() for d in missing]},
                ensure_ascii=False, indent=2,
            ))
            return 1 if missing else 0
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
