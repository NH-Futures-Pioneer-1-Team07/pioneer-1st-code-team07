import asyncio
from datetime import datetime

from alt_hedge import scheduler
from alt_hedge.scheduler import KST, SLOTS, DailyJobScheduler, due_slot, next_slot

MORNING, EVENING = SLOTS


def kst(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=KST)


def test_next_slot_picks_weekday_times_in_order():
    assert next_slot(kst("2026-12-03T06:59")) == (kst("2026-12-03T07:00"), MORNING)
    assert next_slot(kst("2026-12-03T07:00")) == (kst("2026-12-03T18:00"), EVENING)
    assert next_slot(kst("2026-12-03T18:30")) == (kst("2026-12-04T07:00"), MORNING)


def test_next_slot_skips_weekend():
    # 2026-12-04는 금요일
    assert next_slot(kst("2026-12-04T18:00")) == (kst("2026-12-07T07:00"), MORNING)
    assert next_slot(kst("2026-12-05T12:00")) == (kst("2026-12-07T07:00"), MORNING)


def test_due_slot_only_inside_run_window():
    assert due_slot(kst("2026-12-03T06:59")) is None
    assert due_slot(kst("2026-12-03T07:30")) is MORNING
    assert due_slot(kst("2026-12-03T08:00")) is None
    assert due_slot(kst("2026-12-03T19:00")) is EVENING
    assert due_slot(kst("2026-12-05T07:30")) is None


def test_slots_keep_existing_daily_phases():
    assert [(r.phase, r.retry_failed) for r in MORNING.runs] == [("prepare", True), ("morning", False)]
    assert [(r.phase, r.retry_failed) for r in EVENING.runs] == [("prepare", True)]


class FakeClock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


async def _drive(clock, runner, *, advance_to: datetime | None = None, recover=None):
    sched = DailyJobScheduler({"db_path": "unused"}, clock=clock, runner=runner, recover=recover, poll_seconds=0.01)
    sched.start()
    await asyncio.sleep(0.05)
    if advance_to is not None:
        clock.now = advance_to
        await asyncio.sleep(0.1)
    await sched.stop()


def test_scheduler_runs_missed_slot_on_start_then_waits():
    ran = []
    clock = FakeClock(kst("2026-12-03T07:20"))
    asyncio.run(_drive(clock, lambda slot, cfg: ran.append(slot.at)))
    assert ran == [MORNING.at]


def test_scheduler_runs_slot_when_time_arrives():
    ran = []
    clock = FakeClock(kst("2026-12-03T12:00"))
    asyncio.run(_drive(clock, lambda slot, cfg: ran.append(slot.at), advance_to=kst("2026-12-03T18:00:01")))
    assert ran == [EVENING.at]


def test_scheduler_skips_slot_when_woken_after_window():
    ran = []
    clock = FakeClock(kst("2026-12-03T06:00"))
    asyncio.run(_drive(clock, lambda slot, cfg: ran.append(slot.at), advance_to=kst("2026-12-03T09:00")))
    assert ran == []


def test_scheduler_survives_runner_error():
    calls = []

    def runner(slot, cfg):
        calls.append(slot.at)
        raise RuntimeError("boom")

    clock = FakeClock(kst("2026-12-03T07:10"))
    asyncio.run(_drive(clock, runner, advance_to=kst("2026-12-03T18:00:01")))
    assert calls == [MORNING.at, EVENING.at]


def test_run_slot_runs_each_phase_with_lock(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(scheduler.jobs, "default_trade_date", lambda phase: datetime(2026, 12, 3).date())
    monkeypatch.setattr(
        scheduler.jobs, "run_job",
        lambda conn, cfg, t, *, phase, retry_failed: calls.append((t.isoformat(), phase, retry_failed)) or {"spot": "ok"},
    )
    out = scheduler.run_slot(MORNING, {"db_path": str(tmp_path / "alt.db")})
    assert calls == [("2026-12-03", "prepare", True), ("2026-12-03", "morning", False)]
    assert out == {"prepare": {"spot": "ok"}, "morning": {"spot": "ok"}}
    assert (tmp_path / "logs" / "jobs-20261203.log").exists()


def test_scheduler_runs_due_slot_before_recovery():
    order = []
    clock = FakeClock(kst("2026-12-03T07:20"))
    asyncio.run(_drive(clock, lambda slot, cfg: order.append(("slot", slot.at)),
                       recover=lambda cfg: order.append(("recover",))))
    assert order == [("slot", MORNING.at), ("recover",)]


def test_scheduler_runs_slot_that_came_due_during_recovery():
    order = []
    clock = FakeClock(kst("2026-12-03T06:50"))

    def recover(cfg):
        order.append(("recover",))
        clock.now = kst("2026-12-03T07:05")  # 복구가 정시를 넘김

    asyncio.run(_drive(clock, lambda slot, cfg: order.append(("slot", slot.at)), recover=recover))
    assert order == [("recover",), ("slot", MORNING.at)]


def test_scheduler_recovers_even_outside_windows():
    order = []
    clock = FakeClock(kst("2026-12-03T13:00"))
    asyncio.run(_drive(clock, lambda slot, cfg: order.append("slot"), recover=lambda cfg: order.append("recover")))
    assert order == ["recover"]
