"""Query the same GKG hour grid for the morning job and for catch-up."""

from __future__ import annotations

import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from alt_hedge.collect.gkg import HOUR_FORMAT, upsert_hourly_rows, validate_hourly_rows

UTC = timezone.utc
HOUR = timedelta(hours=1)
QUERY_TIMEOUT_SEC = 90
MIN_RETRY_TIME_SEC = 15
SQL_PATH = Path(__file__).with_name("gkg_hourly.sql")
PARAMETER_MARKER = re.compile(r"TIMESTAMP\('[^']+'\) /\*:([a-z_]+)\*/")


class GkgQueryError(RuntimeError):
    """The GKG query did not supply a usable interval."""


class GkgRetryableError(GkgQueryError):
    """The query may succeed before the decision deadline."""


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _query_hourly(
    project: str, start: datetime, end: datetime, max_bytes: int, timeout: float
) -> tuple[str, list[dict[str, Any]]]:
    try:
        from google.api_core import exceptions
        from google.cloud import bigquery
        from requests.exceptions import ConnectionError as RequestConnectionError, Timeout as RequestTimeout
    except ImportError as error:
        raise GkgQueryError("google-cloud-bigquery를 설치하세요 (alt_hedge/requirements.txt).") from error

    # Include the UTC date after the final batch day for late partition loads.
    parameters = {
        "start_utc": start,
        "end_utc": end,
        "partition_start": start.replace(hour=0),
        "partition_end": (end - HOUR).replace(hour=0) + timedelta(days=2),
    }
    sql = SQL_PATH.read_text(encoding="utf-8")
    markers = PARAMETER_MARKER.findall(sql)
    if len(markers) != len(parameters) or set(markers) != parameters.keys():
        raise GkgQueryError("GKG SQL의 시간 범위 표식을 확인하세요.")
    sql = PARAMETER_MARKER.sub(r"@\1", sql)
    job_config = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter(key, "TIMESTAMP", value) for key, value in parameters.items()],
        maximum_bytes_billed=max_bytes,
        job_timeout_ms=int(timeout * 1000),
        use_query_cache=False,
    )
    with bigquery.Client(project=project) as client:
        started = time.monotonic()
        job = None
        try:
            job = client.query(sql, job_config=job_config, timeout=timeout, retry=None, job_retry=None)
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError
            rows = job.result(timeout=remaining, retry=None, job_retry=None)
            return job.job_id, [dict(row.items()) for row in rows]
        except (TimeoutError, RequestTimeout, RequestConnectionError, exceptions.DeadlineExceeded,
                exceptions.ServiceUnavailable, exceptions.InternalServerError, exceptions.TooManyRequests) as error:
            job_id = job.job_id if job is not None else "pending"
            if job is not None:
                try:
                    job.cancel(retry=None, timeout=1)
                except (TimeoutError, RequestTimeout, RequestConnectionError, exceptions.GoogleAPICallError):
                    pass
            raise GkgRetryableError(f"GKG job_id={job_id}: {type(error).__name__}") from error


def collect_gkg_window(
    conn: sqlite3.Connection,
    start: datetime,
    end: datetime,
    cfg: dict[str, Any],
    *,
    deadline: datetime | None = None,
    require_complete: bool = False,
) -> dict[str, Any]:
    """Upsert GKG only after verifying its range and, for live jobs, timely coverage."""
    if start >= end or any(ts.utcoffset() != timedelta(0) or ts.minute or ts.second or ts.microsecond
                           for ts in (start, end)):
        raise ValueError("GKG 수집 범위는 시작보다 끝이 늦은 UTC 정각이어야 합니다.")
    project = (os.environ.get("GDELT_BIGQUERY_PROJECT") or cfg.get("gdelt_bigquery_project") or "").strip()
    if not project:
        raise GkgQueryError("GDELT_BIGQUERY_PROJECT에 BigQuery 프로젝트 ID를 지정하세요.")
    max_bytes = int(cfg.get("gdelt_bigquery_max_bytes_billed", 1_073_741_824))
    attempts = int(cfg.get("gdelt_bigquery_max_attempts", 3))
    delay = int(cfg.get("gdelt_bigquery_retry_seconds", 900))
    if min(max_bytes, attempts, delay) <= 0:
        raise ValueError("GKG 스캔 상한과 재시도 설정은 양수여야 합니다.")
    expected_hours = (end - start) // HOUR
    if deadline is None:
        delay = min(delay, 5)
    if deadline and _now_utc() < end:
        raise GkgQueryError("GKG 집계 컷오프가 아직 지나지 않았습니다.")

    for attempt in range(attempts):
        timeout = min(QUERY_TIMEOUT_SEC, (deadline - _now_utc()).total_seconds()) if deadline else QUERY_TIMEOUT_SEC
        if timeout < 1:
            raise GkgQueryError("GKG 수집 마감이 지났습니다.")
        try:
            job_id, rows = _query_hourly(project, start, end, max_bytes, timeout)
            records = validate_hourly_rows(rows)
            if (len(records) != expected_hours or records[0].ts_utc != start.strftime(HOUR_FORMAT)
                    or records[-1].ts_utc != (end - HOUR).strftime(HOUR_FORMAT)):
                raise GkgQueryError(f"GKG job_id={job_id}: 요청한 전체 UTC 시간 범위와 다릅니다.")
            missing = sum(row.norm is None for row in records)
            last_batches = records[-1].batches_present
            if deadline and _now_utc() >= deadline:
                raise GkgQueryError(f"GKG job_id={job_id}: 수집 마감 이후에 도착했습니다.")
            if (deadline is not None or require_complete) and (missing or last_batches < 4):
                raise GkgRetryableError(f"GKG job_id={job_id}: missing_hours={missing} last_batches={last_batches}")
            with conn:
                upsert_hourly_rows(conn, records, preserve_coverage=True)
                received_at = _now_utc()
                if deadline and received_at >= deadline:
                    raise GkgQueryError(f"GKG job_id={job_id}: 마감 안에 적재하지 못했습니다.")
            return {"job_id": job_id, "row_count": len(records), "missing_hours": missing,
                    "last_batches": last_batches, "received_at": received_at.isoformat()}
        except GkgRetryableError:
            if attempt + 1 == attempts or (
                deadline and _now_utc() + timedelta(seconds=delay + MIN_RETRY_TIME_SEC) >= deadline
            ):
                raise
            time.sleep(delay)
    raise AssertionError("GKG 조회 시도 횟수 오류")
