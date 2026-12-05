"""Git 스냅샷에서 전략의 원천 데이터만 로컬 SQLite로 적재한다."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from alt_hedge.collect.gdelt import cutoff_utc_for_trade_date
from alt_hedge.config import PACKAGE_DIR

GKG_SNAPSHOT = PACKAGE_DIR / "snapshots" / "gdelt_gkg_2021-12_2026-11.sqlite"
CORE_SNAPSHOT = PACKAGE_DIR / "snapshots" / "alt_hedge_core_2026-12-05.sqlite"


def seed_inputs(
    conn: sqlite3.Connection,
    *,
    version: str,
    end: str,
    end_offset_hours: int = 1,
    core_path: Path = CORE_SNAPSHOT,
    gkg_path: Path = GKG_SNAPSHOT,
) -> dict[str, int]:
    """트랜잭션이 없는 운영 DB에 읽기 전용 스냅샷의 원천 데이터만 적재한다."""
    cutoff = cutoff_utc_for_trade_date(end, end_offset_hours).strftime("%Y-%m-%dT%H:%M:%SZ")
    gkg_input = (
        "gdelt_gkg_hourly", "ts_utc, count, norm, tone, tone_count, batches_present, translated_count",
        "ts_utc < ?", (cutoff,),
    )
    core_inputs = (
        ("market_daily", "date, spot_open, spot_close", "date <= ?", (end,)),
        ("futures_daily", "date, fut_code, expiry, open, close, volume",
         "date <= ? AND (volume IS NULL OR volume > 0)", (end,)),
        ("lm_versions", "version, source_file, file_hash, loaded_at", "version = ?", (version,)),
        ("lm_words", "version, word, category", "version = ?", (version,)),
        ("fomc_docs", "doc_date, release_utc, url, text_hash, text, word_count", "doc_date <= ?", (end,)),
        ("fomc_lm_scores", "doc_date, version, lm_count, lm_rate, delta_lm",
         "version = ? AND doc_date <= ?", (version, end)),
    )
    inserted = {}
    with (
        closing(sqlite3.connect(core_path.resolve().as_uri() + "?mode=ro", uri=True)) as core,
        closing(sqlite3.connect(gkg_path.resolve().as_uri() + "?mode=ro", uri=True)) as gkg,
        conn,
    ):
        conn.execute("BEGIN IMMEDIATE")
        sql = "SELECT file_hash FROM lm_versions WHERE version = ?"
        source_version = core.execute(sql, (version,)).fetchone()
        current_version = conn.execute(sql, (version,)).fetchone()
        if not source_version or not source_version[0]:
            raise ValueError(f"스냅샷에 {version} 사전이 없습니다.")
        if current_version and current_version[0] != source_version[0]:
            raise ValueError(f"기존 {version} 사전과 스냅샷의 해시가 다릅니다.")

        # 성명서와 점수는 같은 원문 버전을 사용해야 한다.
        doc_hashes = dict(conn.execute("SELECT doc_date, text_hash FROM fomc_docs"))
        for doc_date, text_hash in core.execute(
            "SELECT doc_date, text_hash FROM fomc_docs WHERE doc_date <= ?", (end,)
        ):
            if doc_date in doc_hashes and doc_hashes[doc_date] != text_hash:
                raise ValueError(f"{doc_date} FOMC 기존 원문과 스냅샷의 해시가 다릅니다.")

        for source, inputs in ((core, core_inputs), (gkg, (gkg_input,))):
            for table, columns, where, params in inputs:
                select_sql = f"SELECT {columns} FROM {table}" + (f" WHERE {where}" if where else "")
                markers = ", ".join("?" for _ in columns.split(","))
                cursor = conn.executemany(
                    f"INSERT INTO {table} ({columns}) VALUES ({markers}) ON CONFLICT DO NOTHING",
                    source.execute(select_sql, params),
                )
                inserted[table] = cursor.rowcount
    return inserted
