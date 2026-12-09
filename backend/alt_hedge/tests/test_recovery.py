"""서버 시작 복구: 범위 계산과 대상별 동작 (네트워크 없음)."""

from datetime import date, datetime

import pandas as pd
import pytest

from alt_hedge import jobs, pipeline, recovery
from alt_hedge.collect import futures as futures_mod
from alt_hedge.collect import gdelt as gdelt_mod
from alt_hedge.collect import market as market_mod
from alt_hedge.db import init_db

KST = jobs.KST


def kst(text):
    return datetime.fromisoformat(text).replace(tzinfo=KST)


@pytest.fixture()
def conn(tmp_path):
    c = init_db(tmp_path / "t.db")
    yield c
    c.close()


@pytest.fixture()
def cfg(tmp_path):
    return {"db_path": str(tmp_path / "t.db"), "raw_dir": str(tmp_path / "raw"), "lm_version": "test"}


def test_session_bounds_follow_close_and_cutoff(cfg):
    # 2025-03-05(수) 거래일
    assert recovery.last_closed_session(kst("2025-03-05T13:00")) == date(2025, 3, 4)
    assert recovery.last_closed_session(kst("2025-03-05T16:30")) == date(2025, 3, 5)
    assert recovery.last_decided_session(kst("2025-03-05T06:30"), cfg) == date(2025, 3, 4)
    assert recovery.last_decided_session(kst("2025-03-05T13:00"), cfg) == date(2025, 3, 5)


def _sig(conn, d, h=0.1):
    conn.execute("INSERT INTO signals_daily (date, h) VALUES (?, ?)", (d, h))


def test_missing_sessions_ignore_last_date_and_include_held_rows(conn, cfg):
    today = date(2025, 3, 5)
    for d in ("2025-02-26", "2025-02-27", "2025-03-05"):
        _sig(conn, d)
    _sig(conn, "2025-02-28", None)  # spot_missing 보류 행
    got = recovery.missing_signal_sessions(conn, {**cfg, "recovery_max_days": 10}, today, today)
    # 03-03 대체공휴일 제외. 오늘 행이 먼저 있어도 이전 공백을 찾는다.
    assert [d.isoformat() for d in got] == ["2025-02-24", "2025-02-25", "2025-02-28", "2025-03-04"]


def _fake_sources(monkeypatch, calls):
    monkeypatch.setattr(market_mod, "collect_spot",
                        lambda c, s, e, cf: calls.setdefault("spot", (str(s), str(e))) and {"upserted": 3})
    monkeypatch.setattr(jobs, "step_fomc", lambda ctx: calls.setdefault("fomc", True) and "new=0")

    def collect_daily(c, client, d, *, roll_days_before_expiry=2):
        calls.setdefault("futures", []).append(d.isoformat())
        front = futures_mod.front_contract(d, roll_days_before_expiry)
        if d != date(2025, 3, 4):  # 하루는 NH에 없다
            c.execute("INSERT INTO futures_daily (date, fut_code, expiry, open, close, volume) "
                      "VALUES (?, ?, ?, 1, 1, 1)", (d.isoformat(), front.code, front.expiry.isoformat()))
        return {"front": front.code}

    monkeypatch.setattr(futures_mod, "collect_daily", collect_daily)
    monkeypatch.setattr(gdelt_mod, "backfill_gkg",
                        lambda c, s, e, cf: calls.setdefault("gdelt", (str(s), str(e))) and {"fetched_chunks": 1})

    def run(c, s, e, cf):
        calls.setdefault("signals", []).append(str(s))
        c.execute("INSERT OR REPLACE INTO signals_daily (date, h, flags) VALUES (?, 0.5, '')", (str(s),))
        return pd.DataFrame([{"h": 0.5, "flags": ""}])

    monkeypatch.setattr(pipeline, "run", run)

    def step_signals(ctx):
        calls.setdefault("live", []).append(ctx.trade_date.isoformat())
        calls["live_force"] = ctx.force
        ctx.conn.execute("INSERT OR REPLACE INTO signals_daily (date, h, flags) VALUES (?, 0.4, 'gdelt_missing')",
                         (ctx.trade_date.isoformat(),))
        return "h=0.4 flags=gdelt_missing"

    monkeypatch.setattr(jobs, "step_signals", step_signals)


