"""GDELT 수집기 및 지표 계산 단위 테스트."""

from __future__ import annotations

import math
from datetime import datetime, timezone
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

    # DB 기반 XKRX 구간 (E(T-1), E(T)] 경계 테스트
    # 2026-11-30(월)의 직전 거래일은 2026-11-27(금) → I(2026-11-30) = (2026-11-26 22:00Z, 2026-11-29 22:00Z] (72시간)
    conn = init_db(tmp_path / "daily.db")
    upsert_gdelt_rows(
        conn,
        "timelinevolraw",
        [
            {"ts_utc": "2026-11-26T22:00:00Z", "count": 999.0, "norm": 1000.0},  # 제외 (왼쪽 열림)
            {"ts_utc": "2026-11-27T00:00:00Z", "count": 10.0, "norm": 10000.0},  # 포함
            {"ts_utc": "2026-11-29T22:00:00Z", "count": 20.0, "norm": 20000.0},  # 포함 (오른쪽 닫힘)
            {"ts_utc": "2026-11-29T23:00:00Z", "count": 500.0, "norm": 1000.0},  # 제외 (다음 거래일)
        ],
    )
    upsert_gdelt_rows(
        conn,
        "timelinetone",
        [
            {"ts_utc": "2026-11-27T00:00:00Z", "tone": -1.0},
            {"ts_utc": "2026-11-29T22:00:00Z", "tone": -4.0},
        ],
    )
    conn.commit()
    daily_df = compute_daily_gdelt_metrics(conn, "2026-11-30", "2026-11-30")
    assert len(daily_df) == 1
    assert daily_df.loc[0, "cnt"] == 30.0
    assert daily_df.loc[0, "nrm"] == 30000.0
    assert math.isclose(daily_df.loc[0, "tone"], (-1.0 * 10.0 + -4.0 * 20.0) / 30.0)
    assert list(daily_df.columns) == ["date", "cnt", "nrm", "tone", "lvr", "hours_present", "p_T", "p_V", "h_gdelt"]
    assert daily_df.loc[0, "hours_present"] == 2
    assert daily_df.loc[0, ["p_T", "p_V", "h_gdelt"]].isna().all()
    conn.close()


def test_daily_metrics_zero_articles_vs_not_collected(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "missing.db")
    try:
        upsert_gdelt_rows(conn, "timelinevolraw", [
            {"ts_utc": "2026-11-29T22:00:00Z", "count": 10.0, "norm": 10000.0},
            {"ts_utc": "2026-11-30T22:00:00Z", "count": 0.0, "norm": 10000.0},
        ])
        upsert_gdelt_rows(conn, "timelinetone", [
            {"ts_utc": "2026-11-29T22:00:00Z", "tone": -1.0},
        ])
        daily = compute_daily_gdelt_metrics(conn, "2026-11-30", "2026-12-02").set_index("date")
        zero = daily.loc["2026-12-01"]
        missing = daily.loc["2026-12-02"]
        assert zero["cnt"] == missing["cnt"] == 0.0
        assert zero["hours_present"] == 1
        assert zero["nrm"] == 10000.0
        assert zero["lvr"] == pytest.approx(math.log(1.0 / 10000.0))
        assert pd.isna(zero["tone"])
        assert zero["p_T"] == 0.5
        assert zero["p_V"] == 0.0
        assert zero["h_gdelt"] == 0.0
        assert missing["hours_present"] == 0
        assert missing[["nrm", "tone", "lvr", "p_V", "h_gdelt"]].isna().all()
        assert missing["p_T"] == 0.5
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
        for ts, count, tone in [
            ("2026-11-29T22:00:00Z", 10.0, -1.0),
            ("2026-11-30T22:00:00Z", 20.0, -3.0),
            ("2026-12-01T22:00:00Z", 30.0, -2.0),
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
        "pct_window": window, "tone_threshold": threshold,
    }
