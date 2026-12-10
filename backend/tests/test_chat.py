"""AI 챗봇: 확인해야 실행되는지, 새 체결만 알리는지. Vertex AI와 NH는 부르지 않는다."""

from datetime import date

import pytest

from app.chat.actions import ActionError, Actions
from app.chat.feed import Feed, FillWatcher
from app.chat.symbols import search_symbols
from app.config import Settings
from app.nh.domestic.account import OrderRecord, OrderStatus
from strategy_base.models import Side


class FakeTrading:
    def status(self):
        return {"phase": "idle", "run": None}


def record(filled: int) -> OrderRecord:
    return OrderRecord("1", "0", "ZNZ26", Side.BUY, OrderStatus.PARTIAL, "new", 2, 100.0, filled, 100.0, 2 - filled, "", "")


def test_order_runs_only_once_after_approval():
    sent = []
    settings = Settings(trading_env="mock", nh_overseas_app_key="k", nh_overseas_app_secret="s")
    feed = Feed()
    actions = Actions(
        settings, None, FakeTrading(), feed, FillWatcher(feed, {}),
        send_order=lambda *args: sent.append(args) or "42",
    )
    cancelled = actions.propose_order("ZNZ26", "buy", 1, 100.0)
    actions.decide(cancelled["id"], False)
    assert sent == []

    approved = actions.propose_order("ZNZ26", "sell", 1, None)
    assert "시장가로 매도" in approved["summary"]
    assert "42" in actions.decide(approved["id"], True)[1]
    assert sent == [("overseas", "ZNZ26", Side.SELL, 1, None)]
    with pytest.raises(ActionError):
        actions.decide(approved["id"], True)


def test_watcher_notifies_only_new_fills():
    orders = [record(1)]
    feed = Feed()
    watcher = FillWatcher(feed, {"overseas": lambda: orders})
    watcher.poll_once()  # 처음 내역은 알리지 않는다
    watcher.poll_once()
    assert feed.after(0)["events"] == []

    orders[0] = record(2)
    watcher.poll_once()
    watcher.poll_once()
    events = feed.after(0)["events"]
    assert len(events) == 1 and "1계약" in events[0]["text"]


def test_search_symbols_puts_nearest_contract_first():
    found = search_symbols("삼성전자", date(2026, 12, 7))
    assert found[0].code == "A116C000"
    assert search_symbols("zn", date(2026, 12, 7))[0].code == "ZNZ26"


def test_domestic_symbol_name_drops_multiplier_suffix():
    assert [s.name for s in search_symbols("A1171000", date(2026, 12, 10))] == ["삼성전자 F 202701"]
