"""GDELT 수집 및 거래일 지표 계산 (§5.1).

- 기본 수집원은 BigQuery GKG다. 아래는 DOC 2.0 호환 모드의 응답 규칙이다.
- mode=timelinevolraw: 시간별 삼성전자 언급 기사 수(value) + 전체 기사 수(norm)
- mode=timelinetone:   시간별 평균 감성 톤(value, 음수일수록 부정)
- 7일 청크 요청 → 1시간 해상도(date_resolution=hour). 1일 요청은 15분 해상도라 저장하지 않는다.
- 시간봉은 시작 시각 라벨이다 (`22:00` 봉 = `22:00~23:00 UTC`, 2022-06 15분봉 합계로 실측 확인).
  요청 `[S, E]`는 `S` 봉부터 `E` 봉까지 반환하며, `E` 봉에는 `E` 이후 1시간 자료가 들어 있다.
- 레이트리밋(429) 및 비-JSON 응답 시 백오프 재시도(60, 120, 180, 240, 300, 300...초)
- 라이브와 백필 모두 동일한 7일 요청 + I(T) 자르기 함수 사용
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import httpx
import pandas as pd

from alt_hedge.collect.bigquery_gkg import collect_gkg_window
from alt_hedge.config import load_config
from alt_hedge.collect.gkg import import_hourly_csv
from alt_hedge.db import init_db
from alt_hedge.signals import compute_h_gdelt

logger = logging.getLogger(__name__)

GDELT_DOC_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
MODES = ("timelinevolraw", "timelinetone")
HISTORY_SOURCES = ("doc", "gkg")
BACKOFF_SCHEDULE_SEC = (60, 120, 180, 240, 300)
KST = ZoneInfo("Asia/Seoul")
UTC = timezone.utc


class GdeltError(RuntimeError):
    """GDELT 수집 오류."""


class GdeltDeadlineExceeded(GdeltError):
    """라이브 마감 시각(기본 08:00 KST) 초과."""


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


def format_gdelt_dt(dt_utc: datetime) -> str:
    """UTC datetime을 GDELT API 파라미터 형식(YYYYMMDDHHMMSS)으로 변환한다."""
    return dt_utc.astimezone(UTC).strftime("%Y%m%d%H%M%S")


def normalize_gdelt_ts(ts_str: str) -> str:
    """GDELT 응답의 'YYYYMMDDTHHMMSSZ'를 ISO-8601 UTC 문자열('YYYY-MM-DDTHH:MM:SSZ')로 변환한다."""
    dt = datetime.strptime(ts_str, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_utc(dt_utc: datetime) -> str:
    return dt_utc.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def backoff_delay_sec(attempt: int) -> int:
    """1-based 실패 횟수에 대한 백오프 대기 시간(초): 60, 120, 180, 240, 300, 300..."""
    idx = min(max(attempt - 1, 0), len(BACKOFF_SCHEDULE_SEC) - 1)
    return BACKOFF_SCHEDULE_SEC[idx]


class RateLimiter:
    """두 요청 사이 최소 간격(기본 60초)을 보장한다."""

    def __init__(
        self,
        min_interval_sec: float = 60.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._last_ts: float | None = None

    def wait(self, deadline_utc: datetime | None = None, now_fn: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        if self._last_ts is None or self.min_interval_sec <= 0:
            return
        elapsed = self._monotonic() - self._last_ts
        remaining = self.min_interval_sec - elapsed
        if remaining > 0:
            if deadline_utc is not None:
                left = (deadline_utc - now_fn()).total_seconds()
                if left <= 0 or remaining >= left:
                    raise GdeltDeadlineExceeded(
                        f"GDELT 마감 시각 초과(필요 대기 {remaining:.1f}s, 잔여 {left:.1f}s)"
                    )
            logger.info("GDELT 요청 간격 유지: %.1f초 대기", remaining)
            self._sleep(remaining)

    def mark(self) -> None:
        self._last_ts = self._monotonic()


def fetch_gdelt_mode(
    client: httpx.Client,
    query: str,
    mode: str,
    start_utc: datetime,
    end_utc: datetime,
    *,
    rate_limiter: RateLimiter | None = None,
    deadline_utc: datetime | None = None,
    max_retries: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, Any]:
    """GDELT DOC 2.0 API 단일 mode 요청을 수행하고 JSON dict를 반환한다."""
    if mode not in MODES:
        raise ValueError(f"지원하지 않는 GDELT mode: {mode}")

    params = {
        "query": query,
        "mode": mode,
        "format": "json",
        "startdatetime": format_gdelt_dt(start_utc),
        "enddatetime": format_gdelt_dt(end_utc),
    }

    attempt = 0
    while True:
        if deadline_utc is not None and now_fn() >= deadline_utc:
            raise GdeltDeadlineExceeded(f"GDELT 마감 시각({iso_utc(deadline_utc)}) 도달")

        if rate_limiter is not None:
            rate_limiter.wait(deadline_utc=deadline_utc, now_fn=now_fn)

        attempt += 1
        err_reason: str | None = None
        try:
            resp = client.get(GDELT_DOC_URL, params=params, timeout=30.0)
            if rate_limiter is not None:
                rate_limiter.mark()

            if resp.status_code == 429:
                err_reason = f"HTTP 429: {resp.text[:160].strip()}"
            elif resp.status_code != 200:
                err_reason = f"HTTP {resp.status_code}: {resp.text[:160].strip()}"
            else:
                text = resp.text.strip()
                if not text:
                    # 기사 0건 구간에서 빈 본문이 오는 경우 방지: JSON 파싱 실패로 재시도
                    err_reason = "HTTP 200 빈 응답"
                else:
                    try:
                        payload = resp.json()
                    except ValueError:
                        err_reason = f"HTTP 200 비-JSON 응답: {text[:160]}"
                    else:
                        if not isinstance(payload, dict):
                            err_reason = f"HTTP 200 JSON 루트가 dict가 아님: {type(payload).__name__}"
                        else:
                            return payload
        except httpx.HTTPError as exc:
            if rate_limiter is not None:
                rate_limiter.mark()
            err_reason = f"네트워크 오류: {exc}"

        if max_retries is not None and attempt > max_retries:
            raise GdeltError(f"GDELT {mode} 최대 재시도({max_retries}) 초과: {err_reason}")

        delay = backoff_delay_sec(attempt)
        if deadline_utc is not None:
            left = (deadline_utc - now_fn()).total_seconds()
            if left <= 0 or delay >= left:
                raise GdeltDeadlineExceeded(
                    f"GDELT {mode} 재시도 중 마감 초과({err_reason}, 대기 {delay}s, 잔여 {left:.1f}s)"
                )

        logger.warning(
            "GDELT %s [%s ~ %s] 시도 %d 실패 (%s) → %d초 후 재시도",
            mode,
            params["startdatetime"],
            params["enddatetime"],
            attempt,
            err_reason,
            delay,
        )
        sleep_fn(delay)


def parse_gdelt_payload(mode: str, payload: dict[str, Any]) -> tuple[str | None, list[dict[str, Any]]]:
    """GDELT JSON 응답에서 `(date_resolution, rows)`를 추출한다."""
    query_details = payload.get("query_details") or {}
    resolution = query_details.get("date_resolution")

    timeline = payload.get("timeline") or []
    if not timeline:
        return resolution, []

    data = timeline[0].get("data") or []
    rows: list[dict[str, Any]] = []
    for item in data:
        raw_date = item.get("date")
        if not raw_date:
            continue
        ts_utc = normalize_gdelt_ts(raw_date)
        val = item.get("value")
        val_f = float(val) if val is not None else None

        if mode == "timelinevolraw":
            norm = item.get("norm")
            norm_f = float(norm) if norm is not None else None
            rows.append({"ts_utc": ts_utc, "count": val_f, "norm": norm_f})
        elif mode == "timelinetone":
            rows.append({"ts_utc": ts_utc, "tone": val_f})
        else:
            raise ValueError(f"지원하지 않는 GDELT mode: {mode}")

    return resolution, rows


def upsert_gdelt_rows(conn: sqlite3.Connection, mode: str, rows: Iterable[dict[str, Any]]) -> int:
    """`gdelt_hourly` 테이블에 mode별 컬럼만 부분 업서트한다."""
    rows_list = list(rows)
    if not rows_list:
        return 0

    if mode == "timelinevolraw":
        conn.executemany(
            """
            INSERT INTO gdelt_hourly (ts_utc, count, norm, updated_at)
            VALUES (:ts_utc, :count, :norm, CURRENT_TIMESTAMP)
            ON CONFLICT(ts_utc) DO UPDATE SET
                count = excluded.count,
                norm = excluded.norm,
                updated_at = CURRENT_TIMESTAMP
            """,
            rows_list,
        )
    elif mode == "timelinetone":
        conn.executemany(
            """
            INSERT INTO gdelt_hourly (ts_utc, tone, updated_at)
            VALUES (:ts_utc, :tone, CURRENT_TIMESTAMP)
            ON CONFLICT(ts_utc) DO UPDATE SET
                tone = excluded.tone,
                updated_at = CURRENT_TIMESTAMP
            """,
            rows_list,
        )
    else:
        raise ValueError(f"지원하지 않는 GDELT mode: {mode}")
    return len(rows_list)


def is_chunk_fetched(
    conn: sqlite3.Connection,
    query: str,
    mode: str,
    start_utc: datetime,
    end_utc: datetime,
) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM gdelt_chunks
        WHERE query = ? AND mode = ? AND start_utc = ? AND end_utc = ?
        """,
        (query, mode, iso_utc(start_utc), iso_utc(end_utc)),
    ).fetchone()
    return row is not None


