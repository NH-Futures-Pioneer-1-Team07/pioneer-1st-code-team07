"""Fed FOMC 통화정책 성명서 수집기와 LM 점수 계산 (§4).

수집 대상
- FOMC 일정 페이지(현재 `fomccalendars.htm`, 과거 `fomchistoricalYYYY.htm`)에서
  "Statement" 라벨이 붙은 보도자료 HTML(`/newsevents/pressreleases/monetaryYYYYMMDD?.htm`)만 고른다.
- 임시회의·notation vote라도 "Statement" 링크가 있으면 포함한다.
- Implementation Note(`...a1.htm`), 의사록, 장기목표 성명·대차대조표 원칙 등 별도 보도자료는 제외한다.
- `doc_date`는 URL의 YYYYMMDD(발표일, 미 동부 기준)다.

본문 범위
- 기사 본문 영역의 정책 `<p>` 문단을 순서대로 이어 붙인다. 위원 이름과 표결 결과 문단은 제외한다.
- 제외: 페이지 머리글(날짜·제목·발표 시각·공유 메뉴), Implementation Note 링크 문단과 그 이후,
  "For media inquiries" 문단과 그 이후, "Attachment" 문단, 바닥글.

발표 시각
- 페이지의 "For release at H:MM a.m./p.m." 값을 쓰고, 없으면 14:00으로 본다.
- 미 동부 현지 시각을 `America/New_York`(서머타임 반영)으로 UTC 변환한다.

점수
- `lm_rate = lm_count / word_count`이고 토큰은 `signals.score_lm_document`와 같은 정규식으로 센다.
- `delta_lm = max(0, lm_rate - 직전 문서 lm_rate)`이며 같은 버전 안에서 계산하고 첫 문서는 NULL이다.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from alt_hedge.collect.lm_dict import load_vocab
from alt_hedge.config import load_config
from alt_hedge.db import init_db

logger = logging.getLogger(__name__)

BASE_URL = "https://www.federalreserve.gov"
CALENDAR_URL = f"{BASE_URL}/monetarypolicy/fomccalendars.htm"
HISTORICAL_URL_TMPL = BASE_URL + "/monetarypolicy/fomchistorical{year}.htm"
USER_AGENT = "alt-hedge-fomc/1.0"
MIN_INTERVAL_SEC = 1.0
DEFAULT_RELEASE_HHMM = (14, 0)

ET = ZoneInfo("America/New_York")
UTC = timezone.utc

TOKEN_RE = re.compile(r"[a-zA-Z]+")
STATEMENT_PATH_RE = re.compile(r"^/newsevents/pressreleases/monetary(\d{8})[a-z]\.htm$")
YEAR_HEADING_RE = re.compile(r"\b(\d{4}) FOMC Meetings\b")
RELEASE_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})\s*([ap])\.?\s*m\.?", re.IGNORECASE)
STOP_PARAGRAPH_RE = re.compile(r"^(implementation note|for media inquiries)", re.IGNORECASE)
SKIP_PARAGRAPH_RE = re.compile(r"^attachments?\b", re.IGNORECASE)
# 표결 문단은 정책 내용이 아니라 위원 명단·표결 결과라서 채점 본문에서 뺀다.
VOTE_PARAGRAPH_RE = re.compile(
    r"^(voting (for|against)\b|the federal open market committee approved the following statement\b)",
    re.IGNORECASE,
)

FetchFn = Callable[..., str]  # fetch(url, use_cache=bool) -> html


class FomcError(RuntimeError):
    """FOMC 수집 오류."""


@dataclass(frozen=True)
class FomcDoc:
    doc_date: str
    release_utc: str
    url: str
    text: str
    text_hash: str
    word_count: int


# ---------------------------------------------------------------------------
# 순수 함수 (HTML 파싱·토큰화)
# ---------------------------------------------------------------------------


def tokenize(text: str) -> list[str]:
    """`signals.score_lm_document`와 같은 규칙으로 소문자 영문 토큰을 만든다."""
    return TOKEN_RE.findall(text.lower())


def parse_calendar(html: str) -> list[tuple[str, str]]:
    """일정 페이지에서 (doc_date, 절대 URL) 성명서 목록을 반환한다.

    현재 일정 페이지는 "Statement:" 라벨 열의 "HTML" 링크, 과거 페이지는 텍스트가 "Statement"인 링크를 쓴다.
    """
    soup = BeautifulSoup(html, "html.parser")
    found: dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        path = urlparse(urljoin(BASE_URL, a["href"])).path
        m = STATEMENT_PATH_RE.match(path)
        if not m:
            continue
        label = a.get_text(" ", strip=True)
        is_statement = label == "Statement"
        if not is_statement and label == "HTML":
            strong = a.parent.find("strong") if a.parent else None
            is_statement = bool(strong and strong.get_text(strip=True).rstrip(":") == "Statement")
        if not is_statement:
            continue
        d = m.group(1)
        doc_date = f"{d[:4]}-{d[4:6]}-{d[6:]}"
        found.setdefault(doc_date, BASE_URL + path)
    return sorted(found.items())


def calendar_years(html: str) -> set[int]:
    """현재 일정 페이지에 실린 연도(패널 제목 "YYYY FOMC Meetings")를 반환한다."""
    return {int(y) for y in YEAR_HEADING_RE.findall(BeautifulSoup(html, "html.parser").get_text(" "))}


def _article_body(soup: BeautifulSoup):
    article = soup.find(id="article")
    if article is None:
        raise FomcError("기사 영역(#article)을 찾지 못함")
    for div in article.find_all("div", recursive=False):
        classes = div.get("class") or []
        if "heading" in classes:
            continue
        if div.find("p"):
            return article, div
    raise FomcError("기사 본문 문단을 찾지 못함")


def extract_statement(html: str) -> tuple[str, tuple[int, int] | None]:
    """성명서 본문 텍스트와 페이지에 적힌 발표 시각(시, 분; 없으면 None)을 반환한다."""
    soup = BeautifulSoup(html, "html.parser")
    article, body = _article_body(soup)

    release_hm: tuple[int, int] | None = None
    rt = article.find(class_="releaseTime")
    if rt is not None:
        m = RELEASE_TIME_RE.search(rt.get_text(" ", strip=True))
        if m:
            hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "p" else 0)
            release_hm = (hour, int(m.group(2)))

    paragraphs: list[str] = []
    for p in body.find_all("p"):
        text = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
        if not text:
            continue
        links_to_note = any(
            re.search(r"monetary\d{8}[a-z]\d+\.htm", a.get("href", "")) for a in p.find_all("a", href=True)
        )
        if STOP_PARAGRAPH_RE.match(text) or links_to_note:
            break
        if SKIP_PARAGRAPH_RE.match(text) or VOTE_PARAGRAPH_RE.match(text):
            continue
        paragraphs.append(text)
    if not paragraphs:
        raise FomcError("성명서 본문이 비어 있음")
    return "\n\n".join(paragraphs), release_hm


def release_utc_for(doc_date: str, release_hm: tuple[int, int] | None = None) -> str:
    """발표일·동부 시각을 UTC ISO 문자열(`YYYY-MM-DDTHH:MM:SSZ`)로 바꾼다."""
    hour, minute = release_hm or DEFAULT_RELEASE_HHMM
    d = date.fromisoformat(doc_date)
    local = datetime(d.year, d.month, d.day, hour, minute, tzinfo=ET)
    return local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_doc(doc_date: str, url: str, html: str) -> FomcDoc:
    text, release_hm = extract_statement(html)
    return FomcDoc(
        doc_date=doc_date,
        release_utc=release_utc_for(doc_date, release_hm),
        url=url,
        text=text,
        text_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        word_count=len(tokenize(text)),
    )


# ---------------------------------------------------------------------------
# 네트워크 (예의 있는 요청 + 원본 캐시)
# ---------------------------------------------------------------------------


class PoliteFetcher:
    """요청 간 최소 간격을 지키고 원본 HTML을 캐시하는 GET 함수."""

    def __init__(
        self,
        cache_dir: str | Path | None,
        min_interval_sec: float = MIN_INTERVAL_SEC,
        client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.min_interval_sec = min_interval_sec
        self._client = client
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._last: float | None = None
        self.requests = 0

    def _cache_path(self, url: str) -> Path | None:
        if self.cache_dir is None:
            return None
        name = Path(urlparse(url).path).name or "index.htm"
        return self.cache_dir / name

    def __call__(self, url: str, use_cache: bool = True) -> str:
        cache_path = self._cache_path(url)
        if use_cache and cache_path is not None and cache_path.exists():
            return cache_path.read_text(encoding="utf-8")
        if self._last is not None:
            remaining = self.min_interval_sec - (self._monotonic() - self._last)
            if remaining > 0:
                self._sleep(remaining)
        if self._client is None:
            self._client = httpx.Client(
                headers={"User-Agent": USER_AGENT}, timeout=30.0, follow_redirects=True
            )
        try:
            resp = self._client.get(url)
        finally:
            self._last = self._monotonic()
            self.requests += 1
        resp.raise_for_status()
        html = resp.text
        if cache_path is not None:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(html, encoding="utf-8")
        return html


def list_statements(fetch: FetchFn, start: str, end: str) -> list[tuple[str, str]]:
    """[start, end] 범위의 성명서 (doc_date, url) 목록을 일정 페이지에서 모은다.

    현재 일정 페이지는 매번 새로 받고, 현재 페이지에 없는 연도만 과거 페이지를 받는다.
    """
    current_html = fetch(CALENDAR_URL, use_cache=False)
    found = dict(parse_calendar(current_html))
    on_current = calendar_years(current_html)
    for year in range(int(start[:4]), int(end[:4]) + 1):
        if year in on_current:
            continue
        html = fetch(HISTORICAL_URL_TMPL.format(year=year), use_cache=True)
        for doc_date, url in parse_calendar(html):
            found.setdefault(doc_date, url)
    return sorted((d, u) for d, u in found.items() if start <= d <= end)


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------


def upsert_doc(conn: sqlite3.Connection, doc: FomcDoc) -> None:
    with conn:
        conn.execute(
            """
            INSERT INTO fomc_docs (doc_date, release_utc, url, text_hash, text, word_count)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_date) DO UPDATE SET
                release_utc = excluded.release_utc,
                url = excluded.url,
                text_hash = excluded.text_hash,
                text = excluded.text,
                word_count = excluded.word_count
            """,
            (doc.doc_date, doc.release_utc, doc.url, doc.text_hash, doc.text, doc.word_count),
        )


def collect_statements(
    conn: sqlite3.Connection,
    start: str,
    end: str,
    fetch: FetchFn,
    refresh: bool = False,
) -> dict[str, object]:
    """[start, end] 성명서를 받아 `fomc_docs`에 저장한다. 이미 있는 문서는 refresh가 아니면 건너뛴다."""
    items = list_statements(fetch, start, end)
    existing = {row[0] for row in conn.execute("SELECT doc_date FROM fomc_docs")}
    stored: list[str] = []
    for doc_date, url in items:
        if doc_date in existing and not refresh:
            continue
        html = fetch(url, use_cache=True)
        doc = build_doc(doc_date, url, html)
        upsert_doc(conn, doc)
        stored.append(doc_date)
        logger.info("FOMC %s 저장 (%d words)", doc_date, doc.word_count)
    return {"listed": len(items), "stored": stored, "skipped": len(items) - len(stored)}


def score_docs(conn: sqlite3.Connection, version: str) -> list[dict[str, object]]:
    """모든 `fomc_docs`를 LM 버전으로 채점해 `fomc_lm_scores`에 다시 쓴다."""
    vocab = load_vocab(conn, version)
    docs = conn.execute(
        "SELECT doc_date, text FROM fomc_docs ORDER BY doc_date ASC"
    ).fetchall()
    results: list[dict[str, object]] = []
    prev_rate: float | None = None
    for row in docs:
        tokens = tokenize(row["text"] or "")
        lm_count = sum(token in vocab for token in tokens)
        lm_rate = lm_count / len(tokens) if tokens else 0.0
        delta = None if prev_rate is None else max(0.0, lm_rate - prev_rate)
        results.append(
            {"doc_date": row["doc_date"], "lm_count": lm_count, "lm_rate": lm_rate, "delta_lm": delta}
        )
        prev_rate = lm_rate
    with conn:
        conn.execute("DELETE FROM fomc_lm_scores WHERE version = ?", (version,))
        conn.executemany(
            """
            INSERT INTO fomc_lm_scores (doc_date, version, lm_count, lm_rate, delta_lm)
            VALUES (?, ?, ?, ?, ?)
            """,
            [(r["doc_date"], version, r["lm_count"], r["lm_rate"], r["delta_lm"]) for r in results],
        )
    return results


def _today_et() -> str:
    return datetime.now(ET).date().isoformat()


def _format_scores(rows: Iterable[dict[str, object]]) -> str:
    lines = ["doc_date     lm_count  lm_rate   delta_lm"]
    for r in rows:
        delta = "NULL" if r["delta_lm"] is None else f"{r['delta_lm']:.4f}"
        lines.append(f"{r['doc_date']}  {r['lm_count']:>8}  {r['lm_rate']:.4f}    {delta}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fed FOMC 성명서 수집·LM 채점")
    parser.add_argument("--config", default=None, help="config.yaml 경로")
    parser.add_argument("--verbose", action="store_true", help="상세 로그 출력")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_backfill = sub.add_parser("backfill", help="기간 내 성명서 수집")
    p_backfill.add_argument("--start", default=None, help="시작일 YYYY-MM-DD (기본 config fomc_start)")
    p_backfill.add_argument("--end", default=None, help="종료일 YYYY-MM-DD (기본 오늘, 미 동부)")
    p_backfill.add_argument("--refresh", action="store_true", help="이미 저장된 문서도 다시 추출")

    p_daily = sub.add_parser("daily", help="새 성명서 확인 후 수집·채점")
    p_daily.add_argument("--version", default=None, help="LM 버전 (기본 config lm_version)")

    p_score = sub.add_parser("score", help="저장된 성명서 전체 LM 채점")
    p_score.add_argument("--version", default=None, help="LM 버전 (기본 config lm_version)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_cli().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    cfg = load_config(args.config)
    raw_dir = Path(cfg.get("raw_dir") or Path(cfg["db_path"]).parent / "raw") / "fomc"
    conn = init_db(cfg["db_path"])
    try:
        if args.cmd == "backfill":
            start = args.start or str(cfg.get("fomc_start", "2021-12-01"))
            end = args.end or _today_et()
            res = collect_statements(conn, start, end, PoliteFetcher(raw_dir), refresh=args.refresh)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "daily":
            row = conn.execute("SELECT MAX(doc_date) FROM fomc_docs").fetchone()
            start = row[0] or str(cfg.get("fomc_start", "2021-12-01"))
            res = collect_statements(conn, start, _today_et(), PoliteFetcher(raw_dir))
            version = args.version or cfg.get("lm_version")
            if version:
                scores = score_docs(conn, version)
                res["version"] = version
                res["latest"] = scores[-1] if scores else None
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "score":
            version = args.version or cfg.get("lm_version")
            if not version:
                raise FomcError("--version 또는 config lm_version이 필요함")
            print(_format_scores(score_docs(conn, version)))
            return 0
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
