"""백테스트 체결·손익·비용·롤오버·밴드·결측·가격 대용 규칙을 손계산 시나리오로 검증한다.

2023년 3월물 만기는 2023-03-09(목)이다. 만기 2거래일 전 롤 규칙이면
2023-03-06까지 3월물, 2023-03-07부터 4월물(만기 2023-04-13)을 보유한다.
"""

from __future__ import annotations

import math

import pandas as pd
import pytest

from alt_hedge import backtest
from alt_hedge.collect.futures import front_contract
from alt_hedge.db import init_db

MAR = "2023-03-09"
APR = "2023-04-13"

CFG = {
    "shares_held": 1000,
    "contract_multiplier": 10,
    "rebalance_band": 0.10,
    "roll_days_before_expiry": 2,
    "cost_rate": 0.0005,
    "train_start": "2023-01-01",
    "train_end": "2023-03-06",
    "backtest_valid_start": "2023-03-07",
    "backtest_valid_end": "2023-12-31",
}


@pytest.fixture
def conn(tmp_path):
    c = init_db(tmp_path / "t.db")
    yield c
    c.close()


def put_spot(conn, rows):
    conn.executemany("INSERT INTO market_daily VALUES (?, ?, ?)", rows)


def put_fut(conn, code, expiry, rows):
    conn.executemany(
        "INSERT INTO futures_daily (date, fut_code, expiry, open, close, volume) VALUES (?, ?, ?, ?, ?, 1)",
        [(d, code, expiry, o, c) for d, o, c in rows],
    )


def put_sig(conn, rows):
    """rows: (date, h_base, h_news, 이전 방식의 결합 신호, N_target)."""
    conn.executemany(
        "INSERT INTO signals_daily (date, h_base, h_news, h_cb, h, N_target, flags) VALUES (?, ?, ?, 0, ?, ?, '')",
        [(d, hm, hg, None if n is None else max(hm or 0, combined or 0), n) for d, hm, hg, combined, n in rows],
    )


def put_intraday_sig(conn, rows):
    """rows: (date, h_base, N_base, N_intraday)."""
    conn.executemany(
        "INSERT INTO signals_daily (date, h_base, N_target, N_base, N_intraday, flags) "
        "VALUES (?, ?, ?, ?, ?, 'gdelt_gkg')",
        [(d, hm, base, base, intraday) for d, hm, base, intraday in rows],
    )


def day(res, strategy, d):
    df = res["daily"]
    return df[(df["strategy"] == strategy) & (df["date"] == d)].iloc[0]


def test_front_contract_roll_dates():
    assert front_contract("2023-03-06", 2).expiry.isoformat() == MAR
    assert front_contract("2023-03-07", 2).expiry.isoformat() == APR


def test_pnl_fills_at_open_and_costs(conn):
    put_spot(conn, [("2023-03-02", 99, 100), ("2023-03-03", 101, 102), ("2023-03-06", 103, 101)])
    put_fut(conn, "A11T3000", MAR, [("2023-03-02", 99.5, 100.5), ("2023-03-03", 101.5, 102.5), ("2023-03-06", 103.5, 101.5)])
    put_sig(conn, [("2023-03-03", 0.5, 0, 0, 50), ("2023-03-06", 0.3, 0, 0, 30)])
    res = backtest.run_backtest(conn, CFG, "2023-03-03", "2023-03-06")

    assert res["params"]["initial_equity"] == 100_000
    d1 = day(res, "strategy", "2023-03-03")
    assert d1["spot_pnl"] == 2000
    assert d1["fut_pnl_overnight"] == 0
    assert d1["fut_pnl_intraday"] == pytest.approx(-50 * 10 * (102.5 - 101.5))
    assert d1["cost"] == pytest.approx(0.0005 * 101.5 * 10 * 50)  # 시가 체결
    assert d1["total_pnl"] == pytest.approx(2000 - 500 - 25.375)
    assert d1["contracts_traded"] == 50 and d1["fills"] == 1

    d2 = day(res, "strategy", "2023-03-06")
    assert d2["spot_pnl"] == -1000
    assert d2["fut_pnl_overnight"] == pytest.approx(-50 * 10 * (103.5 - 102.5))
    assert d2["fut_pnl_intraday"] == pytest.approx(-30 * 10 * (101.5 - 103.5))
    assert d2["cost"] == pytest.approx(0.0005 * 103.5 * 10 * 20)
    assert d2["equity"] == pytest.approx(100_000 + 1474.625 + (-1000 - 500 + 600 - 10.35))
    assert d2["ret"] == pytest.approx(d2["total_pnl"] / 101_474.625)
    assert d2["h_applied"] == pytest.approx(0.3)
    assert not d1["proxy"] and not d2["proxy"]

    nh = day(res, "no_hedge", "2023-03-06")
    assert nh["total_pnl"] == -1000 and nh["cost"] == 0
    assert nh["equity"] == 101_000


