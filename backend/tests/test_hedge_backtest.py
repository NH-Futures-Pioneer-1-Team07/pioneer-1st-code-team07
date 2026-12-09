"""7주차 동적 헤지 백테스트: 저장된 신호·가격을 실행 기록 형식으로 남긴다."""

from datetime import date
from pathlib import Path

import pytest

from alt_hedge.db import init_db
from app.records.store import RunStore
from app.runners import hedge_backtest

CFG = {
    "shares_held": 1000,
    "contract_multiplier": 10,
    "rebalance_band": 0.10,
    "intraday_cap_ratio": 0.20,
    "roll_days_before_expiry": 2,
    "cost_rate": 0.0005,
    "backtest_start": "2026-12-01",
    "backtest_end": "2026-12-09",
    "backtest_valid_start": "2026-12-07",
    "backtest_valid_end": "2026-12-09",
}
DAYS = ["2026-12-07", "2026-12-08", "2026-12-09"]


@pytest.fixture
def cfg(tmp_path):
    path = tmp_path / "h.db"
    conn = init_db(path)
    conn.execute("INSERT INTO market_daily VALUES ('2026-12-04', 100, 100)")
    conn.executemany(
        "INSERT INTO market_daily VALUES (?, ?, ?)", [(d, 100 + i, 101 + i) for i, d in enumerate(DAYS)]
    )
    for i, (d, base, add) in enumerate(zip(DAYS, (50, 60, 60), (0, 10, 0))):
        conn.execute(
            "INSERT INTO signals_daily (date, h_base, h_news, h_add, h, N_base, N_intraday, flags) "
            "VALUES (?, 0.5, 0.0, 0, 0.5, ?, ?, 'gdelt_gkg')",
            (d, base, add),
        )
    conn.commit()
    conn.close()
    return {**CFG, "db_path": str(path)}


def test_signal_range_needs_current_signals_and_spot(cfg):
    cfg = {**cfg, "backtest_start": "2026-12-01"}
    assert hedge_backtest.signal_range(cfg) == (date(2026, 12, 7), date(2026, 12, 9))


def test_run_records_fills_trade_and_result(cfg, tmp_path):
    store = RunStore(Path(tmp_path / "runs"))
    recorder = store.start_run(
        strategy_id="week07_samsung_dynamic_hedge", strategy_name="x", mode="backtest",
        instrument={}, params={}, period={}, initial_capital=100_000_000,
        assumptions=hedge_backtest.describe_assumptions(cfg),
    )
    result = hedge_backtest.run(recorder, cfg, date(2026, 12, 7), date(2026, 12, 9), 100_000_000)
    assert result["days"] == 3
    assert result["trade_count"] == 1
    assert len(result["equity_curve"]) == 3
    assert set(result["comparison"]) == {"no_hedge", "h_base_only", "strategy"}
    strategy = result["comparison"]["strategy"]
    assert result["net_pnl"] == pytest.approx(strategy["fut_pnl"] - strategy["fee"])  # 결과는 선물 계좌 기준
    assert strategy["net_pnl"] == pytest.approx(strategy["spot_pnl"] + strategy["fut_pnl"] - strategy["fee"])
    assert result["final_equity"] == pytest.approx(100_000_000 + result["net_pnl"])
    for row in result["comparison"].values():
        assert row["spot_pnl"] + row["fut_pnl"] - row["fee"] == pytest.approx(row["net_pnl"])
    assert result["comparison"]["no_hedge"]["fut_pnl"] == 0
    assert result["spot_value"] == 100 * 1000  # 시작 직전 거래일(12-04) 종가 × 보유 주식 수
    kinds = [line["kind"] for line in store.read_journal("week07_samsung_dynamic_hedge", "backtest", recorder.run_id, limit=1000).items]
    assert kinds.count("trade") == 1 and kinds.count("decision") == 3


def test_service_runs_hedge_strategy_without_nh(cfg, tmp_path):
    from app.config import BACKEND_DIR, Settings
    from app.runners.service import BacktestRejected, BacktestService
    from strategy_base.registry import StrategyRegistry

    store = RunStore(Path(tmp_path / "runs"))
    settings = Settings(trading_env="mock", strategies_dir=BACKEND_DIR / "strategies", runs_dir=tmp_path / "runs")
    service = BacktestService(
        settings, StrategyRegistry(BACKEND_DIR / "strategies"), store, hedge_cfg=cfg, today=lambda: date(2026, 12, 10)
    )
    sid = "week07_samsung_dynamic_hedge"
    found = service.available_range(sid)
    assert (found["start"], found["end"]) == ("2026-12-07", "2026-12-09")
    with pytest.raises(BacktestRejected):
        service.start(sid, date(2026, 12, 1), date(2026, 12, 9), 100_000_000)
    run = service.start(sid, date(2026, 12, 7), date(2026, 12, 9), 100_000_000)
    service.join(10)
    saved = store.get_run(sid, "backtest", run["run_id"])
    assert saved["meta"]["status"] == "completed"
    assert saved["result"]["trade_count"] == 1
