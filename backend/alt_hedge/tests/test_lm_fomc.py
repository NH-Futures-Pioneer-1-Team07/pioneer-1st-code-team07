"""LM 사전 적재기와 FOMC 성명서 수집·채점 단위 테스트 (네트워크 없음)."""

from __future__ import annotations

from pathlib import Path

import pytest

from alt_hedge.collect import fomc
from alt_hedge.collect.lm_dict import (
    LmDictError,
    load_dictionary,
    load_vocab,
    parse_master_dictionary,
    version_counts,
)
from alt_hedge.db import init_db
from alt_hedge.signals import score_lm_document

LM_CSV = """Word,Seq_num,Word Count,Negative,Positive,Uncertainty,Litigious,Source
ABANDON,1,10,2009,0,0,0,12of12inf
RISKS,2,10,0,0,2009,0,12of12inf
UNCERTAIN,3,10,2009,0,2011,0,12of12inf
DECLINED,4,10,2014,0,0,0,12of12inf
REMOVED,5,10,-2020,0,0,0,12of12inf
GOOD,6,10,0,2009,0,0,12of12inf
"""

CURRENT_CALENDAR = """
<html><body>
<div class="panel"><div class="panel-heading"><h4>2022 FOMC Meetings</h4></div>
 <div class="row fomc-meeting">
  <div class="fomc-meeting__month"><strong>January</strong></div>
  <div class="fomc-meeting__date">25-26</div>
  <div class="col"><strong>Statement:</strong><br/>
   <a href="/monetarypolicy/files/monetary20220126a1.pdf">PDF</a> |
   <a href="/newsevents/pressreleases/monetary20220126a.htm">HTML</a><br/>
   <a href="/newsevents/pressreleases/monetary20220126a1.htm">Implementation Note</a>
  </div>
  <div class="col"><a href="/newsevents/pressreleases/monetary20220126b.htm">Statement on Longer-Run Goals</a></div>
  <div class="col"><strong>Minutes:</strong><br/><a href="/monetarypolicy/fomcminutes20220126.htm">HTML</a></div>
 </div>
 <div class="row fomc-meeting">
  <div class="fomc-meeting__month"><strong>August</strong></div>
  <div class="fomc-meeting__date">22 (notation vote)</div>
  <div class="col"><a href="/newsevents/pressreleases/monetary20220822a.htm">Statement on Longer-Run Goals</a></div>
 </div>
</div>
<div class="panel"><div class="panel-heading"><h4>2027 FOMC Meetings</h4></div></div>
</body></html>
"""

HISTORICAL_2021 = """
<html><body>
<div class="panel"><h5 class="panel-heading">December 14-15 Meeting - 2021</h5>
 <p><a href="/newsevents/pressreleases/monetary20211215a.htm">Statement</a></p>
 <p><a href="/newsevents/pressreleases/monetary20211215a1.htm">Implementation Note</a></p>
</div>
<div class="panel"><h5 class="panel-heading">March 2 (unscheduled) Meeting - 2021</h5>
 <p><a href="/newsevents/pressreleases/monetary20210303a.htm">Statement</a> (Released March 3)</p>
</div>
<div class="panel"><h5 class="panel-heading">March 19 (notation vote) - 2021</h5>
 <p><a href="/newsevents/pressreleases/monetary20210319b.htm">Press Release</a></p>
</div>
</body></html>
"""


def statement_html(paragraphs: list[str], release: str = "For release at 2:00 p.m. EST") -> str:
    body = "\n".join(f"<p>{p}</p>" for p in paragraphs)
    return f"""
<html><body><div id="header">Board of Governors</div>
<div id="article">
 <div class="heading col-xs-12 col-sm-8 col-md-8">
  <p class="article__time">Date</p>
  <h3 class="title">Federal Reserve issues FOMC statement</h3>
  <p class="releaseTime">{release}</p>
  <ul><li><a href="#">Share</a></li></ul>
 </div>
 <div class="col-xs-12 col-sm-4 col-md-4 hidden-sm"></div>
 <div class="col-xs-12 col-sm-8 col-md-8">
  {body}
  <p>For media inquiries, please email someone or call 202-000-0000.</p>
  <p><a href="/newsevents/pressreleases/monetary20211215a1.htm">Implementation Note issued December 15, 2021</a></p>
 </div>
</div>
<footer><p>Uncertain risks footer text</p></footer>
</body></html>
"""