def test_roll_closes_old_opens_new_with_both_leg_costs(conn):
    put_spot(conn, [("2023-03-03", 100, 100), ("2023-03-06", 100, 100), ("2023-03-07", 100, 100)])
    put_fut(conn, "CONT", MAR, [("2023-03-03", 200, 200), ("2023-03-06", 201, 202), ("2023-03-07", 204, 203)])
    put_fut(conn, "A11T4000", APR, [("2023-03-07", 210, 207)])
    put_sig(conn, [("2023-03-06", 0, 0, 0, 50), ("2023-03-07", 0, 0, 0, 50)])
    res = backtest.run_backtest(conn, CFG, "2023-03-06", "2023-03-07")

    d = day(res, "strategy", "2023-03-07")
    assert d["roll"]
    assert d["expiry"] == APR
    # 구 월물 이월분: 3/6 종가 202 → 3/7 시가 204 (CONT, 같은 만기)
    assert d["fut_pnl_overnight"] == pytest.approx(-50 * 10 * (204 - 202))
    # 신 월물 당일분: 210 → 207, 월물 간 갭(204→210)은 손익에 없다
    assert d["fut_pnl_intraday"] == pytest.approx(-50 * 10 * (207 - 210))
    assert d["cost"] == pytest.approx(0.0005 * 10 * 50 * (204 + 210))
    assert d["contracts_traded"] == 100 and d["fills"] == 2
    assert d["price_src_overnight"] == "futures" and d["price_src_intraday"] == "futures"
    m = res["metrics"]
    row = m[(m["period"] == "full") & (m["strategy"] == "strategy")].iloc[0]
    assert row["rolls"] == 1 and row["contracts_traded"] == 150


@pytest.mark.parametrize("cost_rate", [0.0005, 0.001])
def test_intraday_cost_roll_and_next_day_carry(conn, cost_rate):
    dates = ["2023-03-06", "2023-03-07", "2023-03-08"]
    put_spot(conn, [(d, 100, 100) for d in ["2023-03-03", *dates]])
    put_fut(conn, "CONT", MAR, [(dates[0], 201, 202), (dates[1], 204, 203)])
    put_fut(conn, "A11T4000", APR, [(dates[1], 210, 207), (dates[2], 209, 212)])
    put_intraday_sig(conn, [(dates[0], 0.15, 20, 10), (dates[1], 0.15, 20, 20)])
    res = backtest.run_backtest(conn, {**CFG, "cost_rate": cost_rate}, dates[0], dates[-1])
    assert res["params"]["strategy_version"] == "current"

    roll = day(res, "strategy", dates[1])
    market = day(res, "h_base_only", dates[1])
    assert roll["roll"] and roll["expiry"] == APR
    assert roll["n_prev"] == roll["n_base"] == roll["n"] == market["n"] == 20
    assert roll["n_intraday"] == 20 and market["n_intraday"] == 0
    assert roll["fut_pnl_overnight"] == market["fut_pnl_overnight"] == -20 * 10 * (204 - 202)
    assert roll["intraday_pnl"] == 20 * 10 * (210 - 207)
    assert roll["fut_pnl_intraday"] == market["fut_pnl_intraday"] + roll["intraday_pnl"]
    assert roll["intraday_cost"] == pytest.approx(cost_rate * 20 * 10 * (210 + 207))
    assert roll["cost"] == pytest.approx(market["cost"] + roll["intraday_cost"])
    assert roll["contracts_traded"] == 80 and roll["fills"] == 4

    next_day = day(res, "strategy", dates[2])
    assert next_day["signal_hold"] and next_day["n_intraday"] == 0
    assert next_day["n_prev"] == next_day["n_base"] == 20
    assert next_day["fut_pnl_overnight"] == -20 * 10 * (209 - 207)
    assert next_day["total_pnl"] == day(res, "h_base_only", dates[2])["total_pnl"]
    metrics = res["metrics"].query("period == 'full' and strategy == 'strategy'").iloc[0]
    stats = res["signal_stats"].set_index("period").loc["full"]
    for row in (metrics, stats):
        assert row["intraday_trade_days"] == row["intraday_real_trade_days"] == 2
    assert metrics["intraday_pnl"] == 20 * 10 * (210 - 207) + 10 * 10 * (201 - 202)


