"""7주차 삼성전자 동적 헤지: 저장된 신호를 선물 매도 주문으로 바꾸는 전략과 백테스트 연결."""

import importlib.util
import json
from datetime import date, datetime, timedelta

import pytest

from alt_hedge.db import init_db, load_trade_signal
from app.config import BACKEND_DIR
from strategy_base.manifest import Manifest
from strategy_base.models import Bar, Context, DecisionResult, IntentKind, Lot, Side

FOLDER = BACKEND_DIR / "strategies" / "week07_samsung_dynamic_hedge"
DAY = datetime(2026, 12, 11, 0, 0)


def load(db_path):
    manifest = Manifest.model_validate(json.loads((FOLDER / "manifest.json").read_text(encoding="utf-8")))
    spec = importlib.util.spec_from_file_location("week07_strategy", FOLDER / "strategy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Strategy(manifest.default_params(), db_path=db_path), manifest


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "h.db"
    conn = init_db(path)
    conn.execute(
        "INSERT INTO signals_daily (date, h_base, h_news, h_add, h, N_base, N_intraday, flags) "
        "VALUES ('2026-12-11', 0.6, 0.9, 0.1, 0.7, 60, 10, 'gdelt_gkg')"
    )
    conn.commit()
    conn.close()
    return path


def ctx(strategy, at, *, lots=(), state=None, open_orders=()):
    now = DAY.replace(hour=at[0], minute=at[1])
    bar = Bar(now - timedelta(minutes=5), 100, 100, 100, 1, 100)
    return Context(now=now, bars=[bar], params=strategy.params, lots=lots, state=state or {}, open_orders=open_orders)


def test_manifest_is_alt_hedge_strategy():
    _, manifest = load(None)
    assert manifest.backtest_engine == "alt_hedge"
    assert manifest.bar.unit == "minute"
    assert manifest.instruments[0].code == "A1171000"


def test_load_trade_signal_returns_none_without_row(db_path):
    assert load_trade_signal(db_path, "2026-12-10") is None
    assert load_trade_signal(db_path, "2026-12-11")["N_base"] == 60


def test_before_entry_time_does_nothing(db_path):
    strategy, _ = load(db_path)
    assert not strategy.on_bar(ctx(strategy, (9, 0))).orders


def test_entry_sells_base_and_add(db_path):
    strategy, _ = load(db_path)
    out = strategy.on_bar(ctx(strategy, (9, 5)))
    assert [(o.side, o.quantity, o.entry_id, o.kind) for o in out.orders] == [
        (Side.SELL, 60, "base-2026-12-11", IntentKind.ENTRY),
        (Side.SELL, 10, "add-2026-12-11", IntentKind.ENTRY),
    ]
    assert out.state["entered"] == "2026-12-11"
    assert out.decisions[0].result == DecisionResult.SELL


def test_entered_day_does_not_repeat(db_path):
    strategy, _ = load(db_path)
    out = strategy.on_bar(ctx(strategy, (9, 10), state={"entered": "2026-12-11"}))
    assert not out.orders


def test_base_is_reduced_to_target(db_path):
    strategy, _ = load(db_path)
    lots = [Lot("base-2026-12-10", Side.SELL, 70, 100.0)]
    out = strategy.on_bar(ctx(strategy, (9, 5), lots=lots))
    exits = [o for o in out.orders if o.kind == IntentKind.EXIT]
    assert [(o.side, o.quantity, o.entry_id) for o in exits] == [(Side.BUY, 10, "base-2026-12-10")]


def test_base_is_extended_by_difference(db_path):
    strategy, _ = load(db_path)
    lots = [Lot("base-2026-12-10", Side.SELL, 50, 100.0)]
    out = strategy.on_bar(ctx(strategy, (9, 5), lots=lots))
    assert (out.orders[0].side, out.orders[0].quantity) == (Side.SELL, 10)


def test_missing_signal_skips_and_keeps_position(tmp_path):
    path = tmp_path / "empty.db"
    init_db(path).close()
    strategy, _ = load(path)
    out = strategy.on_bar(ctx(strategy, (9, 5)))
    assert not out.orders and out.decisions[0].result == DecisionResult.SKIP


def test_exit_time_covers_only_add_lot(db_path):
    strategy, _ = load(db_path)
    lots = [Lot("base-2026-12-11", Side.SELL, 60, 100.0), Lot("add-2026-12-11", Side.SELL, 10, 100.0)]
    out = strategy.on_bar(ctx(strategy, (15, 20), lots=lots))
    assert [(o.side, o.quantity, o.entry_id) for o in out.orders] == [(Side.BUY, 10, "add-2026-12-11")]


def test_describe_explains_basis_holdings_and_flags(db_path):
    conn = init_db(db_path)
    conn.execute("UPDATE signals_daily SET sigma_prev=0.4, sigma_target=0.16, p_T=0.9, p_V=0.8, flags='band_hold'")
    conn.commit()
    conn.close()
    strategy, _ = load(db_path)
    lots = [Lot("base-2026-12-10", Side.SELL, 50, 100.0)]
    sections = {s["title"]: s for s in strategy.describe(ctx(strategy, (9, 5), lots=lots))["sections"]}
    assert sections["뉴스 경보 근거"]["headline"] == "경보 발동"
    assert ["보유(운용 기록)", "50계약 매도"] in sections["보유 대비 목표"]["rows"]
    assert ["목표 (기본+추가)", "70계약 매도"] in sections["보유 대비 목표"]["rows"]
    assert sections["보유 대비 목표"]["headline"] == "20계약 더 매도"
    assert sections["신호 상태"]["rows"][0][0] == "band_hold"
    assert ["전일 변동성 σ(연율)", "40.0%"] in sections["기본 헤지 근거"]["rows"]


def test_describe_includes_recent_h_chart(db_path):
    conn = init_db(db_path)
    conn.execute("INSERT INTO signals_daily (date, h_base, h_news, h, N_base, N_intraday) VALUES ('2026-12-10', 0.5, 0.0, 0.5, 50, 0)")
    conn.execute("INSERT INTO signals_daily (date, h_base, h_news, h, N_base, N_intraday) VALUES ('2026-12-12', 0.1, 0.0, 0.1, 10, 0)")
    conn.commit()
    conn.close()
    strategy, _ = load(db_path)
    chart = strategy.describe(ctx(strategy, (9, 5)))["chart"]
    assert chart["x"] == ["2026-12-10", "2026-12-11"]
    assert [item["name"] for item in chart["series"]] == ["최종 h", "기본 목표비율 h_base", "뉴스 경보 h_news"]
    assert chart["series"][0]["values"] == [0.5, 0.7]


def test_describe_uses_account_net_for_holding(db_path):
    strategy, _ = load(db_path)
    base = ctx(strategy, (9, 5))
    from dataclasses import replace

    sections = {s["title"]: s for s in strategy.describe(replace(base, account_net=-65))["sections"]}
    assert ["계좌 보유", "65계약 매도"] in sections["보유 대비 목표"]["rows"]
    assert sections["보유 대비 목표"]["headline"] == "5계약 더 매도"
    after = {s["title"]: s for s in strategy.describe(replace(ctx(strategy, (15, 30)), account_net=-70))["sections"]}
    assert after["보유 대비 목표"]["headline"] == "10계약 환매수"


def test_describe_without_signal_shows_previous_signal_and_holding(db_path):
    strategy, _ = load(db_path)
    from dataclasses import replace

    today = replace(ctx(strategy, (9, 5)), now=datetime(2026, 12, 12, 9, 5), account_net=-60)
    sections = {s["title"]: s for s in strategy.describe(today)["sections"]}
    assert sections["헤지 신호"]["headline"] == "오늘 신호 없음 · 포지션 유지"
    assert ["직전 신호 일자", "2026-12-11"] in sections["헤지 신호"]["rows"]
    assert sections["보유 현황"]["headline"] == "60계약 매도"
    assert "오늘 작업 상태" in sections
