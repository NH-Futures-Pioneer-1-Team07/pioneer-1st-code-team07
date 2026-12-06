"""일별 작업 러너: 단계 순서·재실행·비거래일·실패 격리·종료 코드를 검증한다 (네트워크 없음)."""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd
import pytest

from alt_hedge import cli, jobs
from alt_hedge.collect import gdelt as gdelt_mod
from alt_hedge.collect import market as market_mod
from alt_hedge.db import init_db

T = "2025-03-05"  # 수요일, KRX 거래일
PREV = "2025-03-04"
HOLIDAY = "2025-03-01"  # 토요일


@pytest.fixture()
def conn(tmp_path):
    c = init_db(tmp_path / "t.db")
    yield c
    c.close()


@pytest.fixture(autouse=True)
def before_deadline(monkeypatch):
    """기본 시각을 T 장전 수집 마감(08:00 KST) 이전으로 고정한다."""
    monkeypatch.setattr(jobs, "now_kst", lambda: datetime(2025, 3, 5, 7, 0, tzinfo=jobs.KST))


@pytest.fixture()
def cfg(tmp_path):
    return {"db_path": str(tmp_path / "t.db"), "raw_dir": str(tmp_path / "raw"), "lm_version": "test"}


class Recorder:
    """단계 함수 대체: 호출 순서를 기록하고 지정한 단계에서 예외를 낸다."""

    def __init__(self, fail: set[str] | None = None) -> None:
        self.calls: list[str] = []
        self.fail = fail or set()

    def funcs(self) -> dict[str, jobs.StepFn]:
        def make(name):
            def fn(ctx):
                self.calls.append(name)
                if name in self.fail:
                    raise RuntimeError(f"{name} boom")
                return f"{name} done"
            return fn
        return {s: make(s) for s in jobs.STEPS}


def _statuses(conn, d=T):
    return {k: v["status"] for k, v in jobs.get_status(conn, d).items()}


def test_all_phase_runs_steps_in_order(conn, cfg):
    rec = Recorder()
    res = jobs.run_job(conn, cfg, T, step_funcs=rec.funcs())
    assert rec.calls == list(jobs.STEPS)
    assert res == {s: "ok" for s in jobs.STEPS}
    assert _statuses(conn) == {s: "ok" for s in jobs.STEPS}
    assert jobs.exit_code(res) == 0
    row = jobs.get_status(conn, T)["gdelt"]
    assert row["message"] == "gdelt done" and row["started_at"] and row["finished_at"]


def test_phases(conn, cfg):
    rec = Recorder()
    jobs.run_job(conn, cfg, T, phase="prepare", step_funcs=rec.funcs())
    assert rec.calls == ["spot", "futures", "fomc"]
    rec.calls.clear()
    # prepare에서 spot이 ok면 morning은 spot을 건너뛰고 fomc를 다시 확인한다.
    jobs.run_job(conn, cfg, T, phase="morning", step_funcs=rec.funcs())
    assert rec.calls == ["fomc", "gdelt", "signals"]


def test_morning_alone_catches_up_spot(conn, cfg):
    rec = Recorder()
    jobs.run_job(conn, cfg, T, phase="morning", step_funcs=rec.funcs())
    assert rec.calls == ["spot", "fomc", "gdelt", "signals"]


def test_failure_isolated_and_exit_code(conn, cfg):
    rec = Recorder(fail={"spot", "gdelt"})
    res = jobs.run_job(conn, cfg, T, step_funcs=rec.funcs())
    assert rec.calls == list(jobs.STEPS)  # 실패해도 signals까지 실행
    assert res["spot"] == "failed" and res["gdelt"] == "failed" and res["signals"] == "ok"
    assert jobs.exit_code(res) == 1
    msg = jobs.get_status(conn, T)["spot"]["message"]
    assert "RuntimeError" in msg and "spot boom" in msg


