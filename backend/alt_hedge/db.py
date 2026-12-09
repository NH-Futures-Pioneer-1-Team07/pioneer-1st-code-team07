"""SQLite 단일 파일 저장소 (§8)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS market_daily (
    date TEXT PRIMARY KEY,
    spot_open REAL,
    spot_close REAL
);

CREATE TABLE IF NOT EXISTS futures_daily (
    date TEXT NOT NULL,
    fut_code TEXT NOT NULL,
    expiry TEXT,
    open REAL,
    close REAL,
    volume REAL,
    PRIMARY KEY (date, fut_code)
);

-- 제거한 GDELT DOC API 수집 테이블
DROP TABLE IF EXISTS gdelt_hourly;
DROP TABLE IF EXISTS gdelt_chunks;

CREATE TABLE IF NOT EXISTS gdelt_gkg_hourly (
    ts_utc TEXT PRIMARY KEY,
    count INTEGER,
    norm INTEGER,
    tone REAL,
    tone_count INTEGER NOT NULL,
    batches_present INTEGER NOT NULL,
    translated_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS fomc_docs (
    doc_date TEXT PRIMARY KEY,
    release_utc TEXT,
    url TEXT,
    text_hash TEXT,
    text TEXT,
    word_count INTEGER
);

CREATE TABLE IF NOT EXISTS lm_versions (
    version TEXT PRIMARY KEY,
    source_file TEXT,
    file_hash TEXT,
    loaded_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS lm_words (
    version TEXT NOT NULL REFERENCES lm_versions(version),
    word TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('Negative', 'Uncertainty')),
    PRIMARY KEY (version, word, category)
);

CREATE TABLE IF NOT EXISTS fomc_lm_scores (
    doc_date TEXT NOT NULL REFERENCES fomc_docs(doc_date),
    version TEXT NOT NULL REFERENCES lm_versions(version),
    lm_count INTEGER,
    lm_rate REAL,
    delta_lm REAL,
    PRIMARY KEY (doc_date, version)
);

CREATE TABLE IF NOT EXISTS signals_daily (
    date TEXT PRIMARY KEY,
    sigma_prev REAL,
    sigma_target REAL,
    h_base REAL,
    p_T REAL,
    p_V REAL,
    h_news REAL,
    h_cb REAL,
    cb_doc_date TEXT,
    cb_age INTEGER,
    h_add REAL,
    h REAL,
    N_target INTEGER,
    N_base INTEGER,
    N_intraday INTEGER,
    flags TEXT
);

CREATE TABLE IF NOT EXISTS job_runs (
    trade_date TEXT NOT NULL,
    step TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'ok', 'failed', 'skipped')),
    started_at TEXT,
    finished_at TEXT,
    message TEXT,
    PRIMARY KEY (trade_date, step)
);

CREATE TABLE IF NOT EXISTS orders (
    date TEXT NOT NULL,
    seq INTEGER NOT NULL,
    fut_code TEXT,
    side TEXT,
    qty INTEGER,
    status TEXT,
    fill_price REAL,
    PRIMARY KEY (date, seq)
);
"""

_LEGACY_SIGNAL_COLUMNS = {
    "h_mkt": "h_base",
    "h_gdelt": "h_news",
    "h_alt": "h_add",
}
_INTRADAY_COLUMNS = ("N_base", "N_intraday")


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def _signal_columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(signals_daily)")}


def has_intraday_columns(conn: sqlite3.Connection) -> bool:
    return set(_INTRADAY_COLUMNS) <= _signal_columns(conn)


def has_current_signal_schema(conn: sqlite3.Connection) -> bool:
    columns = _signal_columns(conn)
    return (
        {*_LEGACY_SIGNAL_COLUMNS.values(), *_INTRADAY_COLUMNS} <= columns
        and columns.isdisjoint(_LEGACY_SIGNAL_COLUMNS)
    )


def _migrate_signals(conn: sqlite3.Connection) -> None:
    # 스키마 확인과 변경을 한 트랜잭션에 묶어 CLI와 API의 동시 초기화를 허용한다.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        columns = _signal_columns(conn)
        for name in _INTRADAY_COLUMNS:
            if name not in columns:
                conn.execute(f'ALTER TABLE signals_daily ADD COLUMN "{name}" INTEGER')

        rebuild_add = False
        for old, new in _LEGACY_SIGNAL_COLUMNS.items():
            if old not in columns:
                continue
            if new in columns:
                conn.execute(f'UPDATE signals_daily SET "{new}" = coalesce("{new}", "{old}")')
                conn.execute(f'ALTER TABLE signals_daily DROP COLUMN "{old}"')
            else:
                conn.execute(f'ALTER TABLE signals_daily RENAME COLUMN "{old}" TO "{new}"')
            rebuild_add |= new == "h_add"

        if rebuild_add:
            # 저장된 총 비율에서 장중 계약의 지분을 분리한다. 구 단일 포지션은 추가 비율이 없다.
            conn.execute("""
                UPDATE signals_daily
                SET h_add = CASE
                    WHEN N_intraday = 0 THEN 0.0
                    WHEN N_intraday > 0 THEN h * N_intraday / (N_base + N_intraday)
                END
                """)


def init_db(db_path: str | Path) -> sqlite3.Connection:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        if not has_current_signal_schema(conn):
            _migrate_signals(conn)
    except Exception:
        conn.close()
        raise
    return conn


def load_trade_signal(db_path: str | Path, trade_date: str) -> dict | None:
    """거래일의 기본·장중 추가 계약 수. 신호가 없거나 이전 스키마라 계약 수가 없으면 `None`."""
    conn = connect(db_path)
    try:
        if not has_intraday_columns(conn):
            return None
        row = conn.execute(
            "SELECT date, sigma_prev, sigma_target, h_base, p_T, p_V, h_news, h_add, h, N_base, N_intraday, flags "
            "FROM signals_daily WHERE date = ?",
            (trade_date,),
        ).fetchone()
    finally:
        conn.close()
    if row is None or row["N_base"] is None:
        return None
    return {**dict(row), "N_intraday": row["N_intraday"] or 0}


def load_recent_signals(db_path: str | Path, end_date: str, limit: int = 60) -> list[dict]:
    """`end_date`까지 저장된 최근 거래일 신호(날짜 오름차순). 비율 열이 없는 이전 스키마면 빈 목록."""
    conn = connect(db_path)
    try:
        if not has_intraday_columns(conn):
            return []
        rows = conn.execute(
            "SELECT date, h_base, h_news, h, N_base, N_intraday FROM signals_daily WHERE date <= ? ORDER BY date DESC LIMIT ?",
            (end_date, limit),
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in reversed(rows)]


def load_job_runs(db_path: str | Path, trade_date: str) -> list[dict]:
    """거래일의 일별 작업 상태(`step`, `status`, `message`). 기록이 없으면 빈 목록."""
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT step, status, message FROM job_runs WHERE trade_date = ? ORDER BY step", (trade_date,)
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]
