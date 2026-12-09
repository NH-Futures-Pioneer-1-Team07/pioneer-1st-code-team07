"""7주차 삼성전자 동적 헤지 백테스트. `alt_hedge`가 저장한 일별 신호와 가격으로 계산하고, 결과를 다른 전략과 같은 실행 기록 형식으로 남긴다.

- 결과(순손익·자산 곡선·낙폭·수익률)는 선물 계좌 기준이다. 초기자금은 선물 계좌 자금이고 순손익은 선물 매도 손익에서 거래비용을 뺀 값이다.
- 현물 1,000주 보유 손익은 결과에 넣지 않고 `comparison`에서 현물 손익과 합계 손익으로 따로 보여준다.
- 체결 모형은 `docs/strategies/week07_samsung_dynamic_hedge.md`를 따른다. 09:05에 시가로 기본 계약을 조정하고 추가 계약을 매도하며 15:20에 종가로 추가 계약을 환매수한다.
"""

from collections.abc import Callable
from datetime import date, datetime
from typing import Any

import pandas as pd

from alt_hedge import backtest as alt_backtest
from alt_hedge.collect import futures as fut_mod
from alt_hedge.db import connect, init_db
from app.records.store import KST, RunRecorder

ENTRY_CLOCK = "09:05:00"
EXIT_CLOCK = "15:20:00"
CLOSE_CLOCK = "15:30:00"


def signal_range(cfg: dict[str, Any]) -> tuple[date, date] | None:
    """백테스트할 수 있는 기간. 현행 신호(계약 수 포함)와 현물 종가가 모두 있는 첫 날과 마지막 날."""
    conn = init_db(cfg["db_path"])
    try:
        row = conn.execute(
            "SELECT min(s.date), max(s.date) FROM signals_daily s JOIN market_daily m ON m.date = s.date "
            "WHERE s.N_base IS NOT NULL AND s.N_intraday IS NOT NULL AND m.spot_close IS NOT NULL"
        ).fetchone()
    finally:
        conn.close()
    if row is None or row[0] is None:
        return None
    first = max(date.fromisoformat(row[0]), date.fromisoformat(str(cfg.get("backtest_start", row[0]))))
    last = date.fromisoformat(row[1])
    return (first, last) if first <= last else None


def describe_assumptions(cfg: dict[str, Any]) -> dict[str, Any]:
    """다른 전략의 실행 기록과 같은 모양으로 쓴 비용·체결 가정."""
    return {
        "fee": {
            "rate": float(cfg.get("cost_rate", alt_backtest.DEFAULT_COST_RATE)),
            "basis": "체결대금(체결가 × 거래승수 × 수량)",
            "source": "alt_hedge/config.yaml의 cost_rate(편도)",
        },
        "slippage": {"ticks": 0, "tick_size": None, "direction": "없음(일별 시가·종가로 체결)"},
        "fill": {
            "on_bar": "09:05 거래일 시가로 기본 계약을 조정하고 추가 계약을 매도. 15:20 거래일 종가로 추가 계약을 환매수",
            "on_price": "장중 가격 판단 없음",
            "intrabar_path": "일별 시가·종가만 사용. 선물 가격이 없는 구간은 현물로 대용",
        },
        "margin": "증거금과 주문가능수량을 제한하지 않음",
    }


def _at(day: str, clock: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=KST)


