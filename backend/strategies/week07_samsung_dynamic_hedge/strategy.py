from datetime import time
from pathlib import Path

from alt_hedge.config import load_config
from alt_hedge.db import load_job_runs, load_recent_signals, load_trade_signal
from strategy_base.interface import BaseStrategy
from strategy_base.models import (
    Context,
    Decision,
    DecisionResult,
    IntentKind,
    OrderIntent,
    Side,
    StrategyOutput,
)

BASE_PREFIX = "base-"
ADD_PREFIX = "add-"
CHART_DAYS = 60

# alt_hedge `signals_daily.flags` 값의 화면 설명. 의미는 backend/alt_hedge/README.md의 flags 표를 따른다.
FLAG_TEXT = {
    "spot_missing": "직전 종가 없음 · 기본 보류, 추가 0",
    "mkt_warmup": "변동성 미확정 · 기본 유지, 추가 0",
    "gdelt_missing": "뉴스 미수집 · 경보 0",
    "gdelt_zero": "뉴스 기사 0건",
    "gdelt_na": "뉴스 경보 계산 불가 · 경보 0",
    "cb_score_missing": "성명서 점수 없음 · 참고값 0",
    "band_hold": "직전 대비 {band}p 미만 변화 · 기본 유지",
}


class Strategy(BaseStrategy):
    """삼성전자 동적 헤지. 현물 보유분은 전략 밖에 있고, 선물 매도 계약만 매매한다.

    - 거래일의 `N_base`(이월 기본 계약)와 `N_intraday`(장중 추가 계약)는 alt_hedge 장전 작업이 저장한 신호를 읽는다.
    - 진입 시각 이후 첫 봉에서 기본 계약을 `N_base`에 맞추고 추가 계약을 매도한다. 같은 날 한 번만 낸다.
    - 청산 시각 이후 첫 봉에서 추가 계약만 환매수한다. 기본 계약은 이월한다.
    """

    def __init__(self, params, db_path: str | Path | None = None):
        super().__init__(params)
        self._db_path = db_path

    def _signal(self, day: str) -> dict | None:
        return load_trade_signal(self._db_path or load_config()["db_path"], day)

    def on_bar(self, ctx: Context) -> StrategyOutput:
        entry_time = time.fromisoformat(self.params["entry_time"])
        exit_time = time.fromisoformat(self.params["exit_time"])
        day = ctx.now.date().isoformat()
        now = ctx.now.time()
        if now >= exit_time:
            return self._cover_add(ctx, day)
        if now < entry_time or ctx.open_orders or ctx.state.get("entered") == day:
            return StrategyOutput()

        signal = self._signal(day)
        if signal is None:
            return StrategyOutput(
                decisions=[Decision(ctx.now, DecisionResult.SKIP, "저장된 헤지 신호가 없어 포지션을 유지")],
                state={**ctx.state, "entered": day},
            )
        orders = self._base_orders(ctx, day, int(signal["N_base"]))
        add = int(signal["N_intraday"])
        if add > 0:
            orders.append(self._sell(f"{ADD_PREFIX}{day}", add, "장전 뉴스 경보 추가 헤지"))
        detail = {key: signal[key] for key in ("h_base", "h_news", "h_add", "h", "N_base", "N_intraday")}
        if orders:
            decision = Decision(ctx.now, DecisionResult.SELL if any(o.side == Side.SELL for o in orders) else DecisionResult.BUY, "신호 계약 수에 맞춰 조정", detail=detail)
        else:
            decision = Decision(ctx.now, DecisionResult.HOLD, "기본 계약 수가 같아 유지", detail=detail)
        return StrategyOutput(orders=orders, decisions=[decision], state={**ctx.state, "entered": day})

    def describe(self, ctx: Context):
        day = ctx.now.date().isoformat()
        signal = self._signal(day)
        chart = self._chart(day)
        if signal is None:
            return self._describe_without_signal(ctx, day, chart)
        cfg = load_config()
        pct = lambda value: "-" if value is None else f"{value * 100:.1f}%"  # noqa: E731
        num = lambda value: "-" if value is None else f"{value:.2f}"  # noqa: E731
        threshold = cfg.get("gdelt_tone_threshold", 0.75)
        band = cfg.get("rebalance_band", 0.10)
        flags = [flag for flag in (signal.get("flags") or "").split(",") if flag]
        base_held = sum(lot.quantity for lot in ctx.lots if lot.entry_id.startswith(BASE_PREFIX) and lot.side == Side.SELL)
        add_held = sum(lot.quantity for lot in ctx.lots if lot.entry_id.startswith(ADD_PREFIX) and lot.side == Side.SELL)
        # 계좌의 순포지션이 있으면 그 값을, 없으면 이번 운용의 기록을 보유로 본다. 매도는 양수 계약 수로 센다.
        held = -ctx.account_net if ctx.account_net is not None else base_held + add_held
        exit_done = ctx.now.time() >= time.fromisoformat(self.params["exit_time"])
        target = signal["N_base"] + (0 if exit_done else signal["N_intraday"])
        need = target - held
        held_text = f"{held}계약 매도" if held >= 0 else f"{-held}계약 매수"
        need_text = "추가 매매 없음" if need == 0 else (f"{need}계약 더 매도" if need > 0 else f"{-need}계약 환매수")
        alarm = signal["h_news"] is not None and signal["h_news"] > 0
        entered = ctx.state.get("entered") == day
        return {
            "sections": [
                {
                    "title": "헤지 신호",
                    "headline": f"기본 {signal['N_base']}계약 + 추가 {signal['N_intraday']}계약 매도",
                    "tone": "sell" if signal["N_base"] + signal["N_intraday"] else "neutral",
                    "rows": [
                        ["기본 목표비율 h_base", pct(signal["h_base"])],
                        ["뉴스 경보 h_news", pct(signal["h_news"])],
                        ["장중 추가 h_add", pct(signal["h_add"])],
                        ["최종 h", pct(signal["h"])],
                    ],
                },
                {
                    "title": "기본 헤지 근거",
                    "headline": f"1 - 목표 / 전일 = {pct(signal['h_base'])}",
                    "tone": "neutral",
                    "rows": [
                        ["전일 변동성 σ(연율)", pct(signal["sigma_prev"])],
                        ["목표 변동성 σ(연율)", pct(signal["sigma_target"])],
                    ],
                },
                {
                    "title": "뉴스 경보 근거",
                    "headline": "경보 발동" if alarm else "경보 없음",
                    "tone": "sell" if alarm else "neutral",
                    "rows": [
                        ["톤 급락 순위 p_T", num(signal["p_T"])],
                        ["변동성 순위 p_V", num(signal["p_V"])],
                        ["경보 기준(p_T 초과)", f"{threshold:.2f}"],
                    ],
                },
                {
                    "title": "보유 대비 목표",
                    "headline": need_text,
                    "tone": "neutral" if need == 0 else ("sell" if need > 0 else "buy"),
                    "rows": [
                        ["계좌 보유" if ctx.account_net is not None else "보유(운용 기록)", held_text],
                        ["목표 (기본+추가)", f"{target}계약 매도"],
                        ["내역 기본 / 추가", f"{signal['N_base']} / {target - signal['N_base']}계약"],
                        ["미체결 주문", f"{len(ctx.open_orders)}건"],
                        ["오늘 진입", "완료" if entered else "대기"],
                        ["추가 계약 환매수", self.params["exit_time"]],
                    ],
                },
                {
                    "title": "신호 상태",
                    "headline": "정상" if not flags else f"{len(flags)}개 표시",
                    "tone": "neutral",
                    "rows": [[flag, FLAG_TEXT.get(flag, "설명 없음").format(band=pct(band))] for flag in flags],
                },
            ],
            **({"chart": chart} if chart else {}),
        }

    def _describe_without_signal(self, ctx: Context, day: str, chart: dict | None):
        """오늘 신호가 없을 때. 매매는 하지 않고 포지션을 유지하므로 직전 신호·계좌 보유·작업 상태를 보여 준다."""
        pct = lambda value: "-" if value is None else f"{value * 100:.1f}%"  # noqa: E731
        previous = (load_recent_signals(self._db_path or load_config()["db_path"], day, 1) or [None])[-1]
        jobs = load_job_runs(self._db_path or load_config()["db_path"], day)
        held = -ctx.account_net if ctx.account_net is not None else sum(
            lot.quantity for lot in ctx.lots if lot.side == Side.SELL
        )
        held_text = f"{held}계약 매도" if held >= 0 else f"{-held}계약 매수"
        failed = [job for job in jobs if job["status"] == "failed"]
        sections = [
            {
                "title": "헤지 신호",
                "headline": "오늘 신호 없음 · 포지션 유지",
                "tone": "neutral",
                "rows": [
                    ["직전 신호 일자", previous["date"] if previous else "-"],
                    ["직전 최종 h", pct(previous["h"]) if previous else "-"],
                    ["직전 기본 계약", f"{previous['N_base']}계약" if previous and previous["N_base"] is not None else "-"],
                ],
            },
            {
                "title": "보유 현황",
                "headline": held_text,
                "tone": "neutral",
                "rows": [
                    ["계좌 보유" if ctx.account_net is not None else "보유(운용 기록)", held_text],
                    ["미체결 주문", f"{len(ctx.open_orders)}건"],
                ],
            },
            {
                "title": "오늘 작업 상태",
                "headline": "작업 실패 있음" if failed else ("기록 없음" if not jobs else "작업 기록"),
                "tone": "neutral",
                "rows": [[job["step"], job["status"]] for job in jobs]
                or [["신호", "장전 작업이 아직 신호를 저장하지 않았습니다"]],
            },
        ]
        return {"sections": sections, **({"chart": chart} if chart else {})}

    def _chart(self, day: str) -> dict | None:
        """최근 거래일의 최종 h와 h를 정하는 두 비율(h_base·h_news) 추이. 저장된 신호가 없으면 `None`."""
        rows = load_recent_signals(self._db_path or load_config()["db_path"], day, CHART_DAYS)
        if not rows:
            return None
        return {
            "title": f"최근 {len(rows)}거래일 헤지 비율 추이",
            "x": [row["date"] for row in rows],
            "series": [
                {"name": "최종 h", "values": [row["h"] for row in rows]},
                {"name": "기본 목표비율 h_base", "values": [row["h_base"] for row in rows]},
                {"name": "뉴스 경보 h_news", "values": [row["h_news"] for row in rows]},
            ],
        }

    # ---- 주문 만들기 ----

    def _sell(self, entry_id: str, quantity: int, reason: str) -> OrderIntent:
        return OrderIntent(
            side=Side.SELL,
            quantity=quantity,
            kind=IntentKind.ENTRY,
            entry_id=entry_id,
            reason=reason,
            valid_bars=self.params["order_valid_bars"],
        )

    def _base_orders(self, ctx: Context, day: str, target: int) -> list[OrderIntent]:
        base_lots = [lot for lot in ctx.lots if lot.entry_id.startswith(BASE_PREFIX) and lot.side == Side.SELL]
        held = sum(lot.quantity for lot in base_lots)
        if target > held:
            return [self._sell(f"{BASE_PREFIX}{day}", target - held, "기본 헤지 계약 확대")]
        orders: list[OrderIntent] = []
        excess = held - target
        for lot in base_lots:
            if excess <= 0:
                break
            quantity = min(lot.quantity, excess)
            orders.append(
                OrderIntent(
                    side=Side.BUY,
                    quantity=quantity,
                    kind=IntentKind.EXIT,
                    entry_id=lot.entry_id,
                    reason="기본 헤지 계약 축소",
                )
            )
            excess -= quantity
        return orders

    def _cover_add(self, ctx: Context, day: str) -> StrategyOutput:
        if ctx.open_orders:
            return StrategyOutput()
        orders = [
            OrderIntent(
                side=Side.BUY,
                quantity=lot.quantity,
                kind=IntentKind.EXIT,
                entry_id=lot.entry_id,
                reason="장중 추가 헤지 종가 청산",
            )
            for lot in ctx.lots
            if lot.entry_id.startswith(ADD_PREFIX) and lot.side == Side.SELL
        ]
        return StrategyOutput(orders=orders)