def test_one_contract_intraday_without_base_uses_proxy_round_trip(conn):
    dates = ["2023-03-03", "2023-03-06"]
    put_spot(conn, [("2023-03-02", 100, 100), (dates[0], 103, 101), (dates[1], 110, 109)])
    put_fut(conn, "CONT", MAR, [(dates[0], 200, None), (dates[1], 201, 203)])
    put_intraday_sig(conn, [(dates[0], 0.0, 0, 1), (dates[1], 0.0, 0, 0)])
    res = backtest.run_backtest(conn, CFG, dates[0], dates[-1])

    news = day(res, "strategy", dates[0])
    assert news["proxy"] and news["price_src_intraday"] == "spot"
    assert news["expiry"] == MAR and news["n_base"] == 0 and news["n_intraday"] == 1
    assert news["intraday_pnl"] == 10 * (103 - 101)
    assert news["cost"] == pytest.approx(0.0005 * 10 * (103 + 101))
    assert news["contracts_traded"] == news["fills"] == 2
    tomorrow = day(res, "strategy", dates[1])
    assert tomorrow["n_prev"] == tomorrow["fut_pnl_overnight"] == 0
    assert tomorrow["price_src_overnight"] == ""
    metrics = res["metrics"].query("period == 'full' and strategy == 'strategy'").iloc[0]
    assert metrics["intraday_trade_days"] == 1 and metrics["intraday_real_trade_days"] == 0


def test_proxy_fallback_never_crosses_contracts(conn):
    put_spot(conn, [("2023-03-06", 100, 100), ("2023-03-07", 101, 102), ("2023-03-08", 103, 104)])
    # CONT는 3/9 만기까지 3월물(가격 크게 다름) → 4월물 가격으로 쓰면 안 된다.
    put_fut(conn, "CONT", MAR, [("2023-03-06", 500, 500), ("2023-03-07", 600, 600), ("2023-03-08", 700, 700)])
    # 4월물은 3/8에만 있음 → 3/7 당일분은 현물, 3/7 종가→3/8 시가 이월분도 현물(혼합 금지)
    put_fut(conn, "A11T4000", APR, [("2023-03-08", 900, 950)])
    put_sig(conn, [("2023-03-06", 0, 0, 0, 0), ("2023-03-07", 0, 0, 0, 10), ("2023-03-08", 0, 0, 0, 10)])
    res = backtest.run_backtest(conn, CFG, "2023-03-06", "2023-03-08")

    d7 = day(res, "strategy", "2023-03-07")
    assert d7["price_src_intraday"] == "spot" and d7["proxy"]
    assert d7["fut_pnl_intraday"] == pytest.approx(-10 * 10 * (102 - 101))
    assert d7["cost"] == pytest.approx(0.0005 * 101 * 10 * 10)

    d8 = day(res, "strategy", "2023-03-08")
    assert d8["price_src_overnight"] == "spot"
    assert d8["fut_pnl_overnight"] == pytest.approx(-10 * 10 * (103 - 102))
    assert d8["price_src_intraday"] == "futures"
    assert d8["fut_pnl_intraday"] == pytest.approx(-10 * 10 * (950 - 900))
    m = res["metrics"]
    assert m[(m["period"] == "full") & (m["strategy"] == "strategy")].iloc[0]["proxy_days"] == 2
    assert m[(m["period"] == "full") & (m["strategy"] == "no_hedge")].iloc[0]["proxy_days"] == 0


