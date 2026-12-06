"""GDELT GKG 수집 및 거래일 지표 계산 (§5.1).

- 수집원은 BigQuery GKG 시간봉(`gdelt_gkg_hourly`)이다.
- 시간봉은 시작 시각 라벨이다 (`22:00` 봉 = `22:00~23:00 UTC`).
- 라이브와 백필 모두 같은 구간 `I(T) = [E(T-1), E(T))` 집계를 사용한다.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from alt_hedge.collect.bigquery_gkg import collect_gkg_window
from alt_hedge.config import load_config
from alt_hedge.collect.gkg import import_hourly_csv
from alt_hedge.db import init_db
from alt_hedge.signals import compute_h_gdelt

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
UTC = timezone.utc


class GdeltError(RuntimeError):
    """GDELT 수집 오류."""


def parse_date(d: str | date) -> date:
    if isinstance(d, date) and not isinstance(d, datetime):
        return d
    return date.fromisoformat(str(d)[:10])


def cutoff_utc_for_trade_date(
    trade_date: str | date,
    end_offset_hours: int = 1,
) -> datetime:
    """거래일 T의 GDELT 구간 종료 시각 E(T)를 UTC datetime으로 반환한다.

    기준시각 cutoff(T) = T 08:00 KST.
    E(T) = cutoff(T) - end_offset_hours = T 07:00 KST = (T-1) 22:00 UTC.
    """
    d = parse_date(trade_date)
    cutoff_kst = datetime(d.year, d.month, d.day, 8, 0, 0, tzinfo=KST)
    e_kst = cutoff_kst - timedelta(hours=end_offset_hours)
    return e_kst.astimezone(UTC)


def deadline_utc_for_trade_date(
    trade_date: str | date,
    deadline_hhmm: str = "08:00",
) -> datetime:
    """거래일 T의 수집 마감 시각(기본 08:00 KST)을 UTC datetime으로 반환한다."""
    d = parse_date(trade_date)
    hh, mm = (int(part) for part in deadline_hhmm.split(":"))
    return datetime(d.year, d.month, d.day, hh, mm, 0, tzinfo=KST).astimezone(UTC)


def iso_utc(dt_utc: datetime) -> str:
    return dt_utc.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def collect_for_trade_date(
    conn: sqlite3.Connection,
    trade_date: str | date,
    cfg: dict[str, Any],
    *,
    enforce_deadline: bool = True,
) -> dict[str, dict[str, Any]]:
    """거래일 T의 GKG 구간을 BigQuery에서 수집한다."""
    deadline_utc = (
        deadline_utc_for_trade_date(trade_date, str(cfg.get("gdelt_deadline", "08:00")))
        if enforce_deadline
        else None
    )
    start_utc, end_utc = _gkg_trade_bounds(trade_date, trade_date, cfg)
    result = collect_gkg_window(conn, start_utc, end_utc, cfg, deadline=deadline_utc, require_complete=True)
    return {"gkg": result}


# exchange_calendars XKRX에 아직 반영되지 않은 KRX 휴장일 (2026년 공휴일 재지정 제헌절)
EXTRA_KRX_HOLIDAYS: frozenset[date] = frozenset({date(2026, 7, 17)})


def get_krx_sessions(start_date: str | date, end_date: str | date) -> list[date]:
    """`exchange_calendars` XKRX 기준 거래일 목록에서 `EXTRA_KRX_HOLIDAYS`를 뺀 목록을 반환한다."""
    cal = xcals.get_calendar("XKRX")
    d_start = pd.Timestamp(parse_date(start_date))
    d_end = pd.Timestamp(parse_date(end_date))
    sessions = cal.sessions_in_range(d_start, d_end)
    return [ts.date() for ts in sessions if ts.date() not in EXTRA_KRX_HOLIDAYS]


def _gkg_trade_bounds(start: str | date, end: str | date, cfg: dict[str, Any]) -> tuple[datetime, datetime]:
    sessions = get_krx_sessions(start, end)
    if not sessions:
        raise GdeltError("GKG를 수집할 KRX 거래일이 없습니다.")
    first, last = sessions[0], sessions[-1]
    previous = get_krx_sessions(first - timedelta(days=20), first - timedelta(days=1))
    if not previous:
        raise GdeltError(f"{first} 직전 KRX 거래일을 찾을 수 없습니다.")
    offset = int(cfg.get("gdelt_end_offset_hours", 1))
    return cutoff_utc_for_trade_date(previous[-1], offset), cutoff_utc_for_trade_date(last, offset)


def backfill_gkg(
    conn: sqlite3.Connection, start: str | date, end: str | date, cfg: dict[str, Any],
    *, max_chunks: int | None = None, reverse: bool | None = None,
) -> dict[str, int]:
    """Catch up missing GKG ranges, skipping grids already imported from CSV."""
    cursor, end_utc = _gkg_trade_bounds(start, end, cfg)
    step = timedelta(days=int(cfg.get("gdelt_chunk_days", 7)))
    if step <= timedelta(0):
        raise ValueError("gdelt_chunk_days는 양수여야 합니다.")
    windows = []
    while cursor < end_utc:
        stop = min(cursor + step, end_utc)
        windows.append((cursor, stop))
        cursor = stop
    newest_first = cfg.get("gdelt_backfill_reverse", True) if reverse is None else reverse
    if newest_first:
        windows.reverse()
    stats = {"total_chunks": len(windows), "fetched_chunks": 0, "skipped_chunks": 0}
    for start_utc, stop_utc in windows:
        if max_chunks is not None and stats["fetched_chunks"] >= max_chunks:
            break
        hours = (stop_utc - start_utc) // timedelta(hours=1)
        present = conn.execute(
            "SELECT COUNT(*) FROM gdelt_gkg_hourly WHERE ts_utc >= ? AND ts_utc < ?",
            (iso_utc(start_utc), iso_utc(stop_utc)),
        ).fetchone()[0]
        if present == hours:
            stats["skipped_chunks"] += 1
            continue
        result = collect_gkg_window(conn, start_utc, stop_utc, cfg)
        logger.info("GKG %s ~ %s: %s", iso_utc(start_utc), iso_utc(stop_utc), result)
        stats["fetched_chunks"] += 1
    return stats


def aggregate_interval_metrics(
    rows: Iterable[dict[str, Any]], *, tone_count_field: str = "count"
) -> dict[str, float | int | None]:
    """구간 I(T) = [E(T-1), E(T)) 내 시간별 행들로부터 cnt, nrm, tone, lvr를 계산한다 (§5.1).

    - cnt  = Σ_{i∈I} value_i                    (응답에 없는 시간은 0건)
    - nrm  = Σ_{i∈I, 응답에 있음} norm_i
    - tone = 시간별 평균 톤을 톤 집계에 쓰인 기사 수로 가중한 평균
    - lvr  = log((cnt + 1) / nrm)               (nrm <= 0이면 None)
    """
    cnt = 0.0
    nrm = 0.0
    weighted_tone_num = 0.0
    weighted_tone_den = 0.0
    n_hours_with_norm = 0

    for row in rows:
        c = row["count"]
        n = row["norm"]
        t = row["tone"]

        c_val = float(c) if c is not None else 0.0
        cnt += c_val

        if n is not None:
            nrm += float(n)
            n_hours_with_norm += 1

        if t is not None and c_val > 0:
            tone_count = float(row[tone_count_field])
            weighted_tone_num += float(t) * tone_count
            weighted_tone_den += tone_count

    tone: float | None = None
    if cnt > 0 and weighted_tone_den > 0:
        tone = weighted_tone_num / weighted_tone_den

    lvr: float | None = None
    if n_hours_with_norm > 0 and nrm > 0:
        lvr = math.log((cnt + 1.0) / nrm)

    return {
        "cnt": cnt,
        "nrm": nrm if n_hours_with_norm > 0 else None,
        "tone": tone,
        "lvr": lvr,
        "hours_present": n_hours_with_norm,
    }


DAILY_METRIC_COLUMNS = [
    "date", "cnt", "nrm", "tone", "lvr", "hours_present", "status", "p_T", "p_V", "h_gdelt", "tone_drop",
]


def compute_daily_gdelt_metrics(
    conn: sqlite3.Connection,
    start_date: str | date,
    end_date: str | date,
    *,
    end_offset_hours: int = 1,
    pct_window: int = 252,
    tone_threshold: float = 0.75,
) -> pd.DataFrame:
    """DB의 시간별 자료로 거래일별 원본 지표와 `p_T`, `p_V`, `h_gdelt`를 계산한다.

    구간 `I(T) = [E(T-1), E(T))`이다.
    GDELT 시간봉은 시작 시각 라벨이므로 `E(T)` 봉(`22:00~23:00 UTC`)은 컷오프 이후라 제외한다.
    반환 열은 `DAILY_METRIC_COLUMNS` 순서다.

    `status` 값:
    - `ok`: `I(T)`를 모두 수집했고 `cnt > 0`
    - `zero`: 전체가 덮였고 `cnt == 0` (tone 결측 → `p_T = 0.5`)
    - `missing`: 구간 안에 전체 기사 수(`norm`)가 없는 시간봉이 있음.
      `cnt`, `nrm`, `tone`, `lvr`는 NaN이라 백분위 이력에서 빠지고 `h_gdelt = 0`이다 (§5 GDELT 미수집).
      `p_T`는 tone 결측 기본값 0.5, `p_V`는 NaN이다.

    `hours_present`는 구간 안에서 `norm`이 있는 시간 수이며 `missing`에도 실제 값을 남긴다.
    `p_T`는 전 거래일 대비 톤 급락 폭(`tone_drop`)의 과거 순위다. 두 날 중 한 날의
    톤이 없으면 `p_T = 0.5`, `h_gdelt = 0`이다. 순위 이력이 없으면 순위가 NaN일 수 있다.
    """
    sessions = get_krx_sessions(start_date, end_date)
    if not sessions:
        return pd.DataFrame(columns=DAILY_METRIC_COLUMNS)
    all_sessions = get_krx_sessions(sessions[0] - timedelta(days=20), sessions[-1])
    prev_of = dict(zip(all_sessions[1:], all_sessions[:-1]))

    hourly_query = """
        SELECT tone, count, norm, tone_count FROM gdelt_gkg_hourly
        WHERE ts_utc >= ? AND ts_utc < ? ORDER BY ts_utc
    """
    records: list[dict[str, Any]] = []
    for t_date in sessions:
        prev_date = prev_of[t_date]
        e_prev_dt = cutoff_utc_for_trade_date(prev_date, end_offset_hours)
        e_curr_dt = cutoff_utc_for_trade_date(t_date, end_offset_hours)

        rows = conn.execute(hourly_query, (iso_utc(e_prev_dt), iso_utc(e_curr_dt))).fetchall()
        m = aggregate_interval_metrics(rows, tone_count_field="tone_count")
        covered = m["hours_present"] == (e_curr_dt - e_prev_dt) // timedelta(hours=1)
        if not covered:
            status = "missing"
            m.update(cnt=None, nrm=None, tone=None, lvr=None)
        elif m["cnt"] > 0:
            status = "ok"
        else:
            status = "zero"
        records.append({"date": t_date.isoformat(), **m, "status": status})

    df = pd.DataFrame(records)
    for col in ("cnt", "nrm", "tone", "lvr"):
        df[col] = df[col].astype(float)
    out = compute_h_gdelt(df, window=pct_window, tone_threshold=tone_threshold)
    out.loc[out["status"] == "missing", "h_gdelt"] = 0.0
    return out[DAILY_METRIC_COLUMNS]


def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="GDELT 글로벌 미디어 지표 수집 및 집계")
    parser.add_argument("--config", default=None, help="config.yaml 경로")
    parser.add_argument("--verbose", action="store_true", help="상세 로그 출력")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_daily = sub.add_parser("daily", help="라이브 거래일 T 수집 (08:00 마감 적용)")
    p_daily.add_argument("--date", required=True, help="거래일 YYYY-MM-DD")
    p_daily.add_argument("--no-deadline", action="store_true", help="08:00 마감 미적용")

    p_backfill = sub.add_parser("backfill", help="BigQuery GKG 7일 청크 이어받기 백필")
    p_backfill.add_argument("--start", default=None, help="시작일 YYYY-MM-DD (기본 config 값)")
    p_backfill.add_argument("--end", default=None, help="종료일 YYYY-MM-DD (기본 오늘)")
    p_backfill.add_argument("--max-chunks", type=int, default=None, help="이번 실행에서 처리할 최대 청크 수")
    p_backfill.add_argument("--no-reverse", dest="reverse", action="store_false", default=None, help="과거부터 최신 순서로 백필")

    p_import = sub.add_parser("import-gkg", help="BigQuery GKG 시간봉 CSV 적재")
    p_import.add_argument("csv", help="gkg_hourly.sql의 CSV 결과 경로")

    p_metrics = sub.add_parser("metrics", help="DB의 GKG 시간봉으로 거래일별 헤지 신호 계산")
    p_metrics.add_argument("--start", required=True, help="시작 거래일 YYYY-MM-DD")
    p_metrics.add_argument("--end", required=True, help="종료 거래일 YYYY-MM-DD")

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
        if args.cmd == "daily":
            res = collect_for_trade_date(
                conn,
                args.date,
                cfg,
                enforce_deadline=not args.no_deadline,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "backfill":
            start = args.start or cfg.get("gdelt_backfill_start", "2021-12-01")
            end = args.end or datetime.now(KST).date().isoformat()
            res = backfill_gkg(conn, start, end, cfg, max_chunks=args.max_chunks, reverse=args.reverse)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "import-gkg":
            print(json.dumps(import_hourly_csv(conn, args.csv), ensure_ascii=False))
            return 0

        if args.cmd == "metrics":
            df = compute_daily_gdelt_metrics(
                conn,
                args.start,
                args.end,
                end_offset_hours=int(cfg.get("gdelt_end_offset_hours", 1)),
                pct_window=int(cfg.get("pct_window", 252)),
                tone_threshold=float(cfg.get("gdelt_tone_threshold", 0.75)),
            )
            print(df.to_string(index=False))
            return 0
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