def save_raw_payload(
    raw_dir: str | Path,
    mode: str,
    start_utc: datetime,
    end_utc: datetime,
    payload: dict[str, Any],
) -> Path:
    out_dir = Path(raw_dir) / "gdelt"
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = f"{mode}_{format_gdelt_dt(start_utc)}_{format_gdelt_dt(end_utc)}.json"
    out_path = out_dir / fname
    out_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return out_path


def collect_window(
    conn: sqlite3.Connection,
    start_utc: datetime,
    end_utc: datetime,
    *,
    query: str = '"samsung electronics"',
    raw_dir: str | Path | None = None,
    modes: tuple[str, ...] = MODES,
    skip_existing: bool = False,
    client: httpx.Client | None = None,
    rate_limiter: RateLimiter | None = None,
    deadline_utc: datetime | None = None,
    max_retries: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, dict[str, Any]]:
    """단일 기간(`[start_utc, end_utc]`)에 대해 GDELT mode들을 수집하고 원본·DB에 저장한다."""
    owns_client = client is None
    http_client = client or httpx.Client(headers={"User-Agent": "alt-hedge-gdelt/1.0"})
    limiter = rate_limiter if rate_limiter is not None else RateLimiter(60.0, sleep_fn=sleep_fn)

    summary: dict[str, dict[str, Any]] = {}
    try:
        for mode in modes:
            if skip_existing and is_chunk_fetched(conn, query, mode, start_utc, end_utc):
                summary[mode] = {"skipped": True}
                continue

            payload = fetch_gdelt_mode(
                http_client,
                query,
                mode,
                start_utc,
                end_utc,
                rate_limiter=limiter,
                deadline_utc=deadline_utc,
                max_retries=max_retries,
                sleep_fn=sleep_fn,
                now_fn=now_fn,
            )
            resolution, rows = parse_gdelt_payload(mode, payload)
            if rows and resolution != "hour":
                # 시간봉 테이블에 15분봉 등이 섞이면 이후 시간봉과 중복 합산되므로 저장·수집 기록을 남기지 않는다.
                raise GdeltError(
                    f"GDELT {mode} 해상도 {resolution!r} (hour 아님): "
                    f"{iso_utc(start_utc)} ~ {iso_utc(end_utc)}, 7일 길이로 요청해야 한다"
                )

            raw_path_str: str | None = None
            if raw_dir is not None:
                raw_path_str = str(save_raw_payload(raw_dir, mode, start_utc, end_utc, payload))

            upserted = upsert_gdelt_rows(conn, mode, rows)
            conn.execute(
                """
                INSERT INTO gdelt_chunks (
                    query, mode, start_utc, end_utc, date_resolution, row_count, raw_path, fetched_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(query, mode, start_utc, end_utc) DO UPDATE SET
                    date_resolution = excluded.date_resolution,
                    row_count = excluded.row_count,
                    raw_path = excluded.raw_path,
                    fetched_at = CURRENT_TIMESTAMP
                """,
                (query, mode, iso_utc(start_utc), iso_utc(end_utc), resolution, upserted, raw_path_str),
            )
            conn.commit()
            summary[mode] = {
                "skipped": False,
                "date_resolution": resolution,
                "row_count": upserted,
                "raw_path": raw_path_str,
            }
    finally:
        if owns_client:
            http_client.close()

    return summary


