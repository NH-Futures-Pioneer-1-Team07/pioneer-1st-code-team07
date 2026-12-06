"""GDELT GKG 구간 집계 및 지표 계산 단위 테스트."""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from alt_hedge.collect import gdelt
from alt_hedge.collect.gdelt import (
    aggregate_interval_metrics,
    collect_for_trade_date,
    compute_daily_gdelt_metrics,
    cutoff_utc_for_trade_date,
    deadline_utc_for_trade_date,
    iso_utc,
)
from alt_hedge.db import init_db
from alt_hedge.signals import compute_h_gdelt

UTC = timezone.utc


def fill_gkg(conn, start_utc: str, end_utc: str, articles: dict[str, tuple[int, float | None]] | None = None,
             missing: set[str] | None = None) -> None:
    """`[start, end)` 모든 시간봉을 기사 0건으로 채우고 지정한 시간에 기사 수·톤을 넣는다."""
    articles = articles or {}
    missing = missing or set()
    hour = datetime.strptime(start_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    end = datetime.strptime(end_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    rows = []
    while hour < end:
        ts = iso_utc(hour)
        if ts in missing:
            rows.append((ts, None, None, None, 0, 0, 0))
        else:
            count, tone = articles.get(ts, (0, None))
            rows.append((ts, count, 10000, tone, count if tone is not None else 0, 4, 0))
        hour += timedelta(hours=1)
    conn.executemany(
        "INSERT OR REPLACE INTO gdelt_gkg_hourly "
        "(ts_utc, count, norm, tone, tone_count, batches_present, translated_count) VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()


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

    def fake_collect(conn, start, end, config, **kwargs):
        captured.update(start=start, end=end, **kwargs)
        return {"row_count": 24}

    monkeypatch.setattr(gdelt, "collect_gkg_window", fake_collect)
    assert collect_for_trade_date(None, "2026-12-03", cfg, enforce_deadline=enforce_deadline) == {
        "gkg": {"row_count": 24},
    }
    assert captured["deadline"] == expected
    assert captured["require_complete"] is True
    # 직전 거래일 12-02의 컷오프부터 12-03 컷오프까지
    assert captured["start"] == datetime(2026, 12, 1, 22, tzinfo=UTC)
    assert captured["end"] == datetime(2026, 12, 2, 22, tzinfo=UTC)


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
    assert out.loc[2, "p_T"] == 0.5  # 직전 거래일의 tone 결측
    assert out.loc[2, "p_V"] == 1.0
    assert out.loc[2, "h_gdelt"] == 0.0

    # DB 기반 XKRX 구간 [E(T-1), E(T)) 경계 테스트 (시간봉은 시작 시각 라벨)
    # 2026-11-30(월)의 직전 거래일은 2026-11-27(금) → I(2026-11-30) = [2026-11-26 22:00Z, 2026-11-29 22:00Z) (72시간)
    conn = init_db(tmp_path / "daily.db")
    fill_gkg(conn, "2026-11-26T21:00:00Z", "2026-11-29T23:00:00Z", {
        "2026-11-26T21:00:00Z": (999, 9.0),   # 제외 (이전 거래일)
        "2026-11-26T22:00:00Z": (10, -1.0),   # 포함 (왼쪽 닫힘)
        "2026-11-29T21:00:00Z": (20, -4.0),   # 포함 (21:00~22:00 UTC)
        "2026-11-29T22:00:00Z": (500, 9.0),   # 제외 (22:00~23:00 UTC, 컷오프 이후)
    })
    daily_df = compute_daily_gdelt_metrics(conn, "2026-11-30", "2026-11-30")
    assert len(daily_df) == 1
    assert daily_df.loc[0, "cnt"] == 30.0
    assert daily_df.loc[0, "nrm"] == 72 * 10000.0
    assert math.isclose(daily_df.loc[0, "tone"], (-1.0 * 10.0 + -4.0 * 20.0) / 30.0)
    assert list(daily_df.columns) == [
        "date", "cnt", "nrm", "tone", "lvr", "hours_present", "status", "p_T", "p_V", "h_gdelt", "tone_drop",
    ]
    assert daily_df.loc[0, "hours_present"] == 72
    assert daily_df.loc[0, "status"] == "ok"
    assert daily_df.loc[0, ["p_V", "tone_drop"]].isna().all()
    assert daily_df.loc[0, "p_T"] == 0.5
    assert daily_df.loc[0, "h_gdelt"] == 0.0
    conn.close()


def test_daily_metrics_zero_articles_vs_not_collected(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "missing.db")
    try:
        # I(11-30) = [11-26 22Z, 11-29 22Z), I(12-01) = [11-29 22Z, 11-30 22Z), I(12-02) = [11-30 22Z, 12-01 22Z)
        # 12-02 구간은 한 시간이 원천 공백이고, 12-03 구간은 시간봉이 없다.
        fill_gkg(conn, "2026-11-26T22:00:00Z", "2026-12-01T22:00:00Z", {
            "2026-11-29T21:00:00Z": (10, -1.0),
            "2026-12-01T21:00:00Z": (50, -2.0),
        }, missing={"2026-12-01T20:00:00Z"})
        daily = compute_daily_gdelt_metrics(conn, "2026-11-30", "2026-12-03").set_index("date")
        assert list(daily["status"]) == ["ok", "zero", "missing", "missing"]

        zero = daily.loc["2026-12-01"]
        assert zero["cnt"] == 0.0
        assert zero["hours_present"] == 24
        assert zero["nrm"] == 24 * 10000.0
        assert zero["lvr"] == pytest.approx(math.log(1.0 / (24 * 10000.0)))
        assert pd.isna(zero["tone"])
        assert zero["p_T"] == 0.5
        assert zero["p_V"] == 0.0
        assert zero["h_gdelt"] == 0.0

        # 원천 공백 시간이 있는 날: 시간봉이 있어도 지표는 NaN, h_gdelt = 0
        partial = daily.loc["2026-12-02"]
        assert partial["hours_present"] == 23
        assert partial[["cnt", "nrm", "tone", "lvr", "p_V"]].isna().all()
        assert partial["p_T"] == 0.5
        assert partial["h_gdelt"] == 0.0

        # 시간봉이 전혀 없는 날
        missing = daily.loc["2026-12-03"]
        assert missing["hours_present"] == 0
        assert missing[["cnt", "nrm", "tone", "lvr", "p_V"]].isna().all()
        assert missing["h_gdelt"] == 0.0
    finally:
        conn.close()


def test_daily_metrics_missing_excluded_from_history(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "history.db")
    try:
        # 12-01 구간(11-29 22Z~11-30 22Z)은 한 시간이 공백이지만 큰 값이 남아 있다.
        fill_gkg(conn, "2026-11-26T22:00:00Z", "2026-12-01T22:00:00Z", {
            "2026-11-29T21:00:00Z": (10, -1.0),
            "2026-11-30T21:00:00Z": (9999, -9.0),
            "2026-12-01T21:00:00Z": (20, -2.0),
        }, missing={"2026-11-30T20:00:00Z"})
        daily = compute_daily_gdelt_metrics(conn, "2026-11-30", "2026-12-02").set_index("date")
        assert list(daily["status"]) == ["ok", "missing", "ok"]
        # 공백일 기사량은 이력에서 제외한다. 톤 변화는 전일 결측으로 비활성화한다.
        assert daily.loc["2026-12-02", "p_V"] == 1.0
        assert daily.loc["2026-12-02", "p_T"] == 0.5
        assert daily.loc["2026-12-02", "h_gdelt"] == 0.0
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
        fill_gkg(conn, "2026-11-26T22:00:00Z", "2026-12-02T22:00:00Z", {
            "2026-11-29T21:00:00Z": (10, -1.0),
            "2026-11-30T21:00:00Z": (20, -2.0),
            "2026-12-01T21:00:00Z": (30, -6.0),
            "2026-12-02T21:00:00Z": (40, -8.0),
        })
        daily = compute_daily_gdelt_metrics(conn, "2026-11-30", "2026-12-03", pct_window=window, tone_threshold=threshold)
        assert daily.loc[3, "h_gdelt"] == pytest.approx(expected)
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

    monkeypatch.setattr(gdelt, "backfill_gkg", fake_backfill)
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


def test_init_db_drops_removed_doc_tables(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    conn = init_db(path)
    conn.execute("CREATE TABLE gdelt_hourly (ts_utc TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE gdelt_chunks (query TEXT)")
    conn.commit()
    conn.close()
    conn = init_db(path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert not tables & {"gdelt_hourly", "gdelt_chunks"}
        assert "gdelt_gkg_hourly" in tables
    finally:
        conn.close()


def test_extra_krx_holiday_excluded():
    from alt_hedge.collect.gdelt import get_krx_sessions

    sessions = get_krx_sessions("2026-07-15", "2026-07-21")
    assert date(2026, 7, 17) not in sessions
    assert date(2026, 7, 16) in sessions and date(2026, 7, 20) in sessions
