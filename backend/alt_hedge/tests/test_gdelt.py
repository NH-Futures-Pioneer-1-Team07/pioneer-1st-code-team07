"""GDELT 수집기 및 지표 계산 단위 테스트."""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pandas as pd
import pytest

from alt_hedge.collect import gdelt
from alt_hedge.collect.gdelt import (
    GdeltDeadlineExceeded,
    RateLimiter,
    aggregate_interval_metrics,
    backoff_delay_sec,
    backfill_gdelt,
    collect_for_trade_date,
    collect_window,
    compute_daily_gdelt_metrics,
    cutoff_utc_for_trade_date,
    deadline_utc_for_trade_date,
    fetch_gdelt_mode,
    generate_backfill_chunks,
    upsert_gdelt_rows,
)
from alt_hedge.db import init_db
from alt_hedge.signals import compute_h_gdelt

UTC = timezone.utc


@pytest.fixture(autouse=True)
def block_external_http(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_request(*args, **kwargs):
        pytest.fail("External HTTP requests are forbidden; use MockTransport")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fail_request)


def test_cutoff_and_deadline_kst_to_utc() -> None:
    # 2026-12-03 08:00 KST - 1h = 07:00 KST = 2026-12-02 22:00 UTC
    e = cutoff_utc_for_trade_date("2026-12-03", end_offset_hours=1)
    assert e == datetime(2026, 12, 2, 22, 0, 0, tzinfo=UTC)

    dl = deadline_utc_for_trade_date("2026-12-03")
    assert dl == datetime(2026, 12, 2, 23, 0, 0, tzinfo=UTC)
    assert deadline_utc_for_trade_date("2026-12-03", "07:50") == datetime(2026, 12, 2, 22, 50, tzinfo=UTC)


@pytest.mark.parametrize("cfg,enforce_deadline,expected", [
    ({}, True, datetime(2026, 12, 2, 23, 0, tzinfo=UTC)),
    ({"gdelt_deadline": "07:50"}, True, datetime(2026, 12, 2, 22, 50, tzinfo=UTC)),
    ({}, False, None),
])
def test_collect_for_trade_date_deadline(monkeypatch, cfg, enforce_deadline, expected) -> None:
    captured = {}

    def fake_collect(conn, start, end, **kwargs):
        captured.update(start=start, end=end, **kwargs)
        return {}

    monkeypatch.setattr(gdelt, "collect_window", fake_collect)
    assert collect_for_trade_date(None, "2026-12-03", cfg, enforce_deadline=enforce_deadline) == {}
    assert captured["deadline_utc"] == expected
    assert captured["start"] == datetime(2026, 11, 25, 22, tzinfo=UTC)
    assert captured["end"] == datetime(2026, 12, 2, 22, tzinfo=UTC)


def test_backoff_schedule() -> None:
    assert [backoff_delay_sec(i) for i in range(1, 8)] == [60, 120, 180, 240, 300, 300, 300]


