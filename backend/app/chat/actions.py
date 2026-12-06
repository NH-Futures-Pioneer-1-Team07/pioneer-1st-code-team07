"""주문·전략 시작/종료·전체 청산. 먼저 확인할 문구를 만들어 두고, 사용자가 확인하면 실행한다."""

import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.chat.feed import SIDE_NAMES, Feed, FillWatcher
from app.chat.symbols import find_symbol, symbol_name
from app.config import Settings
from app.nh.client import NHClient
from app.nh.domestic.orders import place_order as place_domestic
from app.nh.errors import BusinessError, NHError
from app.nh.overseas.orders import place_order as place_overseas
from app.runners.overseas import has_keys
from app.runners.paper_service import PaperService, TradingRejected
from strategy_base.models import OrderType, Side
from strategy_base.registry import StrategyRegistry

logger = logging.getLogger(__name__)

MARKET_NAMES = {"domestic": "국내", "overseas": "해외"}
EXPIRES_SECONDS = 300
MAX_QUANTITY = 10  # 말을 잘못 알아들어 큰 주문이 나가는 것을 막는다


class ActionError(Exception):
    """요청을 받아들일 수 없다. 메시지는 사용자에게 그대로 보여 준다."""


@dataclass
class Pending:
    summary: str
    run: Callable[[], str]
    created: float = field(default_factory=time.monotonic)


