"""삼성전자 주식선물 수집기 단위 테스트 (네트워크 호출 없음)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest

from alt_hedge.collect import futures
from alt_hedge.collect.futures import (
    CONT_CODE,
    backfill,
    collect_daily,
    contract_code,
    contract_expiry,
    contracts_for_range,
    coverage_report,
    fetch_daily,
    front_contract,
    master_contracts,
    nearest_contract,
    sessions_to_expiry,
)
from alt_hedge.collect.nh import DAILY_PATH, TOKEN_PATH, NHClient, NHError, NHSettings, load_settings
from alt_hedge.db import init_db


@pytest.fixture(autouse=True)
def block_external_http(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_request(*args, **kwargs):
        pytest.fail("External HTTP requests are forbidden; use MockTransport")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fail_request)


def bar(d: str, o: float, c: float, v: float) -> dict[str, str]:
    return {
        "occurs1_ref_dt": d.replace("-", ""),
        "occurs1_open_pric": str(o),
        "occurs1_high_pric": str(max(o, c)),
        "occurs1_low_pric": str(min(o, c)),
        "occurs1_close_pric": str(c),
        "occurs1_cum_trd_qty": str(v),
        "occurs1_opint": "0",
        "occurs1_diff_rt": "0",
    }


class FakeNH:
    """토큰 발급과 chart-daily를 흉내 낸다. inq_ed_dt는 실제처럼 그 날짜를 빼고 준다."""

    def __init__(self, contracts: dict[str, list[dict]], continuous: list[dict] | None = None):
        self.contracts = contracts
        self.continuous = continuous or []
        self.requests: list[dict] = []
        self.token_calls = 0
        self.fail_first: str | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATH:
            self.token_calls += 1
            return httpx.Response(200, json={"access_token": "t", "token_type": "Bearer", "expires_in": "86400"})
        assert request.url.path == DAILY_PATH
        assert request.headers["Authorization"] == "Bearer t"
        p = json.loads(request.content)
        self.requests.append(p)
        if self.fail_first:
            code, self.fail_first = self.fail_first, None
            return httpx.Response(200, json={"errorCode": code, "errorMessage": "x"})
        rows = self.continuous if p["cidx_yn"] == "1" else self.contracts.get(p["sym"], [])
        s, e = p["inq_strt_dt"], p["inq_ed_dt"]
        rows = [r for r in rows if s <= r["occurs1_ref_dt"] < e]
        rows = sorted(rows, key=lambda r: r["occurs1_ref_dt"], reverse=True)
        return httpx.Response(200, json={"nrec": str(len(rows)), "nxt_key": "", "Occurs1": rows})


def make_client(fake: FakeNH) -> NHClient:
    settings = NHSettings(env="mock", app_key="k", app_secret="s")
    return NHClient(settings, http_client=httpx.Client(transport=httpx.MockTransport(fake.handler)), sleep=lambda s: None)


# ---- 코드·만기 ----
def test_contract_code_matches_symbol_master() -> None:
    assert contract_code(2026, 11) == "A116B000"
    assert contract_code(2026, 12) == "A116C000"
    assert contract_code(2027, 1) == "A1171000"
    assert contract_code(2025, 12) == "A11WC000"


def test_contract_expiry_second_thursday_and_holiday() -> None:
    assert contract_expiry(2026, 11) == date(2026, 11, 12)
    assert contract_expiry(2027, 1) == date(2027, 1, 14)
    # 2022-09-08 둘째 목요일(추석 연휴 직전 거래일) 그대로
    assert contract_expiry(2022, 9) == date(2022, 9, 8)
    # 2025-10-09 한글날 휴장 + 추석 연휴 → 직전 거래일 10-02
    assert contract_expiry(2025, 10) == date(2025, 10, 2)


def test_computed_contracts_match_master_file() -> None:
    rows = master_contracts()
    if not rows:
        pytest.skip("종목 마스터 파일 없음")
    for m in rows:
        y, mo = int(m["expiry"][:4]), int(m["expiry"][4:6])
        assert contract_code(y, mo) == m["code"]
        assert contract_expiry(y, mo).strftime("%Y%m%d") == m["expiry"]


def test_nearest_and_front_contract_roll() -> None:
    # 2026-11 만기 11-12(목). 11-10은 만기까지 2거래일 → N=2이면 다음 월물.
    assert nearest_contract("2026-11-12").code == "A116B000"
    assert nearest_contract("2026-11-13").code == "A116C000"
    assert sessions_to_expiry("2026-11-12", date(2026, 11, 12)) == 0
    assert sessions_to_expiry("2026-11-09", date(2026, 11, 12)) == 3
    assert front_contract("2026-11-09", 2).code == "A116B000"
    assert front_contract("2026-11-10", 2).code == "A116C000"
    assert front_contract("2026-11-12", 2).code == "A116C000"
    assert front_contract("2026-11-10", 0).code == "A116B000"
    # N=0이어도 만기일 당일에는 다음 월물(만기 월물은 당일 종가로 최종결제)
    assert front_contract("2026-11-11", 0).code == "A116B000"
    assert front_contract("2026-11-12", 0).code == "A116C000"


def test_contracts_for_range() -> None:
    codes = [c.code for c in contracts_for_range("2026-10-01", "2026-11-20")]
    assert codes == ["A116A000", "A116B000", "A116C000", "A1171000"]


# ---- 조회·저장 ----
def test_fetch_daily_inclusive_end_and_sort() -> None:
    fake = FakeNH({"A116C000": [bar("2026-12-01", 1, 2, 10), bar("2026-12-02", 2, 3, 20), bar("2026-12-03", 3, 4, 30)]})
    rows = fetch_daily(make_client(fake), "A116C000", start="2026-12-01", end="2026-12-02")
    assert [r["date"] for r in rows] == ["2026-12-01", "2026-12-02"]
    assert fake.requests[0]["inq_ed_dt"] == "20261203"
    assert fake.requests[0]["cidx_yn"] == "0"
    assert rows[1] == {"date": "2026-12-02", "open": 2.0, "close": 3.0, "volume": 20.0}


def test_client_raises_business_error_and_retries_rate_limit() -> None:
    fake = FakeNH({"A116C000": [bar("2026-12-01", 1, 2, 10)]})
    client = make_client(fake)
    fake.fail_first = "EGW036"
    assert len(fetch_daily(client, "A116C000")) == 1
    fake.fail_first = "E1234"
    with pytest.raises(NHError) as ei:
        fetch_daily(client, "A116C000")
    assert ei.value.code == "E1234"
    assert fake.token_calls == 1


def test_backfill_stores_contracts_and_continuous(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "t.db")
    fake = FakeNH(
        {
            "A116C000": [bar("2026-11-12", 10, 11, 5), bar("2026-11-13", 11, 12, 6)],
            "A1171000": [bar("2026-11-13", 12, 13, 1)],
        },
        continuous=[
            bar("2026-11-11", 9, 9.5, 100),
            bar("2026-11-12", 9.5, 9.8, 0),  # 채움 봉 → 제외
            bar("2026-11-13", 11, 12, 6),
        ],
    )
    res = backfill(conn, make_client(fake), "2026-11-11", "2026-11-13", anchor_code="A116C000")
    assert res["contracts"] == {"A116B000": 0, "A116C000": 2, "A1171000": 1}
    assert res["continuous"]["dropped_zero_volume"] == ["2026-11-12"]
    rows = {(r["date"], r["fut_code"]): dict(r) for r in conn.execute("SELECT * FROM futures_daily")}
    assert rows[("2026-11-13", "A116C000")]["expiry"] == "2026-12-10"
    assert rows[("2026-11-11", CONT_CODE)]["expiry"] == "2026-11-12"
    assert rows[("2026-11-13", CONT_CODE)]["expiry"] == "2026-12-10"
    assert ("2026-11-12", CONT_CODE) not in rows

    rep = coverage_report(conn, "2026-11-11", "2026-11-13", roll_days_before_expiry=2)
    assert rep["sessions"] == 3
    assert rep["cont_missing"] == ["2026-11-12"]
    # 11-11·11-12는 보유 월물 A116C000, 11-11 행만 없음
    assert rep["front_missing"] == ["2026-11-11"]

    # 재실행해도 중복 없이 갱신
    backfill(conn, make_client(fake), "2026-11-11", "2026-11-13", anchor_code="A116C000")
    assert conn.execute("SELECT COUNT(*) FROM futures_daily").fetchone()[0] == len(rows)


def test_collect_daily(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "t.db")
    fake = FakeNH(
        {"A116B000": [bar("2026-11-10", 1, 2, 3)], "A116C000": [bar("2026-11-10", 4, 5, 6)]},
        continuous=[bar("2026-11-10", 1, 2, 3)],
    )
    res = collect_daily(conn, make_client(fake), "2026-11-10", roll_days_before_expiry=2)
    assert res["front"] == "A116C000"
    assert res["contracts"] == {"A116B000": 1, "A116C000": 1, "A1171000": 0}
    assert res["continuous"]["stored"] == 1


def test_load_settings_reads_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TRADING_ENV", "NH_APP_KEY", "NH_APP_SECRET"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text("TRADING_ENV=mock\nNH_APP_KEY=abc\nNH_APP_SECRET='def'\n", encoding="utf-8")
    s = load_settings(env)
    assert s.env == "mock" and s.app_key == "abc" and s.app_secret == "def"
    assert "abc" not in repr(s)
    assert s.base_url == "https://apidemo.futures.co.kr"


def test_cli_coverage_runs_without_network(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text(f"db_path: {tmp_path / 'x.db'}\nroll_days_before_expiry: 2\n", encoding="utf-8")
    assert futures.main(["--config", str(cfg), "coverage", "--start", "2026-11-02", "--end", "2026-11-06"]) == 0
    assert "KRX 거래일 5일" in capsys.readouterr().out