def test_retry_failed_runs_only_not_ok(conn, cfg):
    jobs.run_job(conn, cfg, T, step_funcs=Recorder(fail={"futures", "gdelt"}).funcs())
    rec = Recorder()
    res = jobs.run_job(conn, cfg, T, retry_failed=True, step_funcs=rec.funcs())
    # GKG를 다시 받으면 신호도 다시 계산한다.
    assert rec.calls == ["futures", "gdelt", "signals"]
    assert jobs.exit_code(res) == 0
    assert _statuses(conn) == {s: "ok" for s in jobs.STEPS}
    rec.calls.clear()
    assert jobs.run_job(conn, cfg, T, retry_failed=True, step_funcs=rec.funcs()) == {}
    assert rec.calls == []


def test_gkg_retry_recomputes_fallback_signal_but_preserves_it_after_deadline(conn, cfg, monkeypatch):
    monkeypatch.setattr(jobs, "now_kst", lambda: datetime(2025, 3, 5, 7, 10, tzinfo=jobs.KST))
    jobs.run_job(conn, cfg, T, phase="morning", step_funcs=Recorder(fail={"gdelt"}).funcs())
    recorder = Recorder()
    assert jobs.run_job(conn, cfg, T, phase="morning", retry_failed=True, step_funcs=recorder.funcs()) == {
        "gdelt": "ok", "signals": "ok",
    }
    assert recorder.calls == ["gdelt", "signals"]
    monkeypatch.setattr(jobs, "now_kst", lambda: datetime(2025, 3, 5, 8, 15, tzinfo=jobs.KST))
    assert jobs.run_job(conn, cfg, T, only="gdelt", step_funcs=recorder.funcs()) == {}
    assert jobs.run_job(conn, cfg, T, only="signals", step_funcs=recorder.funcs()) == {}
    assert recorder.calls == ["gdelt", "signals"]


def test_gkg_signal_requires_timely_source_receipt(conn, cfg, monkeypatch):
    observed = []

    def run(db, start, end, run_cfg):
        observed.append(run_cfg.get("gdelt_unavailable_date"))
        return pd.DataFrame([{"N_base": 0, "N_intraday": 0, "h": 0.0, "flags": ""}])

    monkeypatch.setattr(jobs.pipeline, "run", run)
    ctx = jobs.JobContext(conn, cfg, date.fromisoformat(T))
    jobs.step_signals(ctx)
    for received_at in ("2025-03-05T08:01:00+09:00", "2025-03-05T07:59:59+09:00"):
        jobs._record(conn, ctx.trade_date, "gdelt", "ok", started_at=None,
                     finished_at="2025-03-05T08:01:00+09:00", message=f"source=gkg received_at={received_at}")
        jobs.step_signals(ctx)
    assert observed == [T, T, None]


def test_gkg_rerun_that_passes_deadline_keeps_prior_decision(conn, cfg, monkeypatch):
    now = datetime(2025, 3, 5, 7, 55, tzinfo=jobs.KST)
    monkeypatch.setattr(jobs, "now_kst", lambda: now)
    original = Recorder(fail={"gdelt"})
    jobs.run_job(conn, cfg, T, phase="morning", step_funcs=original.funcs())
    rerun = Recorder()

    def passes_deadline(ctx):
        nonlocal now
        now = datetime(2025, 3, 5, 8, 0, tzinfo=jobs.KST)
        raise jobs.StepError("GKG receipt deadline expired")

    funcs = {**rerun.funcs(), "gdelt": passes_deadline}
    assert jobs.run_job(conn, cfg, T, phase="morning", retry_failed=True, step_funcs=funcs) == {"gdelt": "failed"}
    assert "signals" not in rerun.calls and _statuses(conn)["signals"] == "ok"


def test_rerun_is_idempotent(conn, cfg):
    rec = Recorder()
    jobs.run_job(conn, cfg, T, step_funcs=rec.funcs())
    jobs.run_job(conn, cfg, T, step_funcs=rec.funcs())
    assert rec.calls == list(jobs.STEPS) * 2
    assert conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0] == len(jobs.STEPS)


def test_only_step(conn, cfg):
    rec = Recorder()
    jobs.run_job(conn, cfg, T, phase="prepare", only="signals", step_funcs=rec.funcs())
    assert rec.calls == ["signals"]
    with pytest.raises(ValueError):
        jobs.run_job(conn, cfg, T, only="orders", step_funcs=rec.funcs())


