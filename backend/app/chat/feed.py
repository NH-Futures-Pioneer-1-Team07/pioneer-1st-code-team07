"""사용자가 묻지 않아도 채팅창에 보여 줄 알림(체결, 거부, 전략 종료, 청산 결과)."""

import logging
import threading
from collections import deque
from collections.abc import Callable
from datetime import datetime
from typing import Any

from app.chat.symbols import symbol_name
from app.nh.auth import KST
from app.nh.domestic.account import OrderRecord, OrderStatus
from strategy_base.models import Side

logger = logging.getLogger(__name__)

SIDE_NAMES = {Side.BUY: "매수", Side.SELL: "매도"}
POLL_SECONDS = 5.0


class Feed:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=500)
        self._seq = 0

    def push(self, text: str) -> None:
        with self._lock:
            self._seq += 1
            self._events.append({"seq": self._seq, "time": datetime.now(KST).strftime("%H:%M:%S"), "text": text})

    def after(self, cursor: int | None) -> dict[str, Any]:
        """`cursor` 뒤의 알림. 처음 호출(`None`)이면 지난 알림 없이 현재 위치만 돌려준다."""
        with self._lock:
            events = [] if cursor is None else [e for e in self._events if e["seq"] > cursor]
            return {"cursor": self._seq, "events": events}


class FillWatcher:
    """모의계좌의 주문 내역을 주기적으로 조회해 새 체결을 알린다.

    전략 주문, 채팅 주문, 전체 청산 주문이 모두 같은 계좌 내역에 남으므로 한 곳에서 잡는다.
    시장마다 처음 조회한 내역은 이미 지난 일이라 알리지 않는다.
    """

    def __init__(
        self,
        feed: Feed,
        fetchers: dict[str, Callable[[], list[OrderRecord]]],
        *,
        extra: Callable[[], None] = lambda: None,
        interval: float = POLL_SECONDS,
    ):
        self._feed = feed
        self._fetchers = fetchers
        self._extra = extra
        self._interval = interval
        self._seen: dict[tuple, tuple[int, bool]] = {}  # 주문 -> (체결 수량, 거부 여부)
        self._ready: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """처음 부를 때 지금까지의 내역을 읽어 두고 감시를 시작한다."""
        with self._lock:
            if self._thread is not None:
                return
            self._poll()
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def prepare(self) -> None:
        """주문을 내기 전에 부른다. 지금 내역을 읽어 둬야(처음 조회가 실패했더라도) 이번 체결을 알릴 수 있다."""
        self.start()
        self.poll_once()

    def stop(self) -> None:
        self._stop.set()

    def poll_once(self) -> None:
        with self._lock:
            self._poll()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.poll_once()
                self._extra()
            except Exception:
                logger.exception("체결 확인 실패")

    def _poll(self) -> None:
        for market, fetch in self._fetchers.items():
            try:
                orders = fetch()
            except Exception as error:
                logger.warning("%s 주문 내역 조회 실패: %s", market, type(error).__name__)
                continue
            for order in orders:
                self._check(market, order, notify=market in self._ready)
            self._ready.add(market)

    def _check(self, market: str, order: OrderRecord, *, notify: bool) -> None:
        key = (market, order.order_no, order.code, order.side, order.quantity)
        before, was_rejected = self._seen.get(key, (0, False))
        filled = order.filled_quantity or 0
        if filled < before:  # 날짜가 바뀌어 주문번호가 다시 쓰였다
            before, was_rejected = 0, False
        rejected = order.status == OrderStatus.REJECTED
        self._seen[key] = (filled, rejected)
        if not notify:
            return
        label = f"{symbol_name(order.code)} ({order.code}) {SIDE_NAMES.get(order.side, '')}"
        if filled > before:
            price = f"{order.filled_price:,.10g}" if order.filled_price else "가격 미확인"
            self._feed.push(f"체결 알림: {label} {filled - before}계약이 {price}에 체결됐어요. (주문번호 {order.order_no})")
        if rejected and not was_rejected:
            reason = order.reject_reason or "사유 미확인"
            self._feed.push(f"주문 거부: {label} 주문이 거부됐어요. ({reason}, 주문번호 {order.order_no})")
