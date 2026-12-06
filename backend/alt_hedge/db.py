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
    h_mkt REAL,
    p_T REAL,
    p_V REAL,
    h_gdelt REAL,
    h_cb REAL,
    cb_doc_date TEXT,
    cb_age INTEGER,
    h_alt REAL,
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


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def has_intraday_columns(conn: sqlite3.Connection) -> bool:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(signals_daily)")}
    return {"N_base", "N_intraday"} <= columns


def init_db(db_path: str | Path) -> sqlite3.Connection:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        if not has_intraday_columns(conn):
            # CLI와 서버가 동시에 구 DB를 열어도 한 번만 열을 추가한다.
            conn.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(signals_daily)")}
            for name in ("N_base", "N_intraday"):
                if name not in columns:
                    conn.execute(f"ALTER TABLE signals_daily ADD COLUMN {name} INTEGER")
        conn.commit()
    except Exception:
        conn.close()
        raise
    return conn