def test_fetch_retries_on_429_and_non_json() -> None:
    calls = {"n": 0}
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="Please limit requests to one every 5 seconds")
        if calls["n"] == 2:
            return httpx.Response(200, text="<html>temporary gateway text</html>")
        return httpx.Response(
            200,
            json={
                "query_details": {"date_resolution": "hour"},
                "timeline": [
                    {
                        "series": "Volume Intensity",
                        "data": [{"date": "20261202T220000Z", "value": 12, "norm": 100000}],
                    }
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        payload = fetch_gdelt_mode(
            client,
            '"samsung electronics"',
            "timelinevolraw",
            datetime(2026, 11, 25, 22, 0, tzinfo=UTC),
            datetime(2026, 12, 2, 22, 0, tzinfo=UTC),
            rate_limiter=RateLimiter(0.0),
            sleep_fn=sleeps.append,
        )

    assert calls["n"] == 3
    assert sleeps == [60, 120]
    assert payload["query_details"]["date_resolution"] == "hour"


def test_fetch_stops_at_deadline() -> None:
    now = datetime(2026, 12, 2, 22, 59, 30, tzinfo=UTC)  # 마감 30초 전
    deadline = deadline_utc_for_trade_date("2026-12-03")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="limit requests to one every 5 seconds")

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        with pytest.raises(GdeltDeadlineExceeded):
            fetch_gdelt_mode(
                client,
                '"samsung electronics"',
                "timelinetone",
                datetime(2026, 11, 25, 22, 0, tzinfo=UTC),
                datetime(2026, 12, 2, 22, 0, tzinfo=UTC),
                rate_limiter=RateLimiter(0.0),
                deadline_utc=deadline,
                now_fn=lambda: now,
                sleep_fn=lambda _: None,
            )


def test_collect_window_merges_modes_and_resumes(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    raw_dir = tmp_path / "raw"
    conn = init_db(db_path)

    requested_modes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        mode = request.url.params["mode"]
        requested_modes.append(mode)
        if mode == "timelinevolraw":
            return httpx.Response(
                200,
                json={
                    "query_details": {"date_resolution": "hour"},
                    "timeline": [
                        {
                            "data": [
                                {"date": "20261202T210000Z", "value": 5, "norm": 10000},
                                {"date": "20261202T220000Z", "value": 15, "norm": 20000},
                            ]
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "query_details": {"date_resolution": "hour"},
                "timeline": [
                    {
                        "data": [
                            {"date": "20261202T210000Z", "value": -2.0},
                            {"date": "20261202T220000Z", "value": -4.0},
                        ]
                    }
                ],
            },
        )

    start_utc = datetime(2026, 11, 25, 22, 0, tzinfo=UTC)
    end_utc = datetime(2026, 12, 2, 22, 0, tzinfo=UTC)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res1 = collect_window(
            conn,
            start_utc,
            end_utc,
            raw_dir=raw_dir,
            skip_existing=True,
            client=client,
            rate_limiter=RateLimiter(0.0),
        )
        # 두 번째 호출은 skip_existing=True이므로 HTTP 요청 없이 건너뛰어야 함
        res2 = collect_window(
            conn,
            start_utc,
            end_utc,
            raw_dir=raw_dir,
            skip_existing=True,
            client=client,
            rate_limiter=RateLimiter(0.0),
        )

    assert requested_modes == ["timelinevolraw", "timelinetone"]
    assert res1["timelinevolraw"]["row_count"] == 2
    assert res1["timelinetone"]["row_count"] == 2
    assert res2["timelinevolraw"]["skipped"] is True
    assert res2["timelinetone"]["skipped"] is True

    # 원본 JSON 파일 저장 확인
    assert Path(res1["timelinevolraw"]["raw_path"]).exists()
    assert Path(res1["timelinetone"]["raw_path"]).exists()

    # DB에 count, norm, tone이 모두 병합되었는지 확인
    rows = conn.execute("SELECT ts_utc, tone, count, norm FROM gdelt_hourly ORDER BY ts_utc").fetchall()
    assert len(rows) == 2
    assert dict(rows[0]) == {"ts_utc": "2026-12-02T21:00:00Z", "tone": -2.0, "count": 5.0, "norm": 10000.0}
    assert dict(rows[1]) == {"ts_utc": "2026-12-02T22:00:00Z", "tone": -4.0, "count": 15.0, "norm": 20000.0}
    conn.close()


def test_interval_aggregation_and_daily_h_gdelt(tmp_path: Path) -> None:
    # 가중 평균 톤 및 lvr 수식 확인
    m = aggregate_interval_metrics(
        [
            {"count": 5.0, "norm": 10000.0, "tone": -2.0},
            {"count": 15.0, "norm": 20000.0, "tone": -4.0},
        ]
    )
    assert m["cnt"] == 20.0
    assert m["nrm"] == 30000.0
    assert math.isclose(m["tone"], (-2.0 * 5.0 + -4.0 * 15.0) / 20.0)
    assert math.isclose(m["lvr"], math.log(21.0 / 30000.0))
    assert m["hours_present"] == 2

    # 기사 0건도 수집된 norm과 시간 수가 존재한다.
    m_zero = aggregate_interval_metrics([{"count": 0.0, "norm": 10000.0, "tone": 0.0}])
    assert m_zero["cnt"] == 0.0
    assert m_zero["hours_present"] == 1
    assert m_zero["tone"] is None
    assert math.isclose(m_zero["lvr"], math.log(1.0 / 10000.0))
    assert aggregate_interval_metrics([]) == {
        "cnt": 0.0, "nrm": None, "tone": None, "lvr": None, "hours_present": 0,
    }

    df = pd.DataFrame(
        [
            {"date": "2026-11-30", "cnt": 10.0, "nrm": 10000.0, "tone": -1.0, "lvr": math.log(11.0 / 10000.0)},
            {"date": "2026-12-01", "cnt": 0.0, "nrm": 10000.0, "tone": None, "lvr": math.log(1.0 / 10000.0)},
            {"date": "2026-12-02", "cnt": 30.0, "nrm": 10000.0, "tone": -5.0, "lvr": math.log(31.0 / 10000.0)},
        ]
    )
    out = compute_h_gdelt(df, window=252)
    # 둘째 날은 tone 결측이며, 거래량은 직전 거래일보다 적다.
    assert out.loc[1, "p_T"] == 0.5
    assert out.loc[1, "p_V"] == 0.0
    assert out.loc[1, "h_gdelt"] == 0.0
    assert out.loc[2, "p_T"] == 1.0
    assert out.loc[2, "p_V"] == 1.0
    assert out.loc[2, "h_gdelt"] == 1.0

    # DB 기반 XKRX 구간 [E(T-1), E(T)) 경계 테스트 (시간봉은 시작 시각 라벨)
    # 2026-11-30(월)의 직전 거래일은 2026-11-27(금) → I(2026-11-30) = [2026-11-26 22:00Z, 2026-11-29 22:00Z) (72시간)
    conn = init_db(tmp_path / "daily.db")
    mark_fetched(conn, "2026-11-26T22:00:00Z", "2026-11-29T22:00:00Z")
    upsert_gdelt_rows(
        conn,
        "timelinevolraw",
        [
            {"ts_utc": "2026-11-26T21:00:00Z", "count": 999.0, "norm": 1000.0},  # 제외 (이전 거래일)
            {"ts_utc": "2026-11-26T22:00:00Z", "count": 10.0, "norm": 10000.0},  # 포함 (왼쪽 닫힘)
            {"ts_utc": "2026-11-29T21:00:00Z", "count": 20.0, "norm": 20000.0},  # 포함 (21:00~22:00 UTC)
            {"ts_utc": "2026-11-29T22:00:00Z", "count": 500.0, "norm": 1000.0},  # 제외 (22:00~23:00 UTC, 컷오프 이후)
        ],
    )
    upsert_gdelt_rows(
        conn,
        "timelinetone",
        [
            {"ts_utc": "2026-11-26T22:00:00Z", "tone": -1.0},
            {"ts_utc": "2026-11-29T21:00:00Z", "tone": -4.0},
            {"ts_utc": "2026-11-29T22:00:00Z", "tone": 9.0},
        ],
    )
    conn.commit()
    daily_df = compute_daily_gdelt_metrics(conn, "2026-11-30", "2026-11-30")
    assert len(daily_df) == 1
    assert daily_df.loc[0, "cnt"] == 30.0
    assert daily_df.loc[0, "nrm"] == 30000.0
    assert math.isclose(daily_df.loc[0, "tone"], (-1.0 * 10.0 + -4.0 * 20.0) / 30.0)
    assert list(daily_df.columns) == [
        "date", "cnt", "nrm", "tone", "lvr", "hours_present", "status", "p_T", "p_V", "h_gdelt",
    ]
    assert daily_df.loc[0, "hours_present"] == 2
    assert daily_df.loc[0, "status"] == "ok"
    assert daily_df.loc[0, ["p_T", "p_V", "h_gdelt"]].isna().all()
    conn.close()


def mark_fetched(conn, start_utc: str, end_utc: str, modes=gdelt.MODES) -> None:
    for mode in modes:
        conn.execute(
            "INSERT INTO gdelt_chunks (query, mode, start_utc, end_utc, date_resolution, row_count)"
            " VALUES ('q', ?, ?, ?, 'hour', 0)",
            (mode, start_utc, end_utc),
        )
    conn.commit()


def test_interval_coverage_union_and_both_modes(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "cov.db")
    try:
        # 인접한 두 청크는 이어 붙여 하나의 구간으로 본다.
        mark_fetched(conn, "2026-11-20T22:00:00Z", "2026-11-27T22:00:00Z")
        mark_fetched(conn, "2026-11-27T22:00:00Z", "2026-12-01T22:00:00Z")
        mark_fetched(conn, "2026-12-01T22:00:00Z", "2026-12-02T22:00:00Z", modes=("timelinevolraw",))
        cov = gdelt.load_fetched_coverage(conn)
        assert gdelt.is_interval_covered(
            cov, datetime(2026, 11, 26, 22, tzinfo=UTC), datetime(2026, 11, 29, 22, tzinfo=UTC)
        )
        # 청크 경계를 넘는 구간도 덮인다.
        assert gdelt.is_interval_covered(
            cov, datetime(2026, 11, 20, 22, tzinfo=UTC), datetime(2026, 12, 1, 22, tzinfo=UTC)
        )
        # tone 기록이 없는 구간, 수집 범위 밖으로 1시간 넘어가는 구간은 미수집이다.
        assert not gdelt.is_interval_covered(
            cov, datetime(2026, 12, 1, 22, tzinfo=UTC), datetime(2026, 12, 2, 22, tzinfo=UTC)
        )
        assert not gdelt.is_interval_covered(
            cov, datetime(2026, 11, 20, 21, tzinfo=UTC), datetime(2026, 11, 21, 22, tzinfo=UTC)
        )
    finally:
        conn.close()


def test_daily_metrics_zero_articles_vs_not_collected(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "missing.db")
    try:
        # I(11-30) = [11-26 22Z, 11-29 22Z), I(12-01) = [11-29 22Z, 11-30 22Z), I(12-02) = [11-30 22Z, 12-01 22Z)
        mark_fetched(conn, "2026-11-26T22:00:00Z", "2026-11-30T22:00:00Z")
        # 12-02 구간은 volraw만 성공하고 tone은 실패했다.
        mark_fetched(conn, "2026-11-30T22:00:00Z", "2026-12-01T22:00:00Z", modes=("timelinevolraw",))
        upsert_gdelt_rows(conn, "timelinevolraw", [
            {"ts_utc": "2026-11-29T21:00:00Z", "count": 10.0, "norm": 10000.0},
            {"ts_utc": "2026-11-30T21:00:00Z", "count": 0.0, "norm": 10000.0},
            {"ts_utc": "2026-12-01T21:00:00Z", "count": 50.0, "norm": 10000.0},
        ])
        upsert_gdelt_rows(conn, "timelinetone", [
            {"ts_utc": "2026-11-29T21:00:00Z", "tone": -1.0},
        ])
        daily = compute_daily_gdelt_metrics(conn, "2026-11-30", "2026-12-03").set_index("date")
        assert list(daily["status"]) == ["ok", "zero", "missing", "missing"]

        zero = daily.loc["2026-12-01"]
        assert zero["cnt"] == 0.0
        assert zero["hours_present"] == 1
        assert zero["nrm"] == 10000.0
        assert zero["lvr"] == pytest.approx(math.log(1.0 / 10000.0))
        assert pd.isna(zero["tone"])
        assert zero["p_T"] == 0.5
        assert zero["p_V"] == 0.0
        assert zero["h_gdelt"] == 0.0

        # 일부 mode만 수집된 날: 시간봉이 있어도 지표는 NaN, h_gdelt = 0
        partial = daily.loc["2026-12-02"]
        assert partial["hours_present"] == 1
        assert partial[["cnt", "nrm", "tone", "lvr", "p_V"]].isna().all()
        assert partial["p_T"] == 0.5
        assert partial["h_gdelt"] == 0.0

        # 수집 기록이 전혀 없는 날
        missing = daily.loc["2026-12-03"]
        assert missing["hours_present"] == 0
        assert missing[["cnt", "nrm", "tone", "lvr", "p_V"]].isna().all()
        assert missing["h_gdelt"] == 0.0
    finally:
        conn.close()


def test_daily_metrics_missing_excluded_from_history(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "history.db")
    try:
        # 11-30, 12-02 구간만 수집. 12-01 구간(11-29 22Z~11-30 22Z)은 미수집이지만 큰 값이 남아 있다.
        mark_fetched(conn, "2026-11-26T22:00:00Z", "2026-11-29T22:00:00Z")
        mark_fetched(conn, "2026-11-30T22:00:00Z", "2026-12-01T22:00:00Z")
        for ts, count, tone in [
            ("2026-11-29T21:00:00Z", 10.0, -1.0),
            ("2026-11-30T21:00:00Z", 9999.0, -9.0),
            ("2026-12-01T21:00:00Z", 20.0, -2.0),
        ]:
            upsert_gdelt_rows(conn, "timelinevolraw", [{"ts_utc": ts, "count": count, "norm": 10000.0}])
            upsert_gdelt_rows(conn, "timelinetone", [{"ts_utc": ts, "tone": tone}])
        daily = compute_daily_gdelt_metrics(conn, "2026-11-30", "2026-12-02").set_index("date")
        assert list(daily["status"]) == ["ok", "missing", "ok"]
        # 미수집일 값이 이력에 들어갔다면 p_V = 0.5, p_T = 0.5가 된다.
        assert daily.loc["2026-12-02", "p_V"] == 1.0
        assert daily.loc["2026-12-02", "p_T"] == 1.0
        assert daily.loc["2026-12-02", "h_gdelt"] == 1.0
    finally:
        conn.close()


def test_daily_metrics_empty_columns_match_nonempty(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "empty.db")
    try:
        empty = compute_daily_gdelt_metrics(conn, "2026-11-28", "2026-11-29")
        nonempty = compute_daily_gdelt_metrics(conn, "2026-11-30", "2026-11-30")
        assert empty.empty
        assert list(empty.columns) == list(nonempty.columns)
    finally:
        conn.close()


@pytest.mark.parametrize("window,threshold,expected", [(2, 0.75, 0.0), (2, 0.25, 1 / 3), (1, 0.25, 0.0)])
def test_daily_metrics_window_and_tone_threshold(tmp_path, window, threshold, expected) -> None:
    conn = init_db(tmp_path / "threshold.db")
    try:
        mark_fetched(conn, "2026-11-26T22:00:00Z", "2026-12-01T22:00:00Z")
        for ts, count, tone in [
            ("2026-11-29T21:00:00Z", 10.0, -1.0),
            ("2026-11-30T21:00:00Z", 20.0, -3.0),
            ("2026-12-01T21:00:00Z", 30.0, -2.0),
        ]:
            upsert_gdelt_rows(conn, "timelinevolraw", [{"ts_utc": ts, "count": count, "norm": 10000.0}])
            upsert_gdelt_rows(conn, "timelinetone", [{"ts_utc": ts, "tone": tone}])
        daily = compute_daily_gdelt_metrics(conn, "2026-11-30", "2026-12-02", pct_window=window, tone_threshold=threshold)
        assert daily.loc[2, "h_gdelt"] == pytest.approx(expected)
    finally:
        conn.close()


def test_backfill_chunks_generation() -> None:
    chunks = generate_backfill_chunks("2026-11-01", "2026-11-15", chunk_days=7)
    assert len(chunks) == 3
    assert chunks[0][0] == datetime(2026, 10, 30, 22, 0, tzinfo=UTC)
    assert chunks[-1][1] == datetime(2026, 11, 14, 22, 0, tzinfo=UTC)
    # 마지막 청크도 7일 길이로 앞 청크와 겹친다 (짧은 요청은 15분 해상도).
    assert all(end - start == timedelta(days=7) for start, end in chunks)
    assert chunks[-1][0] == datetime(2026, 11, 7, 22, 0, tzinfo=UTC)


def test_collect_window_rejects_non_hour_resolution(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "res.db")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "query_details": {"date_resolution": "15m"},
            "timeline": [{"data": [{"date": "20261202T221500Z", "value": 1, "norm": 100}]}],
        })

    try:
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(gdelt.GdeltError, match="15m"):
                collect_window(
                    conn,
                    datetime(2026, 12, 2, 0, tzinfo=UTC),
                    datetime(2026, 12, 2, 23, tzinfo=UTC),
                    client=client,
                    rate_limiter=RateLimiter(0.0),
                )
        assert conn.execute("SELECT COUNT(*) FROM gdelt_hourly").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM gdelt_chunks").fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.parametrize("cfg,reverse,expected_reverse", [
    ({}, None, True),
    ({"gdelt_backfill_reverse": False}, None, False),
    ({"gdelt_backfill_reverse": True}, None, True),
    ({"gdelt_backfill_reverse": False}, True, True),
    ({"gdelt_backfill_reverse": True}, False, False),
])
def test_backfill_order_limit_and_resume(tmp_path, monkeypatch, cfg, reverse, expected_reverse) -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        requests.append((params["startdatetime"], params["enddatetime"], params["mode"]))
        # 수집에 성공한 빈 구간도 다시 요청하지 않는다.
        return httpx.Response(200, json={"query_details": {"date_resolution": "hour"}, "timeline": []})

    client_class = httpx.Client
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(gdelt.httpx, "Client", lambda **kwargs: client_class(transport=transport, **kwargs))
    chunks = generate_backfill_chunks("2026-11-01", "2026-11-15")
    ordered = chunks[::-1] if expected_reverse else chunks
    conn = init_db(tmp_path / "backfill.db")
    try:
        stats = backfill_gdelt(conn, "2026-11-01", "2026-11-15", cfg, reverse=reverse, max_chunks=1, min_interval_sec=0)
        assert stats == {"total_chunks": 3, "fetched_requests": 2, "skipped_requests": 0}
        assert requests == [
            (gdelt.format_gdelt_dt(ordered[0][0]), gdelt.format_gdelt_dt(ordered[0][1]), mode)
            for mode in gdelt.MODES
        ]
        resumed = backfill_gdelt(conn, "2026-11-01", "2026-11-15", cfg, reverse=reverse, max_chunks=1, min_interval_sec=0)
        assert resumed == {"total_chunks": 3, "fetched_requests": 2, "skipped_requests": 2}
        assert requests[2:] == [
            (gdelt.format_gdelt_dt(ordered[1][0]), gdelt.format_gdelt_dt(ordered[1][1]), mode)
            for mode in gdelt.MODES
        ]
        assert conn.execute("SELECT COUNT(*) FROM gdelt_chunks WHERE row_count = 0").fetchone()[0] == 4
    finally:
        conn.close()


@pytest.mark.parametrize("extra_args,cfg_extra,expected_start,expected_reverse", [
    ([], {}, "2021-12-01", None),
    (["--no-reverse"], {"gdelt_backfill_reverse": True}, "2021-12-01", False),
    ([], {"gdelt_backfill_start": "2022-01-01", "gdelt_backfill_reverse": False}, "2022-01-01", None),
    (["--start", "2022-03-01"], {"gdelt_backfill_start": "2022-01-01"}, "2022-03-01", None),
])
def test_backfill_cli(tmp_path, monkeypatch, extra_args, cfg_extra, expected_start, expected_reverse) -> None:
    cfg = {"db_path": str(tmp_path / "cli.db"), **cfg_extra}
    monkeypatch.setattr(gdelt, "load_config", lambda _: cfg)
    captured = {}

    def fake_backfill(conn, start, end, config, **kwargs):
        captured.update(start=start, end=end, cfg=config, **kwargs)
        return {}

    monkeypatch.setattr(gdelt, "backfill_gdelt", fake_backfill)
    assert gdelt.main(["backfill", "--end", "2026-11-15", *extra_args]) == 0
    assert captured["start"] == expected_start
    assert captured["end"] == "2026-11-15"
    assert captured["cfg"] == cfg
    assert captured["reverse"] is expected_reverse


@pytest.mark.parametrize("cfg_extra,window,threshold", [
    ({}, 252, 0.75),
    ({"pct_window": "17", "gdelt_tone_threshold": "0.8"}, 17, 0.8),
])
def test_metrics_cli_passes_config(tmp_path, monkeypatch, cfg_extra, window, threshold) -> None:
    monkeypatch.setattr(gdelt, "load_config", lambda _: {"db_path": str(tmp_path / "cli.db"), **cfg_extra})
    captured = {}

    def fake_metrics(conn, start, end, **kwargs):
        captured.update(start=start, end=end, **kwargs)
        return pd.DataFrame()

    monkeypatch.setattr(gdelt, "compute_daily_gdelt_metrics", fake_metrics)
    assert gdelt.main(["metrics", "--start", "2026-11-30", "--end", "2026-12-02"]) == 0
    assert captured == {
        "start": "2026-11-30", "end": "2026-12-02", "end_offset_hours": 1,
        "pct_window": window, "tone_threshold": threshold, "source": "doc",
    }


def test_extra_krx_holiday_excluded():
    from alt_hedge.collect.gdelt import get_krx_sessions

    sessions = get_krx_sessions("2026-07-15", "2026-07-21")
    assert date(2026, 7, 17) not in sessions
    assert date(2026, 7, 16) in sessions and date(2026, 7, 20) in sessions