def test_non_session_skipped(conn, cfg):
    rec = Recorder()
    res = jobs.run_job(conn, cfg, HOLIDAY, step_funcs=rec.funcs())
    assert rec.calls == []
    assert set(res.values()) == {"skipped"}
    assert _statuses(conn, HOLIDAY) == {s: "skipped" for s in jobs.STEPS}
    assert jobs.exit_code(res) == 0


def test_default_trade_date():
    kst = jobs.KST
    # 화요일 18:00 → 수요일, 수요일 07:00 → 당일, 금요일 18:00 → 다음 월요일
    assert jobs.default_trade_date("prepare", datetime(2025, 3, 4, 18, 0, tzinfo=kst)) == date(2025, 3, 5)
    assert jobs.default_trade_date("prepare", datetime(2025, 3, 5, 7, 0, tzinfo=kst)) == date(2025, 3, 5)
    assert jobs.default_trade_date("prepare", datetime(2025, 3, 7, 18, 0, tzinfo=kst)) == date(2025, 3, 10)
    assert jobs.default_trade_date("morning", datetime(2025, 3, 8, 7, 0, tzinfo=kst)) == date(2025, 3, 8)


# ---------------------------------------------------------------------------
# 실제 단계 함수 (수집기 monkeypatch)
# ---------------------------------------------------------------------------


def test_step_spot_requires_prev_close(conn, cfg, monkeypatch):
    calls = {}

    def fake_fetch(symbol, start, end):
        calls["range"] = (start, end)
        return pd.DataFrame({"Open": [100.0], "Close": [101.0]}, index=pd.to_datetime([PREV]))

    monkeypatch.setattr(market_mod, "fetch_fdr", fake_fetch)
    ctx = jobs.JobContext(conn=conn, cfg=cfg, trade_date=date.fromisoformat(T))
    assert "close=101.0" in jobs.step_spot(ctx)
    assert calls["range"][1] == PREV  # 당일 미확정 봉은 받지 않는다

    monkeypatch.setattr(market_mod, "fetch_fdr", lambda *a: pd.DataFrame({"Open": [], "Close": []}))
    conn.execute("DELETE FROM market_daily")
    with pytest.raises(jobs.StepError):
        jobs.step_spot(ctx)


def test_step_gdelt_failure_and_deadline(conn, cfg, monkeypatch):
    seen = {}

    def fake_collect(c, t, cf, *, enforce_deadline=True, **kw):
        seen["deadline"] = enforce_deadline
        raise gdelt_mod.GdeltError("deadline")

    monkeypatch.setattr(gdelt_mod, "collect_for_trade_date", fake_collect)
    res = jobs.run_job(conn, cfg, T, only="gdelt")
    assert res == {"gdelt": "failed"} and seen["deadline"] is True
    jobs.run_job(conn, cfg, T, only="gdelt", force=True)
    assert seen["deadline"] is False