def test_price_source_spot_uses_spot_everywhere(conn):
    put_spot(conn, [("2023-03-02", 100, 100), ("2023-03-03", 101, 103)])
    put_fut(conn, "CONT", MAR, [("2023-03-02", 500, 500), ("2023-03-03", 600, 650)])
    put_sig(conn, [("2023-03-03", 0, 0, 0, 20)])
    res = backtest.run_backtest(conn, CFG, "2023-03-03", "2023-03-03", price_source="spot")
    d = day(res, "strategy", "2023-03-03")
    assert d["fut_pnl_intraday"] == pytest.approx(-20 * 10 * 2)
    assert d["cost"] == pytest.approx(0.0005 * 101 * 10 * 20)
    assert d["price_src_intraday"] == "spot"


def test_null_n_target_and_missing_signal_hold_position(conn):
    dates = ["2023-03-02", "2023-03-03", "2023-03-06"]
    put_spot(conn, [(d, 100, 100) for d in ["2023-02-28"] + dates])
    put_fut(conn, "CONT", MAR, [(d, 100, 100) for d in ["2023-02-28"] + dates])
    # 3/3은 spot_missing(N_target NULL), 3/6은 신호 행 없음
    put_sig(conn, [("2023-03-02", 0.4, 0, 0, 40), ("2023-03-03", None, 0, 0, None)])
    res = backtest.run_backtest(conn, CFG, "2023-03-02", "2023-03-06")
    for d in ("2023-03-03", "2023-03-06"):
        for s in ("strategy", "h_base_only"):
            r = day(res, s, d)
            assert r["n"] == 40 and r["fills"] == 0 and r["cost"] == 0 and r["signal_hold"]


def test_h_base_only_band(conn):
    dates = ["2023-03-02", "2023-03-03", "2023-03-06", "2023-03-07", "2023-03-08"]
    put_spot(conn, [(d, 100, 100) for d in ["2023-02-28"] + dates])
    h = [0.30, 0.35, 0.45, 0.50, 0.34]
    # strategy N_target는 h_base 단독과 다르게 둔다(전략은 N_target 그대로 사용).
    put_sig(conn, [(d, hm, 0.9, 0.9, 90) for d, hm in zip(dates, h)])
    res = backtest.run_backtest(conn, CFG, dates[0], dates[-1])
    got = [int(day(res, "h_base_only", d)["n"]) for d in dates]
    assert got == [30, 30, 45, 45, 34]
    assert all(int(day(res, "strategy", d)["n"]) == 90 for d in dates)


