"""Import the hourly CSV produced by the BigQuery GKG query."""

from __future__ import annotations

import csv
import math
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Mapping, NamedTuple

CSV_FIELDS = ("ts_utc", "count", "norm", "tone", "tone_count", "batches_present", "translated_count")
HOUR_FORMAT = "%Y-%m-%dT%H:00:00Z"


class HourlyRow(NamedTuple):
    ts_utc: str
    count: int | None
    norm: int | None
    tone: float | None
    tone_count: int
    batches_present: int
    translated_count: int


def validate_hourly_rows(rows: Iterable[Mapping]) -> list[HourlyRow]:
    """Validate an ordered, continuous hour grid shared by CSV and live GKG."""
    records = []
    previous_hour = None
    for index, row in enumerate(rows, start=1):
        try:
            if row.keys() != set(CSV_FIELDS):
                raise ValueError("시간봉 결과 열이 필요 열과 다릅니다.")
            ts = row["ts_utc"]
            hour = datetime.strptime(ts, HOUR_FORMAT)
            if ts != hour.strftime(HOUR_FORMAT):
                raise ValueError("시간은 YYYY-MM-DDTHH:00:00Z 형식이어야 합니다.")
            if previous_hour is not None and hour != previous_hour + timedelta(hours=1):
                raise ValueError("시간봉이 누락·중복됐거나 순서가 잘못됐습니다.")
            count = int(row["count"]) if row["count"] not in (None, "") else None
            norm = int(row["norm"]) if row["norm"] not in (None, "") else None
            tone = float(row["tone"]) if row["tone"] not in (None, "") else None
            tone_count = int(row["tone_count"])
            batches = int(row["batches_present"])
            translated = int(row["translated_count"])
            if norm is None:
                if count is not None or tone is not None or any((tone_count, batches, translated)):
                    raise ValueError("결측 시간봉에 기사 또는 톤 집계가 있습니다.")
            elif not (
                norm > 0 and count is not None and 0 <= tone_count <= count <= norm
                and 1 <= batches <= norm and 0 <= translated <= norm
                and ((tone_count == 0 and tone is None) or (
                    tone_count > 0 and tone is not None and math.isfinite(tone)
                ))
            ):
                raise ValueError("기사 수, 톤 또는 배치 집계가 유효하지 않습니다.")
        except (TypeError, ValueError) as error:
            raise ValueError(f"GKG 시간봉 {index}행: {error}") from error
        records.append(HourlyRow(ts, count, norm, tone, tone_count, batches, translated))
        previous_hour = hour
    if not records:
        raise ValueError("GKG 결과에 시간봉이 없습니다.")
    return records


def upsert_hourly_rows(
    conn: sqlite3.Connection, records: list[HourlyRow], *, preserve_coverage: bool = False
) -> None:
    conn.executemany(
        """
        INSERT INTO gdelt_gkg_hourly (ts_utc, count, norm, tone, tone_count, batches_present, translated_count)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(ts_utc) DO UPDATE SET
            count = excluded.count, norm = excluded.norm, tone = excluded.tone,
            tone_count = excluded.tone_count, batches_present = excluded.batches_present,
            translated_count = excluded.translated_count
        WHERE ? = 0 OR excluded.batches_present >= gdelt_gkg_hourly.batches_present
        """,
        ((*row, preserve_coverage) for row in records),
    )


def import_hourly_csv(conn: sqlite3.Connection, path: str | Path) -> dict[str, int]:
    """Upsert a continuous CSV hour grid, including explicit missing hours."""
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(CSV_FIELDS):
            raise ValueError(f"GKG CSV 열 순서: {', '.join(CSV_FIELDS)}")
        records = validate_hourly_rows(reader)
    with conn:
        upsert_hourly_rows(conn, records)
    return {
        "hours": len(records),
        "missing_hours": sum(row.norm is None for row in records),
        "partial_hours": sum(0 < row.batches_present < 4 for row in records),
        "translated_articles": sum(row.translated_count for row in records),
    }