def _cfg(cfg):
    return {**cfg, "recovery_max_days": 6}  # 2025-02-27 이후만 본다


def test_recover_fills_past_gap_and_applies_live_rule_today(conn, cfg, monkeypatch):
    calls = {}
    _fake_sources(monkeypatch, calls)
    _sig(conn, "2025-02-28")
    _sig(conn, "2025-02-27")
    out = recovery.recover(conn, _cfg(cfg), kst("2025-03-05T13:00"), extras={"nh_client": object()})

    assert calls["spot"] == ("2025-02-22", "2025-03-04")  # 빠진 첫날 03-04 - 10일, 오늘 종가는 미확정
    assert calls["futures"] == ["2025-03-04"]  # 03-03 대체공휴일, 03-05 미확정
    assert "unavailable=2025-03-04" in out["futures"]
    assert calls["gdelt"] == ("2025-02-02", "2025-03-05")
    assert calls["signals"] == ["2025-03-04"] and calls["live"] == ["2025-03-05"]
    assert calls["live_force"] is True  # 08:00 이후 첫 시작은 마감 없이 복구한 GKG로 계산
    msgs = dict(conn.execute("SELECT trade_date, message FROM job_runs WHERE step = 'signals'").fetchall())
    assert msgs["2025-03-04"].startswith("recovery h=")
    assert msgs["2025-03-05"].startswith("recovery late h=0.4 flags=gdelt_missing")


def test_recover_fills_gap_left_behind_by_morning_slot(conn, cfg, monkeypatch):
    """07:30 시작: 장전 작업이 오늘 행을 먼저 써도 이전 공백을 채우고 오늘을 다시 계산한다."""
    calls = {}
    _fake_sources(monkeypatch, calls)
    _sig(conn, "2025-02-27")
    _sig(conn, "2025-03-05")  # morning이 방금 쓴 오늘 행
    out = recovery.recover(conn, _cfg(cfg), kst("2025-03-05T07:30"), extras={"nh_client": object()})
    assert calls["signals"] == ["2025-02-28", "2025-03-04"]
    assert calls["live"] == ["2025-03-05"] and calls["live_force"] is False
    assert out["signals"] == "computed=3 (2025-02-28~2025-03-05)"


def test_recover_keeps_today_decision_after_deadline(conn, cfg, monkeypatch):
    calls = {}
    _fake_sources(monkeypatch, calls)
    _sig(conn, "2025-02-27")
    _sig(conn, "2025-03-05")
    recovery.recover(conn, _cfg(cfg), kst("2025-03-05T09:00"), extras={"nh_client": object()})
    assert calls["signals"] == ["2025-02-28", "2025-03-04"] and "live" not in calls


def test_recover_continues_after_failed_target(conn, cfg, monkeypatch):
    calls = {}
    _fake_sources(monkeypatch, calls)

    def boom(*a, **k):
        raise RuntimeError("fdr down")

    monkeypatch.setattr(market_mod, "collect_spot", boom)
    for d in ("2025-02-27", "2025-02-28"):
        _sig(conn, d)
    out = recovery.recover(conn, _cfg(cfg), kst("2025-03-05T07:30"), extras={"nh_client": object()})
    assert out["spot"].startswith("failed RuntimeError")
    assert calls["signals"] == ["2025-03-04"] and calls["live"] == ["2025-03-05"]


def test_recover_nothing_to_do_makes_no_calls(conn, cfg, monkeypatch):
    calls = {}
    _fake_sources(monkeypatch, calls)
    for d in ("2025-02-27", "2025-02-28", "2025-03-04", "2025-03-05"):
        _sig(conn, d)
    out = recovery.recover(conn, _cfg(cfg), kst("2025-03-05T13:00"), extras={"nh_client": object()})
    assert set(out.values()) == {"up-to-date"} and calls == {}