def test_signals_runs_after_failed_collectors(conn, cfg, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setattr(market_mod, "fetch_fdr", boom)
    monkeypatch.setattr(gdelt_mod, "collect_for_trade_date", boom)
    funcs = dict(jobs.STEP_FUNCS)
    funcs["futures"] = lambda ctx: "skip"
    funcs["fomc"] = lambda ctx: "skip"
    res = jobs.run_job(conn, cfg, T, step_funcs=funcs)
    assert res == {"spot": "failed", "futures": "ok", "fomc": "ok", "gdelt": "failed", "signals": "failed"}
    flags = conn.execute("SELECT flags FROM signals_daily WHERE date = ?", (T,)).fetchone()[0]
    assert "spot_missing" in flags and "gdelt_missing" in flags


def test_cli_daily_exit_code_and_log(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("db_path: data/t.db\nraw_dir: data/raw\nlm_version: test\n", encoding="utf-8")
    rec = Recorder(fail={"gdelt"})
    monkeypatch.setattr(jobs, "STEP_FUNCS", rec.funcs())
    code = cli.main(["--config", str(cfg_path), "daily", "--date", T, "--phase", "morning"])
    assert code == 1
    assert rec.calls == ["spot", "fomc", "gdelt", "signals"]
    assert (tmp_path / "data" / "logs" / "jobs-20250305.log").exists()
    assert cli.main(["--config", str(cfg_path), "daily", "--date", T, "--retry-failed", "--only", "gdelt"]) == 1
    rec.fail.clear()
    assert cli.main(["--config", str(cfg_path), "daily", "--date", T, "--retry-failed"]) == 0
    assert rec.calls[-3:] == ["futures", "gdelt", "signals"]


def test_job_lock_releases_after_use(tmp_path):
    path = tmp_path / "run.lock"
    with jobs.job_lock(path), pytest.raises(jobs.LockTimeout), jobs.job_lock(path, timeout_sec=0):
        pytest.fail("같은 DB의 작업이 중복 실행됨")
    with jobs.job_lock(path, timeout_sec=0):
        assert path.exists()


def test_cli_coverage_summary(conn, cfg):
    conn.execute("INSERT INTO market_daily VALUES (?, 1, 1)", (PREV,))
    conn.execute("INSERT INTO futures_daily VALUES (?, 'CONT', '2025-03-13', 1, 1, 10)", (PREV,))
    conn.commit()
    rows = cli.coverage_rows(conn, cfg, PREV, T)
    assert [r["date"] for r in rows] == [PREV, T]
    assert rows[0]["spot"] == "Y" and rows[0]["futures"] == "CONT"
    s = cli.summarize_coverage(rows)
    assert s["sessions"] == 2 and s["spot_missing"] == 1 and s["gdelt_missing"] == 2 and s["signals_missing"] == 2


def _ok_collect(c, t, cf, *, enforce_deadline=True, **kw):
    return {"gkg": {"received_at": "2025-03-04T22:10:00+00:00", "job_id": "j", "row_count": 24, "last_batches": 4}}


def test_step_gdelt_backfills_recent_gap_up_to_previous_session(conn, cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(gdelt_mod, "collect_for_trade_date", _ok_collect)
    monkeypatch.setattr(
        gdelt_mod, "backfill_gkg",
        lambda c, start, end, cf: calls.append((str(start), str(end))) or {"total_chunks": 5, "fetched_chunks": 2},
    )
    ctx = jobs.JobContext(conn=conn, cfg={**cfg, "gdelt_catchup_days": 30}, trade_date=date.fromisoformat(T))
    msg = jobs.step_gdelt(ctx)
    assert calls == [("2025-02-03", PREV)]
    assert msg.startswith("source=gkg received_at=") and msg.endswith("catchup=2/5")


def test_step_gdelt_catchup_failure_keeps_today_ok(conn, cfg, monkeypatch):
    def boom(*a, **k):
        raise gdelt_mod.GdeltError("quota")

    monkeypatch.setattr(gdelt_mod, "collect_for_trade_date", _ok_collect)
    monkeypatch.setattr(gdelt_mod, "backfill_gkg", boom)
    assert jobs.run_job(conn, cfg, T, only="gdelt") == {"gdelt": "ok"}
    assert jobs.get_status(conn, T)["gdelt"]["message"].endswith("catchup=failed")


def test_step_gdelt_catchup_runs_even_when_today_fails(conn, cfg, monkeypatch):
    calls = []

    def late(*a, **k):
        raise gdelt_mod.GdeltError("deadline")

    monkeypatch.setattr(gdelt_mod, "collect_for_trade_date", late)
    monkeypatch.setattr(gdelt_mod, "backfill_gkg",
                        lambda *a: calls.append(1) or {"total_chunks": 1, "fetched_chunks": 1})
    assert jobs.run_job(conn, cfg, T, only="gdelt") == {"gdelt": "failed"}
    assert calls == [1]


def test_step_gdelt_catchup_can_be_disabled(conn, cfg, monkeypatch):
    monkeypatch.setattr(gdelt_mod, "collect_for_trade_date", _ok_collect)
    monkeypatch.setattr(gdelt_mod, "backfill_gkg", lambda *a: pytest.fail("백필하면 안 된다"))
    ctx = jobs.JobContext(conn=conn, cfg={**cfg, "gdelt_catchup_days": 0}, trade_date=date.fromisoformat(T))
    assert jobs.step_gdelt(ctx).endswith("catchup=off")
