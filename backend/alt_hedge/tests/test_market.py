"""삼성전자 현물 일봉 수집기 단위 테스트 (네트워크 미사용)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from alt_hedge.collect import market
from alt_hedge.collect.market import (
    collect_spot,
    collect_spot_daily,
    missing_spot_sessions,
)
from alt_hedge.db import init_db

CFG = {"spot_symbol": "005930"}


def _frame(rows: list[tuple[str, float | None, float | None]]) -> pd.DataFrame:
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d, _, _ in rows], name="Date")
    return pd.DataFrame(
        {"Open": [o for _, o, _ in rows], "High": 0.0, "Low": 0.0,
         "Close": [c for _, _, c in rows], "Volume": 1, "Change": 0.0},
        index=idx,
    )


@pytest.fixture
def conn(tmp_path: Path):
    c = init_db(tmp_path / "t.db")
    yield c
    c.close()


@pytest.fixture(autouse=True)
def block_fdr(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args, **kwargs):
        pytest.fail("FDR 네트워크 호출 금지: fetch_fn을 주입하세요")

    monkeypatch.setattr(market, "fetch_fdr", fail)


def _rows(conn):
    return [tuple(r) for r in conn.execute("SELECT date, spot_open, spot_close FROM market_daily ORDER BY date")]


def test_collect_spot_upsert_and_idempotent(conn) -> None:
    calls = []

    def fake(symbol, start, end):
        calls.append((symbol, start, end))
        return _frame([("2024-01-02", 78200.0, 79600.0), ("2024-01-03", 78500.0, 77000.0)])

    res = collect_spot(conn, "2024-01-01", "2024-01-03", CFG, fetch_fn=fake)
    assert calls == [("005930", "2024-01-01", "2024-01-03")]
    assert res["upserted"] == 2
    assert res["first_date"] == "2024-01-02" and res["last_date"] == "2024-01-03"
    assert res["skipped"] == []

    collect_spot(conn, "2024-01-01", "2024-01-03", CFG, fetch_fn=fake)
    assert _rows(conn) == [("2024-01-02", 78200.0, 79600.0), ("2024-01-03", 78500.0, 77000.0)]


def test_collect_spot_updates_existing_values(conn) -> None:
    collect_spot(conn, "2024-01-02", "2024-01-02", CFG,
                 fetch_fn=lambda *a: _frame([("2024-01-02", 1.0, 2.0)]))
    collect_spot(conn, "2024-01-02", "2024-01-02", CFG,
                 fetch_fn=lambda *a: _frame([("2024-01-02", 3.0, 4.0)]))
    assert _rows(conn) == [("2024-01-02", 3.0, 4.0)]


def test_collect_spot_skips_missing_or_zero_close(conn) -> None:
    fake = lambda *a: _frame([
        ("2024-01-02", 78200.0, 79600.0),
        ("2024-01-03", 0.0, 0.0),
        ("2024-01-04", 77000.0, float("nan")),
        ("2024-01-05", 0.0, 77300.0),
    ])
    res = collect_spot(conn, "2024-01-01", "2024-01-05", CFG, fetch_fn=fake)
    assert res["upserted"] == 2
    assert [s["date"] for s in res["skipped"]] == ["2024-01-03", "2024-01-04"]
    # 시가 0은 None으로 저장하고 종가는 유지한다
    assert _rows(conn) == [("2024-01-02", 78200.0, 79600.0), ("2024-01-05", None, 77300.0)]


def test_collect_spot_empty_frame(conn) -> None:
    res = collect_spot(conn, "2024-01-01", "2024-01-05", CFG, fetch_fn=lambda *a: pd.DataFrame())
    assert res["upserted"] == 0 and res["first_date"] is None
    assert _rows(conn) == []


def test_collect_spot_daily_uses_lookback_window(conn) -> None:
    calls = []

    def fake(symbol, start, end):
        calls.append((start, end))
        return _frame([("2024-01-02", 1.0, 2.0)])

    collect_spot_daily(conn, "2024-01-12", CFG, fetch_fn=fake)
    assert calls == [("2024-01-02", "2024-01-12")]


def test_missing_spot_sessions(conn) -> None:
    # 2024-01-01(신정)은 XKRX 휴장, 01-02~01-05 거래일
    fake = lambda *a: _frame([("2024-01-02", 1.0, 2.0), ("2024-01-04", 1.0, 2.0)])
    collect_spot(conn, "2024-01-01", "2024-01-05", CFG, fetch_fn=fake)
    assert missing_spot_sessions(conn, "2024-01-01", "2024-01-05") == [date(2024, 1, 3), date(2024, 1, 5)]


def test_cli_check_reports_missing(conn, tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "cli.db"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(f'db_path: "{db_path.as_posix()}"\nspot_symbol: "005930"\n', encoding="utf-8")
    rc = market.main(["--config", str(cfg_path), "check", "--start", "2024-01-02", "--end", "2024-01-03"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "2024-01-02" in out and "2024-01-03" in out