@pytest.fixture()
def lm_csv(tmp_path: Path) -> Path:
    path = tmp_path / "lm.csv"
    path.write_text(LM_CSV, encoding="utf-8")
    return path


@pytest.fixture()
def conn(tmp_path: Path):
    c = init_db(tmp_path / "t.db")
    yield c
    c.close()


# --- LM 사전 -----------------------------------------------------------------


def test_parse_master_dictionary_keeps_positive_years_only(lm_csv: Path) -> None:
    words = parse_master_dictionary(lm_csv)
    assert words["Negative"] == {"abandon", "uncertain", "declined"}
    assert words["Uncertainty"] == {"risks", "uncertain"}


def test_load_dictionary_idempotent_and_vocab_union(conn, lm_csv: Path) -> None:
    first = load_dictionary(conn, lm_csv, "LM_TEST")
    second = load_dictionary(conn, lm_csv, "LM_TEST")
    assert first == second == {"Negative": 3, "Uncertainty": 2, "union": 4}
    assert load_vocab(conn, "LM_TEST") == {"abandon", "uncertain", "declined", "risks"}
    assert version_counts(conn, "LM_TEST")["union"] == 4
    row = conn.execute("SELECT source_file, file_hash FROM lm_versions").fetchone()
    assert row["source_file"] == "lm.csv" and len(row["file_hash"]) == 64


def test_load_dictionary_rejects_other_file_for_same_version(conn, lm_csv: Path, tmp_path: Path) -> None:
    load_dictionary(conn, lm_csv, "LM_TEST")
    other = tmp_path / "other.csv"
    other.write_text(LM_CSV.replace("GOOD", "BETTER"), encoding="utf-8")
    with pytest.raises(LmDictError):
        load_dictionary(conn, other, "LM_TEST")


def test_load_vocab_missing_version_raises(conn) -> None:
    with pytest.raises(LmDictError):
        load_vocab(conn, "NOPE")


# --- FOMC 파싱 ----------------------------------------------------------------


def test_parse_calendar_current_page_statement_only() -> None:
    items = fomc.parse_calendar(CURRENT_CALENDAR)
    assert items == [("2022-01-26", f"{fomc.BASE_URL}/newsevents/pressreleases/monetary20220126a.htm")]
    assert fomc.calendar_years(CURRENT_CALENDAR) == {2022, 2027}


def test_parse_calendar_historical_page_includes_unscheduled() -> None:
    dates = [d for d, _ in fomc.parse_calendar(HISTORICAL_2021)]
    assert dates == ["2021-03-03", "2021-12-15"]


def test_extract_statement_body_and_release_time() -> None:
    html = statement_html(
        [
            "The Federal Open Market Committee approved the following statement for release by a 12 - 0 vote:",
            "Risks remain uncertain.",
            "Voting for the action were A; and B.",
            "Voting against the action was C, who preferred to lower the target range.",
        ],
        release="For release at 10:00 a.m. EST",
    )
    text, hm = fomc.extract_statement(html)
    assert text == "Risks remain uncertain."
    assert hm == (10, 0)
    assert "media" not in text and "Implementation" not in text and "footer" not in text


@pytest.mark.parametrize(
    ("doc_date", "hm", "expected"),
    [
        ("2021-12-15", None, "2021-12-15T19:00:00Z"),  # EST
        ("2022-03-16", None, "2022-03-16T18:00:00Z"),  # EDT (서머타임 시작 직후)
        ("2022-11-02", (14, 0), "2022-11-02T18:00:00Z"),  # EDT (서머타임 종료 직전)
        ("2020-03-03", (10, 0), "2020-03-03T15:00:00Z"),
    ],
)
def test_release_utc_dst(doc_date: str, hm, expected: str) -> None:
    assert fomc.release_utc_for(doc_date, hm) == expected