class Actions:
    def __init__(
        self,
        settings: Settings,
        registry: StrategyRegistry,
        trading: PaperService,
        feed: Feed,
        watcher: FillWatcher,
        *,
        send_order: Callable[..., str] | None = None,
    ):
        self._settings = settings
        self._registry = registry
        self._trading = trading
        self._feed = feed
        self._watcher = watcher
        self._send_order = send_order or self._nh_order
        self._lock = threading.Lock()
        self._pending: dict[str, Pending] = {}

    # ---- 확인 문구 만들기 ----

    def propose_order(
        self, code: str, side: str, quantity: int, price: float | None
    ) -> dict[str, str]:
        """`price`가 없으면 시장가다."""
        self._require_mock()
        symbol = find_symbol(code)
        if symbol is None:
            raise ActionError(f"종목코드 {code}를 종목 마스터에서 찾지 못했습니다")
        if side not in ("buy", "sell"):
            raise ActionError("매수(buy)인지 매도(sell)인지 알려 주세요")
        if not 1 <= quantity <= MAX_QUANTITY:
            raise ActionError(f"수량은 1~{MAX_QUANTITY}계약이어야 합니다")
        if price is not None and price <= 0:
            raise ActionError("가격은 0보다 커야 합니다")
        if not has_keys(self._settings, symbol.market):
            raise ActionError(f"{MARKET_NAMES[symbol.market]} 모의계좌 인증 정보가 없습니다")
        order_side = Side(side)
        price_label = f"{price:,.10g} 지정가로" if price is not None else "시장가로"
        label = f"{symbol.name} ({symbol.code}) {quantity}계약을 {price_label} {SIDE_NAMES[order_side]}"
        summary = f"{label} 주문을 넣으시겠어요?"
        if symbol.code in self._running_codes():
            summary += "\n주의: 실행 중인 전략의 종목이라 전략의 주문과 섞일 수 있어요."

        def run() -> str:
            self._watcher.prepare()
            try:
                order_no = self._send_order(symbol.market, symbol.code, order_side, quantity, price)
            except BusinessError as error:
                return f"주문이 거부됐어요. ({error.code} {error.detail})"
            except NHError as error:
                return f"주문 결과를 확인하지 못했어요({type(error).__name__}). 계좌를 조회해 확인해 주세요."
            return f"네, 주문을 넣을게요.\n{label} 주문이 접수됐어요. (주문번호 {order_no}) 체결되면 알려 드릴게요."

        return self._add(summary, run)

    def propose_start(self, strategy_id: str, params: dict[str, Any] | None) -> dict[str, str]:
        self._require_mock()
        registered = self._registry.get(strategy_id)
        if registered is None:
            raise ActionError(f"전략 {strategy_id}를 찾을 수 없습니다")
        if self._trading.status().get("run"):
            raise ActionError("이미 실행 중인 전략이 있습니다. 전략은 한 번에 하나만 실행할 수 있습니다")
        name = registered.manifest.name
        extra = f" (파라미터 {params})" if params else ""
        summary = f"'{name}'의 모의매매를 시작하시겠어요?{extra}"

        def run() -> str:
            self._watcher.prepare()
            try:
                self._trading.start(strategy_id, params or None)
            except TradingRejected as rejected:
                return f"전략을 시작하지 못했어요. {rejected.message}"
            return f"네, '{name}'을(를) 시작했어요. 체결이 생기면 알려 드릴게요."

        return self._add(summary, run)

    def propose_stop(self) -> dict[str, str]:
        self._require_mock()
        status = self._trading.status()
        if not status.get("run"):
            raise ActionError("실행 중인 전략이 없습니다")
        name = status.get("strategy")
        run_id = status["run"]["run_id"]
        summary = f"실행 중인 '{name}'을(를) 종료하시겠어요?\n전략의 미체결 주문을 취소하고 보유분을 청산합니다."

        def run() -> str:
            self._watcher.prepare()
            current = self._trading.status().get("run")
            if not current or current["run_id"] != run_id:
                return f"'{name}'은(는) 이미 끝났어요. 실행 중인 전략을 다시 확인해 주세요."
            try:
                self._trading.stop()
            except TradingRejected as rejected:
                return f"전략을 종료하지 못했어요. {rejected.message}"
            return f"네, '{name}'을(를) 종료할게요. 끝나면 알려 드릴게요."

        return self._add(summary, run)

    def propose_liquidate(self) -> dict[str, str]:
        self._require_mock()
        markets = [m for m in MARKET_NAMES if has_keys(self._settings, m)]
        if not markets:
            raise ActionError("모의계좌 인증 정보가 없습니다")
        names = "·".join(MARKET_NAMES[m] for m in markets)
        summary = (
            f"{names} 모의계좌의 보유 종목을 모두 청산하시겠어요?\n"
            "미체결 주문을 모두 취소하고, 실행 중인 전략은 종료합니다."
        )

        def run() -> str:
            self._watcher.prepare()
            # 실행 중인 전략의 시장을 먼저 정리해야 다른 시장을 정리하는 동안 새 주문이 나가지 않는다.
            running = self._running_market()
            ordered = sorted(markets, key=lambda market: market != running)
            threading.Thread(target=self._liquidate, args=(ordered,), daemon=True).start()
            return "네, 전체 청산을 진행할게요. 결과가 나오면 알려 드릴게요."

        return self._add(summary, run)

    # ---- 확인·취소 ----

    def decide(self, action_id: str, approve: bool) -> tuple[str, str]:
        """(확인했던 문구, 결과 안내). 한 확인 문구는 한 번만 처리한다."""
        with self._lock:
            pending = self._pending.pop(action_id, None)
        if pending is None:
            raise ActionError("이미 처리했거나 없는 요청입니다")
        if not approve:
            return pending.summary, "알겠어요. 취소했어요."
        if time.monotonic() - pending.created > EXPIRES_SECONDS:
            return pending.summary, "확인 시간이 지났어요. 다시 요청해 주세요."
        self._require_mock()
        try:
            return pending.summary, pending.run()
        except Exception as error:
            logger.exception("채팅 요청 실행 실패")
            return pending.summary, f"처리하지 못했어요: {type(error).__name__}"

    # ---- 내부 ----

    def _add(self, summary: str, run: Callable[[], str]) -> dict[str, str]:
        action_id = uuid.uuid4().hex
        with self._lock:
            self._pending[action_id] = Pending(summary, run)
        return {"id": action_id, "summary": summary}

    def _require_mock(self) -> None:
        if self._settings.trading_env != "mock":
            raise ActionError("챗봇은 모의 환경(TRADING_ENV=mock)에서만 주문할 수 있습니다")

    def _running_codes(self) -> set[str]:
        run = self._trading.status().get("run")
        registered = self._registry.get(run["strategy_id"]) if run else None
        if registered is None:
            return set()
        instrument = registered.manifest.instruments[0]
        return {instrument.code or "", *(leg.code for leg in instrument.legs or [])}

    def _running_market(self) -> str | None:
        run = self._trading.status().get("run")
        registered = self._registry.get(run["strategy_id"]) if run else None
        return registered.manifest.instruments[0].market if registered else None

    def _nh_order(self, market: str, code: str, side: Side, quantity: int, price: float | None) -> str:
        client = NHClient(self._settings, market=market)
        place = place_overseas if market == "overseas" else place_domestic
        order_type = OrderType.MARKET if price is None else OrderType.LIMIT
        return place(client, code, side, quantity, order_type=order_type, price=price)

    def _liquidate(self, markets: list[str], poll: float = 1.0, timeout: float = 300.0) -> None:
        """시장별 전체 정리를 차례로 실행한다(정리는 한 번에 한 시장만 할 수 있다)."""
        for market in markets:
            name = MARKET_NAMES[market]
            try:
                self._trading.clear(market)
                deadline = time.monotonic() + timeout
                while (clear := self._trading.status().get("clear")) and clear["state"] == "running":
                    if time.monotonic() > deadline:
                        break
                    time.sleep(poll)
                self._feed.push(_clear_text(name, clear))
            except TradingRejected as rejected:
                self._feed.push(f"{name} 계좌를 청산하지 못했어요. {rejected.message}")
            except Exception as error:
                logger.exception("전체 청산 실패")
                self._feed.push(f"{name} 계좌를 청산하지 못했어요: {type(error).__name__}")


def _clear_text(name: str, clear: dict[str, Any] | None) -> str:
    result = (clear or {}).get("result")
    if not result:
        return f"{name} 계좌 청산이 아직 끝나지 않았어요. 계좌를 조회해 확인해 주세요."
    closed = ", ".join(f"{symbol_name(c['code'])} {c['quantity']}계약" for c in result["closed"]) or "청산 주문 없음"
    head = "완료" if result["status"] == "completed" else "미완료"
    text = f"{name} 계좌 전체 청산 {head}: 취소 {result['cancelled']}건, {closed}"
    if result["status"] != "completed":
        text += f"\n남은 포지션 {len(result['positions'])}건, 미체결 {len(result['open_orders'])}건"
    if result["problems"]:
        text += "\n" + "\n".join(result["problems"][:5])
    return text