def collect_for_trade_date(
    conn: sqlite3.Connection,
    trade_date: str | date,
    cfg: dict[str, Any],
    *,
    enforce_deadline: bool = True,
    client: httpx.Client | None = None,
    rate_limiter: RateLimiter | None = None,
    max_retries: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Collect the configured live GDELT source for the given trade date."""
    end_utc = cutoff_utc_for_trade_date(trade_date, int(cfg.get("gdelt_end_offset_hours", 1)))
    deadline_utc = (
        deadline_utc_for_trade_date(trade_date, str(cfg.get("gdelt_deadline", "08:00")))
        if enforce_deadline
        else None
    )
    source = cfg.get("gdelt_history_source", "doc")
    if source not in HISTORY_SOURCES:
        raise ValueError(f"지원하지 않는 GDELT 수집원: {source}")
    if source == "gkg":
        start_utc, end_utc = _gkg_trade_bounds(trade_date, trade_date, cfg)
        result = collect_gkg_window(conn, start_utc, end_utc, cfg, deadline=deadline_utc, require_complete=True)
        return {"gkg": result}

    chunk_days = int(cfg.get("gdelt_chunk_days", 7))
    start_utc = end_utc - timedelta(days=chunk_days)
    limiter = rate_limiter or RateLimiter(float(cfg.get("gdelt_min_interval_sec", 60)))
    return collect_window(
        conn,
        start_utc,
        end_utc,
        query=str(cfg.get("gdelt_query", '"samsung electronics"')),
        raw_dir=cfg.get("raw_dir"),
        skip_existing=False,
        client=client,
        rate_limiter=limiter,
        deadline_utc=deadline_utc,
        max_retries=max_retries,
    )


def generate_backfill_chunks(
    start_date: str | date,
    end_date: str | date,
    *,
    chunk_days: int = 7,
    end_offset_hours: int = 1,
) -> list[tuple[datetime, datetime]]:
    """`start_date`부터 `end_date`까지의 7일 청크 `(start_utc, end_utc)` 목록을 만든다.

    청크 경계를 `E(d)` (= 전날 22:00 UTC)에 맞춰 라이브와 동일한 시간 격자를 유지한다.
    모든 청크는 `chunk_days` 길이이며, 남는 기간의 마지막 청크는 앞 청크와 겹치게 시작한다.
    """
    d_start = parse_date(start_date)
    d_end = parse_date(end_date)
    if d_end < d_start:
        return []

    cursor = cutoff_utc_for_trade_date(d_start, end_offset_hours) - timedelta(days=1)
    final_end = cutoff_utc_for_trade_date(d_end, end_offset_hours)

    chunks: list[tuple[datetime, datetime]] = []
    step = timedelta(days=chunk_days)
    while cursor < final_end:
        nxt = min(cursor + step, final_end)
        # 마지막 청크도 7일 길이로 맞춘다 (짧은 요청은 15분 해상도로 응답됨). 겹치는 시간은 업서트로 덮어쓴다.
        chunks.append((nxt - step, nxt))
        cursor = nxt
    return chunks


def backfill_gdelt(
    conn: sqlite3.Connection,
    start_date: str | date,
    end_date: str | date,
    cfg: dict[str, Any],
    *,
    max_chunks: int | None = None,
    min_interval_sec: float | None = None,
    max_retries: int | None = 10,
    reverse: bool | None = None,
) -> dict[str, int]:
    """7일 청크로 이어받기 백필한다. 기본 순서는 최신에서 과거 방향이다."""
    chunk_days = int(cfg.get("gdelt_chunk_days", 7))
    end_offset = int(cfg.get("gdelt_end_offset_hours", 1))
    query = str(cfg.get("gdelt_query", '"samsung electronics"'))
    interval = float(min_interval_sec if min_interval_sec is not None else cfg.get("gdelt_min_interval_sec", 60))

    chunks = generate_backfill_chunks(
        start_date,
        end_date,
        chunk_days=chunk_days,
        end_offset_hours=end_offset,
    )
    if reverse is None:
        reverse = cfg.get("gdelt_backfill_reverse", True)
    if reverse:
        chunks.reverse()
    limiter = RateLimiter(interval)
    stats = {"total_chunks": len(chunks), "fetched_requests": 0, "skipped_requests": 0}

    processed_chunks = 0
    with httpx.Client(headers={"User-Agent": "alt-hedge-gdelt/1.0"}) as client:
        for idx, (c_start, c_end) in enumerate(chunks, start=1):
            if max_chunks is not None and processed_chunks >= max_chunks:
                break

            both_done = all(is_chunk_fetched(conn, query, m, c_start, c_end) for m in MODES)
            if both_done:
                stats["skipped_requests"] += len(MODES)
                continue

            logger.info(
                "백필 청크 %d/%d: %s ~ %s",
                idx,
                len(chunks),
                iso_utc(c_start),
                iso_utc(c_end),
            )
            res = collect_window(
                conn,
                c_start,
                c_end,
                query=query,
                raw_dir=cfg.get("raw_dir"),
                skip_existing=True,
                client=client,
                rate_limiter=limiter,
                max_retries=max_retries,
            )
            for m_res in res.values():
                if m_res.get("skipped"):
                    stats["skipped_requests"] += 1
                else:
                    stats["fetched_requests"] += 1
            processed_chunks += 1

    return stats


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
    "date", "cnt", "nrm", "tone", "lvr", "hours_present", "status", "p_T", "p_V", "h_gdelt",
]


def _parse_iso_utc(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def load_fetched_coverage(conn: sqlite3.Connection) -> dict[str, list[tuple[datetime, datetime]]]:
    """`gdelt_chunks`의 성공 수집 기록을 mode별로 병합한 `[start, end)` 구간 목록으로 반환한다."""
    coverage: dict[str, list[tuple[datetime, datetime]]] = {}
    for mode in MODES:
        spans = sorted(
            (_parse_iso_utc(r[0]), _parse_iso_utc(r[1]))
            for r in conn.execute(
                "SELECT start_utc, end_utc FROM gdelt_chunks WHERE mode = ?", (mode,)
            ).fetchall()
        )
        merged: list[tuple[datetime, datetime]] = []
        for s, e in spans:
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        coverage[mode] = merged
    return coverage


def is_interval_covered(
    coverage: dict[str, list[tuple[datetime, datetime]]],
    start_utc: datetime,
    end_utc: datetime,
) -> bool:
    """`[start_utc, end_utc)`의 모든 시간이 두 mode 모두의 성공 수집 구간에 포함되는지 확인한다.

    시간봉 h는 `[h, h+1h)`를 뜻하므로 요청 `[S, E]`는 `S <= h`, `h + 1h <= E`인 봉만 덮는다.
    """
    for mode in MODES:
        if not any(s <= start_utc and end_utc <= e for s, e in coverage.get(mode, [])):
            return False
    return True


def compute_daily_gdelt_metrics(
    conn: sqlite3.Connection,
    start_date: str | date,
    end_date: str | date,
    *,
    end_offset_hours: int = 1,
    pct_window: int = 252,
    tone_threshold: float = 0.75,
    source: str = "doc",
) -> pd.DataFrame:
    """DB의 시간별 자료로 거래일별 원본 지표와 `p_T`, `p_V`, `h_gdelt`를 계산한다.

    구간 `I(T) = [E(T-1), E(T))`이다.
    GDELT 시간봉은 시작 시각 라벨이므로 `E(T)` 봉(`22:00~23:00 UTC`)은 컷오프 이후라 제외한다.
    반환 열은 `DAILY_METRIC_COLUMNS` 순서다.

    `status` 값:
    - `ok`: `I(T)`를 모두 수집했고 `cnt > 0`
    - `zero`: 전체가 덮였고 `cnt == 0` (tone 결측 → `p_T = 0.5`)
    - `missing`: DOC는 청크 수집 기록이 부족하고, GKG는 전체 기사 수가 없는 시간봉이 있음.
      `cnt`, `nrm`, `tone`, `lvr`는 NaN이라 백분위 이력에서 빠지고 `h_gdelt = 0`이다 (§5 GDELT 미수집).
      `p_T`는 tone 결측 기본값 0.5, `p_V`는 NaN이다.

    `hours_present`는 구간 안에서 `norm`이 있는 시간 수이며 `missing`에도 실제 값을 남긴다.
    `ok`·`zero`라도 과거 유효 관측이 없으면 `p_V`, `h_gdelt`는 NaN일 수 있다.
    """
    if source not in HISTORY_SOURCES:
        raise ValueError(f"지원하지 않는 GDELT 수집원: {source}")
    sessions = get_krx_sessions(start_date, end_date)
    if not sessions:
        return pd.DataFrame(columns=DAILY_METRIC_COLUMNS)
    all_sessions = get_krx_sessions(sessions[0] - timedelta(days=20), sessions[-1])
    prev_of = dict(zip(all_sessions[1:], all_sessions[:-1]))

    if source == "gkg":
        hourly_query = """
            SELECT tone, count, norm, tone_count FROM gdelt_gkg_hourly
            WHERE ts_utc >= ? AND ts_utc < ? ORDER BY ts_utc
        """
        tone_count_field = "tone_count"
    else:
        hourly_query = """
            SELECT tone, count, norm FROM gdelt_hourly
            WHERE ts_utc >= ? AND ts_utc < ? ORDER BY ts_utc
        """
        tone_count_field = "count"
    coverage = load_fetched_coverage(conn) if source == "doc" else None
    records: list[dict[str, Any]] = []
    for t_date in sessions:
        prev_date = prev_of[t_date]
        e_prev_dt = cutoff_utc_for_trade_date(prev_date, end_offset_hours)
        e_curr_dt = cutoff_utc_for_trade_date(t_date, end_offset_hours)

        rows = conn.execute(hourly_query, (iso_utc(e_prev_dt), iso_utc(e_curr_dt))).fetchall()
        m = aggregate_interval_metrics(rows, tone_count_field=tone_count_field)
        if coverage is None:
            covered = m["hours_present"] == (e_curr_dt - e_prev_dt) // timedelta(hours=1)
        else:
            covered = is_interval_covered(coverage, e_prev_dt, e_curr_dt)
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

    p_probe = sub.add_parser("probe", help="최근 7일 GDELT 1회 호출 및 정상 응답 확인 (§11)")
    p_probe.add_argument("--date", default=None, help="기준 거래일 YYYY-MM-DD (기본: 오늘)")
    p_probe.add_argument("--interval", type=float, default=None, help="요청 간 최소 간격(초)")
    p_probe.add_argument("--max-retries", type=int, default=2, help="최대 재시도 횟수")

    p_daily = sub.add_parser("daily", help="라이브 거래일 T 수집 (08:00 마감 적용)")
    p_daily.add_argument("--date", required=True, help="거래일 YYYY-MM-DD")
    p_daily.add_argument("--no-deadline", action="store_true", help="08:00 마감 미적용")

    p_backfill = sub.add_parser("backfill", help="2021-12-01부터 7일 청크 이어받기 백필")
    p_backfill.add_argument("--start", default=None, help="시작일 YYYY-MM-DD (기본 config 값)")
    p_backfill.add_argument("--end", default=None, help="종료일 YYYY-MM-DD (기본 오늘)")
    p_backfill.add_argument("--max-chunks", type=int, default=None, help="이번 실행에서 처리할 최대 청크 수")
    p_backfill.add_argument("--interval", type=float, default=None, help="요청 간 최소 간격(초)")
    p_backfill.add_argument("--no-reverse", dest="reverse", action="store_false", default=None, help="과거부터 최신 순서로 백필")

    p_import = sub.add_parser("import-gkg", help="BigQuery GKG 시간봉 CSV 적재")
    p_import.add_argument("csv", help="gkg_hourly.sql의 CSV 결과 경로")

    p_metrics = sub.add_parser("metrics", help="DB의 DOC 또는 GKG 시간봉으로 거래일별 헤지 신호 계산")
    p_metrics.add_argument("--start", required=True, help="시작 거래일 YYYY-MM-DD")
    p_metrics.add_argument("--end", required=True, help="종료 거래일 YYYY-MM-DD")
    p_metrics.add_argument("--source", choices=HISTORY_SOURCES)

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
        if args.cmd == "probe":
            target_date = args.date or datetime.now(KST).date().isoformat()
            interval = args.interval if args.interval is not None else float(cfg.get("gdelt_min_interval_sec", 60))
            res = collect_for_trade_date(
                conn,
                target_date,
                {**cfg, "gdelt_history_source": "doc"},
                enforce_deadline=False,
                rate_limiter=RateLimiter(interval),
                max_retries=args.max_retries,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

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
            if cfg.get("gdelt_history_source") == "gkg":
                res = backfill_gkg(conn, start, end, cfg, max_chunks=args.max_chunks, reverse=args.reverse)
            else:
                res = backfill_gdelt(conn, start, end, cfg, max_chunks=args.max_chunks,
                                     min_interval_sec=args.interval, reverse=args.reverse)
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
                source=args.source or cfg.get("gdelt_history_source", "doc"),
            )
            print(df.to_string(index=False))
            return 0
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
