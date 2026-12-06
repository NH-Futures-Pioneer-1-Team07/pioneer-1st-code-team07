"""채팅 한 방. Gemini(Vertex AI, 애플리케이션 기본 사용자 인증)가 도구를 골라 부른다.

도구는 조회와 '확인 문구 만들기'만 한다. 주문 같은 실행은 사용자가 확인 버튼을 눌러야 일어난다.
"""

import logging
import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any

from app.chat.actions import ActionError, Actions
from app.chat.feed import Feed, FillWatcher
from app.chat.symbols import find_symbol, search_symbols
from app.config import Settings
from app.nh.auth import KST
from app.nh.client import NHClient
from app.nh.domestic.account import fetch_orders as fetch_domestic_orders
from app.nh.domestic.market import MarketService
from app.nh.errors import NHError
from app.nh.overseas.account import fetch_orders as fetch_overseas_orders
from app.records.store import RunStore
from app.runners.overseas import has_keys
from app.runners.paper_service import PaperService, TradingRejected
from strategy_base.registry import StrategyRegistry

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """너는 NH선물 모의계좌를 다루는 매매 도우미다. 한국어로 짧게, 마크다운 없이 일반 텍스트로 답한다.
- 시세·계좌·전략 상태는 기억이나 추측으로 말하지 말고 매번 도구로 조회한다.
- 선물만 거래한다. '삼성전자'라고 하면 삼성전자 선물이다. 종목코드를 모르면 search_symbol로 찾고, 월물을 말하지 않으면 만기가 가장 가까운 월물을 쓴다.
- 주문에는 종목, 매수/매도, 수량, 가격(지정가 또는 시장가)이 필요하다. 빠진 값은 지어내지 말고 물어본다.
- 주문, 전략 시작·종료, 전체 청산은 propose_ 도구를 부른다. 도구는 확인/취소 버튼을 띄울 뿐 실행하지 않는다.
  버튼 아래에서 확인해 달라고만 말하고, 실행했다고 말하지 않는다. 확인은 버튼으로만 받는다.
- 전략은 한 번에 하나만 실행할 수 있다.
- 전략 상태를 물으면 운용 단계, 시세 연결, 신규 주문 차단 사유, 손익, 보유 수량, 마지막 판단 중 도구 결과에 있는 것을 알려 준다.
- 매매 추천이나 투자 조언은 하지 않는다.
- 도구가 error를 돌려주면 그 이유를 그대로 알린다."""


class ChatUnavailable(Exception):
    """Vertex AI를 쓸 수 없다."""