# --- 수집·채점 ----------------------------------------------------------------


class FakeFetch:
    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, url: str, use_cache: bool = True) -> str:
        self.calls.append((url, use_cache))
        return self.pages[url]


def _pages() -> dict[str, str]:
    pr = f"{fomc.BASE_URL}/newsevents/pressreleases/"
    return {
        fomc.CALENDAR_URL: CURRENT_CALENDAR,
        fomc.HISTORICAL_URL_TMPL.format(year=2021): HISTORICAL_2021,
        pr + "monetary20211215a.htm": statement_html(["Growth is solid and inflation is stable today."]),
        pr + "monetary20220126a.htm": statement_html(
            ["Risks are uncertain and activity declined.", "Uncertain risks remain."],
            release="For release at 2:00 p.m. EST",
        ),
    }


def test_collect_and_score(conn, lm_csv: Path) -> None:
    fetch = FakeFetch(_pages())
    res = fomc.collect_statements(conn, "2021-12-01", "2022-12-31", fetch)
    assert res["stored"] == ["2021-12-15", "2022-01-26"]
    # 현재 일정은 캐시 없이, 과거 연도 페이지는 캐시 허용으로 요청한다.
    assert (fomc.CALENDAR_URL, False) in fetch.calls
    assert (fomc.HISTORICAL_URL_TMPL.format(year=2021), True) in fetch.calls

    docs = {r["doc_date"]: r for r in conn.execute("SELECT * FROM fomc_docs")}
    assert docs["2022-01-26"]["release_utc"] == "2022-01-26T19:00:00Z"
    assert docs["2021-12-15"]["word_count"] == 8

    # 재실행 시 저장된 문서는 건너뛴다.
    again = fomc.collect_statements(conn, "2021-12-01", "2022-12-31", FakeFetch(_pages()))
    assert again["stored"] == [] and again["skipped"] == 2

    load_dictionary(conn, lm_csv, "LM_TEST")
    vocab = load_vocab(conn, "LM_TEST")
    results = fomc.score_docs(conn, "LM_TEST")
    rows = {
        r["doc_date"]: r
        for r in conn.execute("SELECT * FROM fomc_lm_scores WHERE version = 'LM_TEST'")
    }
    for doc_date, doc in docs.items():
        assert rows[doc_date]["lm_rate"] == pytest.approx(score_lm_document(doc["text"], vocab))

    # 2022-01-26: risks, uncertain, declined, uncertain, risks = 5 / 9 tokens
    assert docs["2022-01-26"]["word_count"] == 9
    assert rows["2022-01-26"]["lm_count"] == 5
    assert rows["2022-01-26"]["lm_rate"] == pytest.approx(5 / 9)
    assert rows["2021-12-15"]["delta_lm"] is None
    assert rows["2022-01-26"]["delta_lm"] == pytest.approx(5 / 9)
    assert [r["doc_date"] for r in results] == ["2021-12-15", "2022-01-26"]


def test_delta_lm_floor_zero(conn, lm_csv: Path) -> None:
    load_dictionary(conn, lm_csv, "LM_TEST")
    for doc_date, text in [("2022-01-01", "risks risks calm"), ("2022-02-01", "risks calm calm calm")]:
        fomc.upsert_doc(
            conn,
            fomc.FomcDoc(
                    doc_date=doc_date,
                    release_utc=f"{doc_date}T19:00:00Z",
                    url="u",
                    text=text,
                    text_hash="h",
                    word_count=len(fomc.tokenize(text)),
                ),
        )
    results = fomc.score_docs(conn, "LM_TEST")
    assert results[1]["lm_rate"] == pytest.approx(0.25)
    assert results[1]["delta_lm"] == 0.0