def test_metrics_and_signal_stats(conn):
    dates = ["2023-03-02", "2023-03-03", "2023-03-06", "2023-03-07"]
    put_spot(conn, [("2023-02-28", 100, 100), ("2023-03-02", 110, 110), ("2023-03-03", 99, 99), ("2023-03-06", 104.5, 104.5), ("2023-03-07", 105, 105)])
    put_sig(
        conn,
        [
            ("2023-03-02", 0.1, 0.2, 0.2, 0),  # h_news>0, 상승일, h_news>h_base
            ("2023-03-03", 0.1, 0.3, 0.3, 0),  # h_news>0, 하락일
            ("2023-03-06", 0.5, 0.0, 0.0, 0),
            ("2023-03-07", 0.5, 0.0, 0.0, 0),
        ],
    )
    res = backtest.run_backtest(conn, CFG, dates[0], dates[-1])
    m = res["metrics"]
    full = m[(m["period"] == "full") & (m["strategy"] == "no_hedge")].iloc[0]
    assert full["total_return"] == pytest.approx(0.05)
    assert full["max_drawdown"] == pytest.approx(99 / 110 - 1)
    assert full["worst_day"] == pytest.approx(99 / 110 - 1)
    assert full["worst_day_date"] == "2023-03-03"
    # 기간 분할: 학습(~3/6), 검증(3/7~) 기간 시작 자산은 직전일 자산
    tr = m[(m["period"] == "train") & (m["strategy"] == "no_hedge")].iloc[0]
    va = m[(m["period"] == "validation") & (m["strategy"] == "no_hedge")].iloc[0]
    assert tr["total_return"] == pytest.approx(0.045)
    assert va["total_return"] == pytest.approx(105 / 104.5 - 1)
    assert tr["days"] == 3 and va["days"] == 1

    st = res["signal_stats"].set_index("period")
    assert st.loc["full", "h_news_pos_days"] == 2
    assert st.loc["full", "h_news_pos_up_days"] == 1
    assert st.loc["full", "h_news_gt_h_base_days"] == 2
    assert st.loc["validation", "h_news_pos_days"] == 0
    assert math.isnan(st.loc["validation", "h_news_pos_up_share"])


def test_write_report(conn, tmp_path):
    put_spot(conn, [("2023-03-02", 100, 100), ("2023-03-03", 101, 102)])
    put_sig(conn, [("2023-03-03", 0.2, 0, 0, 20)])
    res = backtest.run_backtest(conn, CFG, "2023-03-03", "2023-03-03")
    path = backtest.write_report(res, tmp_path / "out")
    text = path.read_text(encoding="utf-8")
    assert "성과 지표" in text and "무헤지" in text
    assert len(pd.read_csv(tmp_path / "out" / "daily.csv")) == 3
    assert (tmp_path / "out" / "metrics.csv").exists()


def test_zero_volume_monthly_bar_does_not_replace_continuous_bar(conn):
    day = "2023-03-06"
    put_fut(conn, "CONT", MAR, [(day, 201, 202)])
    put_fut(conn, "MONTHLY", MAR, [(day, 100, 100)])
    conn.execute("UPDATE futures_daily SET volume = 0 WHERE fut_code = 'MONTHLY'")
    assert backtest._load_futures(conn, day, day) == {(day, MAR): {"open": 201, "close": 202}}
    conn.execute("UPDATE futures_daily SET volume = 1, open = 0 WHERE fut_code = 'MONTHLY'")
    assert backtest._load_futures(conn, day, day) == {(day, MAR): {"open": 201, "close": 100}}


def test_gkg_backtest_cli_requires_current_source_signals(conn):
    day = "2023-03-06"
    with pytest.raises(ValueError, match=day):
        backtest._check_saved_signals(conn, {}, day, day)
    conn.execute("INSERT INTO signals_daily (date, flags) VALUES (?, 'gdelt_missing')", (day,))
    with pytest.raises(ValueError, match=day):
        backtest._check_saved_signals(conn, {}, day, day)
    conn.execute("UPDATE signals_daily SET flags = 'gdelt_gkg,gdelt_missing' WHERE date = ?", (day,))
    with pytest.raises(ValueError, match="현행 전략 신호 누락"):
        backtest._check_saved_signals(conn, {}, day, day)
    conn.execute("UPDATE signals_daily SET N_intraday = 0 WHERE date = ?", (day,))
    backtest._check_saved_signals(conn, {}, day, day)


def test_invalid_price_source(conn):
    with pytest.raises(ValueError):
        backtest.run_backtest(conn, CFG, "2023-03-03", "2023-03-03", price_source="bad")