class ChatService:
    def __init__(
        self,
        settings: Settings,
        registry: StrategyRegistry,
        store: RunStore,
        trading: PaperService,
        market: MarketService,
        *,
        chat_factory: Callable[[list[Callable[..., Any]], str], Any] | None = None,
    ):
        self._settings = settings
        self._registry = registry
        self._store = store
        self._trading = trading
        self._market = market
        self._chat_factory = chat_factory or self._vertex_chat
        self._chat: Any = None
        self._lock = threading.Lock()
        self._proposed: list[dict[str, str]] = []
        self._notes: list[str] = []  # 버튼으로 처리한 결과. 다음 질문에 붙여 모델이 알게 한다
        self._run: dict[str, str] | None = None
        self.feed = Feed()
        self.watcher = FillWatcher(self.feed, self._order_fetchers(), extra=self._watch_run)
        self.actions = Actions(settings, registry, trading, self.feed, self.watcher)

    # ---- API ----

    def send(self, text: str) -> dict[str, Any]:
        self._ensure_watching()
        with self._lock:
            self._proposed = []
            notes = list(self._notes)
            message = "\n".join([*notes, text])
            try:
                if self._chat is None:
                    prompt = f"{SYSTEM_PROMPT}\n오늘은 {datetime.now(KST):%Y-%m-%d}(한국 시간)이다."
                    self._chat = self._chat_factory(self._tools(), prompt)
                reply = self._chat.send_message(message).text
            except Exception as error:
                logger.exception("Vertex AI 호출 실패")
                raise ChatUnavailable(f"AI 응답을 받지 못했습니다: {type(error).__name__}") from error
            del self._notes[: len(notes)]  # 답을 기다리는 동안 생긴 안내는 남긴다
            actions = list(self._proposed)
        return {"text": reply or ("아래 내용을 확인해 주세요." if actions else "답을 만들지 못했어요."), "actions": actions}

    def decide(self, action_id: str, approve: bool) -> dict[str, str]:
        summary, text = self.actions.decide(action_id, approve)
        # 답을 기다리는 중에도 버튼 결과는 바로 돌려줘야 하므로 잠금을 잡지 않는다.
        choice = "확인" if approve else "취소"
        self._notes.append(f"[안내: 사용자가 '{summary}'에 {choice}을 눌렀고 결과는 '{text}'였다]")
        return {"text": text}

    def events(self, after: int | None) -> dict[str, Any]:
        self._ensure_watching()
        return self.feed.after(after)

    def close(self) -> None:
        self.watcher.stop()

    # ---- 도구 ----

    def _tools(self) -> list[Callable[..., Any]]:
        def search_symbol(query: str) -> dict:
            """선물 종목을 이름이나 코드로 찾는다. 만기가 가까운 순서다.

            Args:
                query: 종목명(예: 삼성전자, 코스피200, 10년국채, 금), 종목코드, 품목코드(예: ZN, ES)
            """
            return {"symbols": [s.view() for s in search_symbols(query, datetime.now(KST).date())]}

        def get_quote(code: str) -> dict:
            """종목의 실시간 현재가, 등락, 거래량을 조회한다.

            Args:
                code: search_symbol이 돌려준 종목코드
            """
            symbol = find_symbol(code)
            if symbol is None:
                return {"error": f"종목코드 {code}를 찾지 못했습니다"}
            if not self._market.has_credentials(symbol.market):
                return {"error": "이 시장의 NH 인증 정보가 없습니다"}
            return self._safe(lambda: {**self._market.quote(symbol.code, symbol.market, symbol.exchange or None), "symbol": symbol.view()})

        def get_account(market: str) -> dict:
            """모의계좌의 예탁금, 보유 종목, 미체결 주문을 조회한다. 해외 계좌 금액은 USD다.

            Args:
                market: domestic(국내) 또는 overseas(해외). 말하지 않으면 둘 다 부른다.
            """
            if market not in ("domestic", "overseas"):
                return {"error": "market은 domestic 또는 overseas입니다"}
            return self._safe(lambda: self._trading.account(market))

        def get_strategy_status() -> dict:
            """실행할 수 있는 전략 목록, 지금 실행 중인 전략과 그 상태(손익, 보유, 차단 사유)를 조회한다."""
            strategies = [
                {
                    "id": entry.id,
                    "name": entry.manifest.name,
                    "description": entry.manifest.description,
                    "instrument": entry.manifest.instruments[0].code,
                }
                for entry in self._registry.all()
            ]
            return {"strategies": strategies, "status": self._trading.status()}

        def propose_order(code: str, side: str, quantity: int, price: float = 0) -> dict:
            """주문 확인 버튼을 띄운다.

            Args:
                code: 종목코드
                side: buy 또는 sell
                quantity: 계약 수
                price: 지정가. 시장가 주문이면 0
            """
            return self._propose(lambda: self.actions.propose_order(code, side, int(quantity), float(price) or None))

        def propose_start_strategy(strategy_id: str) -> dict:
            """전략 시작 확인 버튼을 띄운다.

            Args:
                strategy_id: get_strategy_status가 돌려준 전략 id
            """
            return self._propose(lambda: self.actions.propose_start(strategy_id, None))

        def propose_stop_strategy() -> dict:
            """실행 중인 전략의 종료 확인 버튼을 띄운다."""
            return self._propose(self.actions.propose_stop)

        def propose_liquidate_all() -> dict:
            """보유 종목 전체 청산(국내·해외) 확인 버튼을 띄운다."""
            return self._propose(self.actions.propose_liquidate)

        return [
            search_symbol,
            get_quote,
            get_account,
            get_strategy_status,
            propose_order,
            propose_start_strategy,
            propose_stop_strategy,
            propose_liquidate_all,
        ]

    def _propose(self, make: Callable[[], dict[str, str]]) -> dict[str, str]:
        try:
            action = make()
        except ActionError as error:
            return {"error": str(error)}
        self._proposed.append(action)
        return {"status": "확인 버튼을 띄웠다. 아직 실행하지 않았다.", "summary": action["summary"]}

    @staticmethod
    def _safe(call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return call()
        except TradingRejected as rejected:
            return {"error": rejected.message}
        except NHError as error:
            return {"error": f"NH 조회 실패: {type(error).__name__}"}

    # ---- 알림 ----

    def _order_fetchers(self) -> dict[str, Callable[[], list]]:
        if self._settings.trading_env != "mock":
            return {}
        fetchers: dict[str, Callable[[], list]] = {}
        for market, fetch in (("domestic", fetch_domestic_orders), ("overseas", fetch_overseas_orders)):
            if has_keys(self._settings, market):
                client = NHClient(self._settings, market=market)
                fetchers[market] = lambda client=client, fetch=fetch: fetch(client)
        return fetchers

    def _ensure_watching(self) -> None:
        self.watcher.start()

    def _watch_run(self) -> None:
        """실행 중이던 전략이 끝나면 알린다(화면에서 시작·종료한 것도 포함)."""
        status = self._trading.status()
        run = status.get("run")
        previous, self._run = self._run, run
        if previous and (not run or run["run_id"] != previous["run_id"]):
            registered = self._registry.get(previous["strategy_id"])
            name = registered.manifest.name if registered else previous["strategy_id"]
            last = status.get("last_run") or {}
            result = last.get("status") if last.get("run_id") == previous["run_id"] else None
            suffix = f" (결과: {result})" if result else ""
            self.feed.push(f"'{name}' 실행이 끝났어요.{suffix}")

    # ---- Vertex AI ----

    def _vertex_chat(self, tools: list[Callable[..., Any]], prompt: str) -> Any:
        import google.auth
        from google import genai
        from google.genai import types

        project = self._settings.vertex_project or google.auth.default()[1]
        client = genai.Client(
            vertexai=True,
            project=project,
            location=self._settings.vertex_location,
            http_options=types.HttpOptions(timeout=60_000),
        )
        self._client = client  # 채팅이 쓰는 동안 클라이언트가 닫히지 않게 붙잡는다
        return client.chats.create(
            model=self._settings.chat_model,
            config=types.GenerateContentConfig(system_instruction=prompt, tools=tools),
        )