def run(
    recorder: RunRecorder,
    cfg: dict[str, Any],
    start: date,
    end: date,
    initial_capital: float,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    start_s, end_s = start.isoformat(), end.isoformat()
    conn = connect(cfg["db_path"])
    try:
        alt_backtest._check_saved_signals(conn, cfg, start_s, end_s)
        outcome = alt_backtest.run_backtest(conn, cfg, start_s, end_s)
        futures = alt_backtest._load_futures(conn, start_s, end_s)
        spot_rows = alt_backtest._load_spot(conn, start_s, end_s)
        spot = {day: (o, c) for day, o, c in spot_rows}
    finally:
        conn.close()
    daily: pd.DataFrame = outcome["daily"]
    params = outcome["params"]
    mult = int(params["contract_multiplier"])
    rate = float(params["cost_rate"])
    mine = daily[daily["strategy"] == "strategy"].reset_index(drop=True)

    def price(day: str, expiry: str, field: str) -> float:
        found = futures.get((day, expiry), {}).get(field)
        if found is not None:
            return float(found)
        open_, close = spot[day]
        return float(close if field == "close" or open_ is None else open_)

    equity = initial_capital
    peak, max_dd, max_dd_rate = equity, 0.0, 0.0
    curve: list[dict[str, Any]] = []
    trades = wins = losses = 0
    fee_total = 0.0
    for index, row in mine.iterrows():
        day = str(row["date"])
        expiry = str(row["expiry"])
        base, prev, add = int(row["n_base"]), int(row["n_prev"]), int(row["n_intraday"])
        opened = price(day, expiry, "open") if expiry and (base or add or prev) else None
        detail = {k: (None if pd.isna(row[k]) else float(row[k])) for k in ("h_base", "h_news", "h_add", "h") if k in row}
        detail.update(n_base=base, n_intraday=add, contract=row["contract"] or None)
        orders: list[tuple[str, int, str, str]] = []
        if row["roll"] and prev:
            orders.append(("buy", prev, f"base-{day}-roll-out", "월물 롤: 구 월물 기본 계약 청산"))
            if base:
                orders.append(("sell", base, f"base-{day}", "월물 롤: 새 월물 기본 계약 진입"))
        elif base > prev:
            orders.append(("sell", base - prev, f"base-{day}", "기본 헤지 계약 확대"))
        elif base < prev:
            orders.append(("buy", prev - base, f"base-{day}", "기본 헤지 계약 축소"))
        if add:
            orders.append(("sell", add, f"add-{day}", "장전 뉴스 경보 추가 헤지"))
        result = "sell" if any(side == "sell" for side, *_ in orders) else "buy" if orders else "hold"
        recorder.record(
            "decision",
            time=_at(day, ENTRY_CLOCK),
            result=result,
            reason="신호 계약 수에 맞춰 조정" if orders else "기본 계약 수가 같아 유지",
            score=None,
            detail=detail,
            orders=[{"side": side, "quantity": quantity, "entry_id": entry_id} for side, quantity, entry_id, _ in orders],
        )
        for side, quantity, entry_id, reason in orders:
            fee = rate * opened * mult * quantity if opened else 0.0
            recorder.record(
                "fill", time=_at(day, ENTRY_CLOCK), side=side, quantity=quantity, price=opened, raw_price=opened,
                fee=fee, intent="entry" if side == "sell" else "exit",
                entry_id=entry_id, reason=reason, source="open",
            )
        if add:
            closed = price(day, expiry, "close")
            exit_fee = rate * closed * mult * add
            recorder.record(
                "fill", time=_at(day, EXIT_CLOCK), side="buy", quantity=add, price=closed, raw_price=closed,
                fee=exit_fee, intent="exit", entry_id=f"add-{day}", reason="장중 추가 헤지 종가 청산", source="close",
            )
            gross, fee = float(row["intraday_pnl"]), float(row["intraday_cost"])
            recorder.record(
                "trade", time=_at(day, EXIT_CLOCK), entry_id=f"add-{day}", side="sell", quantity=add,
                entry_price=opened, exit_price=closed, gross_pnl=gross, fee=fee, net_pnl=gross - fee,
                opened_at=_at(day, ENTRY_CLOCK).isoformat(),
            )
            trades += 1
            wins, losses = wins + (gross - fee > 0), losses + (gross - fee <= 0)
        fee_total += float(row["cost"])
        equity += float(row["fut_pnl"]) - float(row["cost"])
        peak = max(peak, equity)
        max_dd, max_dd_rate = max(max_dd, peak - equity), max(max_dd_rate, (peak - equity) / peak if peak > 0 else 0.0)
        curve.append({"time": _at(day, CLOSE_CLOCK).isoformat(), "equity": equity})
        recorder.record(
            "event", time=_at(day, CLOSE_CLOCK), text="일별 요약", day=day, equity=equity,
            net_pnl=equity - initial_capital, trades=trades, n_base=base, n_intraday=add,
            spot_pnl=float(row["spot_pnl"]), fut_pnl=float(row["fut_pnl"]), cost=float(row["cost"]),
        )
        if on_progress:
            on_progress(index + 1, len(mine))

    net = equity - initial_capital
    # 현물 평가액은 시작 직전 거래일 종가 × 보유 주식 수이며, 수익률을 현물 기준으로 볼 때의 분모다.
    before = [close for day, _, close in spot_rows if day < start_s]
    spot_value = before[-1] * float(cfg.get("shares_held", 1000)) if before else None
    total_net = float(mine["total_pnl"].sum())  # 현물 손익 + 선물 손익 - 비용
    comparison = {
        "strategy": {
            "label": "현재 전략 (h_base + 뉴스 경보)",
            "net_pnl": total_net,
            "return_rate": total_net / initial_capital if initial_capital else None,
            "fee": fee_total,
            "spot_pnl": float(mine["spot_pnl"].sum()),
            "fut_pnl": float(mine["fut_pnl"].sum()),
        }
    }
    for name in ("no_hedge", "h_base_only"):
        sub = daily[daily["strategy"] == name]
        total = float(sub["total_pnl"].sum())
        comparison[name] = {
            "label": alt_backtest.STRATEGY_LABELS[name],
            "net_pnl": total,
            "return_rate": total / initial_capital,
            "fee": float(sub["cost"].sum()),
            "spot_pnl": float(sub["spot_pnl"].sum()),
            "fut_pnl": float(sub["fut_pnl"].sum()),
        }
    return {
        "initial_capital": initial_capital,
        "final_equity": equity,
        "gross_pnl": net + fee_total,
        "fee": fee_total,
        "net_pnl": net,
        "return_rate": net / initial_capital if initial_capital else None,
        "trade_count": trades,
        "win_count": int(wins),
        "loss_count": int(losses),
        "max_drawdown": max_dd,
        "max_drawdown_rate": max_dd_rate,
        "days": len(mine),
        "bars": 0,
        "equity_curve": curve,
        "comparison": comparison,
        "spot_value": spot_value,
        "note": "순손익은 선물 매도 손익에서 거래비용을 뺀 선물 계좌 기준이다. 현물 손익을 더한 합계는 comparison에 있다. trade_count는 장중 추가 헤지의 왕복 건수다.",
    }
