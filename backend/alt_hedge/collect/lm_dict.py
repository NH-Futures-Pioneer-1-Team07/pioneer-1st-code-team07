"""Loughran-McDonald Master Dictionary 적재기 (§4).

- 입력: SRAF(sraf.nd.edu)에서 받은 Master Dictionary CSV
- 범주 열(`Negative`, `Uncertainty`) 값은 단어가 추가된 연도다.
  양수 연도만 포함하고 0(미포함)과 음수 연도(해당 버전에서 제거)는 제외한다.
- 단어는 소문자로 저장한다.
- 버전 문자열 하나는 파일 하나(sha256)에 대응한다. 같은 버전에 다른 파일을 적재하면 오류다.
- 같은 파일을 다시 적재하면 단어 목록을 다시 써서 같은 결과를 만든다(멱등).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
from pathlib import Path

from alt_hedge.config import load_config
from alt_hedge.db import init_db

CATEGORIES = ("Negative", "Uncertainty")


class LmDictError(RuntimeError):
    """LM 사전 적재 오류."""


def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _year_flag(raw: str | None) -> int:
    value = (raw or "").strip()
    if not value:
        return 0
    try:
        return int(float(value))
    except ValueError as exc:
        raise LmDictError(f"범주 열 값이 정수가 아님: {value!r}") from exc


def parse_master_dictionary(path: str | Path) -> dict[str, set[str]]:
    """CSV에서 범주별 단어 집합(소문자)을 읽는다. 양수 연도 플래그만 포함한다."""
    words: dict[str, set[str]] = {cat: set() for cat in CATEGORIES}
    with Path(path).open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        header = reader.fieldnames or []
        missing = [col for col in ("Word", *CATEGORIES) if col not in header]
        if missing:
            raise LmDictError(f"CSV에 필요한 열이 없음: {missing}")
        for row in reader:
            word = (row["Word"] or "").strip().lower()
            if not word:
                continue
            for cat in CATEGORIES:
                if _year_flag(row[cat]) > 0:
                    words[cat].add(word)
    return words


def load_dictionary(conn: sqlite3.Connection, path: str | Path, version: str) -> dict[str, int]:
    """사전 파일을 `lm_versions`·`lm_words`에 적재하고 범주별 단어 수를 반환한다."""
    path = Path(path)
    file_hash = file_sha256(path)
    existing = conn.execute(
        "SELECT file_hash FROM lm_versions WHERE version = ?", (version,)
    ).fetchone()
    if existing is not None and existing["file_hash"] != file_hash:
        raise LmDictError(
            f"버전 {version!r}은 다른 파일(sha256={existing['file_hash']})로 이미 적재됨"
        )

    words = parse_master_dictionary(path)
    rows = [(version, word, cat) for cat in CATEGORIES for word in sorted(words[cat])]
    with conn:
        conn.execute(
            """
            INSERT INTO lm_versions (version, source_file, file_hash)
            VALUES (?, ?, ?)
            ON CONFLICT(version) DO UPDATE SET source_file = excluded.source_file
            """,
            (version, path.name, file_hash),
        )
        conn.execute("DELETE FROM lm_words WHERE version = ?", (version,))
        conn.executemany(
            "INSERT INTO lm_words (version, word, category) VALUES (?, ?, ?)", rows
        )
    return version_counts(conn, version)


def version_counts(conn: sqlite3.Connection, version: str) -> dict[str, int]:
    """버전별 범주 단어 수와 합집합 크기를 반환한다."""
    counts = {cat: 0 for cat in CATEGORIES}
    for row in conn.execute(
        "SELECT category, COUNT(*) AS n FROM lm_words WHERE version = ? GROUP BY category",
        (version,),
    ):
        counts[row["category"]] = row["n"]
    union = conn.execute(
        "SELECT COUNT(DISTINCT word) FROM lm_words WHERE version = ?", (version,)
    ).fetchone()[0]
    return {**counts, "union": union}


def load_vocab(conn: sqlite3.Connection, version: str) -> set[str]:
    """`Negative` ∪ `Uncertainty` 단어 집합(범주 중복 제거)을 반환한다."""
    vocab = {
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT word FROM lm_words WHERE version = ?", (version,)
        )
    }
    if not vocab:
        raise LmDictError(f"LM 사전 버전 {version!r}이 적재되지 않았음")
    return vocab


def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Loughran-McDonald 사전 적재기")
    parser.add_argument("--config", default=None, help="config.yaml 경로")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_load = sub.add_parser("load", help="Master Dictionary CSV를 DB에 적재")
    p_load.add_argument("--file", required=True, help="CSV 경로")
    p_load.add_argument("--version", required=True, help="lm_versions.version 값")

    p_show = sub.add_parser("show", help="버전별 단어 수 출력")
    p_show.add_argument("--version", required=True, help="lm_versions.version 값")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_cli().parse_args(argv)
    cfg = load_config(args.config)
    conn = init_db(cfg["db_path"])
    try:
        if args.cmd == "load":
            counts = load_dictionary(conn, args.file, args.version)
        else:
            row = conn.execute(
                "SELECT version, source_file, file_hash, loaded_at FROM lm_versions WHERE version = ?",
                (args.version,),
            ).fetchone()
            if row is None:
                raise LmDictError(f"LM 사전 버전 {args.version!r}이 없음")
            counts = {**dict(row), **version_counts(conn, args.version)}
        print(json.dumps({"version": args.version, **counts}, ensure_ascii=False, indent=2))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
