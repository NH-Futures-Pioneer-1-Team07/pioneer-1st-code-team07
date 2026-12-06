"""백엔드 서버 안에서 alt_hedge 일별 작업을 정해진 시각에 실행한다.

| 시각 (KST, 월~금) | 실행 | 놓쳤을 때 서버 시작 직후 실행하는 시각 범위 |
|---|---|---|
| 07:00 | prepare(`retry_failed`) → morning | 07:00 ~ 08:00 (GDELT 마감 전) |
| 18:00 | prepare(`retry_failed`) | 18:00 ~ 24:00 |

- 서버가 시작하면 실행 범위 안의 슬롯을 먼저 실행하고, 이어서 `recovery.recover`로 꺼져 있던 동안 빠진
  데이터와 신호를 채운다.
- 작업은 이벤트 루프를 막지 않도록 별도 데몬 스레드에서 실행한다.
- 같은 DB 작업은 `jobs.job_lock`으로 한 번에 하나만 실행된다 (CLI `daily`와도 겹치지 않는다).
- 휴장일은 `jobs.run_job`이 `skipped`로 기록한다.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator

from alt_hedge import jobs, recovery
from alt_hedge.config import load_config
from alt_hedge.db import init_db

logger = logging.getLogger(__name__)

KST = jobs.KST
WEEKDAYS = frozenset(range(5))
POLL_SECONDS = 60  # 노트북 잠자기 뒤에도 시각을 다시 확인한다.


@dataclass(frozen=True)
class Run:
    phase: str
    retry_failed: bool = False


@dataclass(frozen=True)
class Slot:
    at: time
    runs: tuple[Run, ...]
    run_until: time  # 이 시각이 지나면 놓친 실행을 하지 않는다.


SLOTS = (
    Slot(time(7, 0), (Run("prepare", retry_failed=True), Run("morning")), time(8, 0)),
    Slot(time(18, 0), (Run("prepare", retry_failed=True),), time(23, 59, 59)),
)


def next_slot(now: datetime) -> tuple[datetime, Slot]:
    """`now` 이후 첫 실행 시각과 슬롯."""
    now = now.astimezone(KST)
    for days in range(8):
        day = now.date() + timedelta(days=days)
        if day.weekday() not in WEEKDAYS:
            continue
        for slot in SLOTS:
            when = datetime.combine(day, slot.at, KST)
            if when > now:
                return when, slot
    raise RuntimeError("다음 실행 시각을 찾지 못함")


def due_slot(now: datetime) -> Slot | None:
    """`now`가 실행 가능 범위 안인 슬롯 (서버가 정시를 놓쳤을 때 쓴다)."""
    now = now.astimezone(KST)
    if now.weekday() not in WEEKDAYS:
        return None
    for slot in SLOTS:
        if slot.at <= now.time() < slot.run_until:
            return slot
    return None


@contextmanager
def _job_log(cfg: dict[str, Any], trade_date: Any) -> Iterator[None]:
    """실행 동안 `data/logs/jobs-YYYYMMDD.log`에도 alt_hedge 로그를 남긴다."""
    path = jobs.log_dir_for(cfg) / f"jobs-{trade_date:%Y%m%d}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    package_logger = logging.getLogger("alt_hedge")
    package_logger.addHandler(handler)
    try:
        yield
    finally:
        package_logger.removeHandler(handler)
        handler.close()


def run_slot(slot: Slot, cfg: dict[str, Any]) -> dict[str, dict[str, str]]:
    """슬롯의 phase를 차례로 실행하고 {phase: 단계별 결과}를 반환한다."""
    lock_path = Path(cfg["db_path"]).parent / "jobs.lock"
    out: dict[str, dict[str, str]] = {}
    for run in slot.runs:
        trade_date = jobs.default_trade_date(run.phase)
        with _job_log(cfg, trade_date):
            try:
                with jobs.job_lock(lock_path):
                    conn = init_db(cfg["db_path"])
                    try:
                        out[run.phase] = jobs.run_job(
                            conn, cfg, trade_date, phase=run.phase, retry_failed=run.retry_failed
                        )
                    finally:
                        conn.close()
            except Exception:
                logger.exception("일별 작업 실패 phase=%s trade_date=%s", run.phase, trade_date)
                continue
            logger.info("일별 작업 결과 phase=%s trade_date=%s %s", run.phase, trade_date, out[run.phase])
    return out


def run_recovery(cfg: dict[str, Any]) -> dict[str, str]:
    """잠금을 잡고 빠진 데이터·신호를 복구한다."""
    lock_path = Path(cfg["db_path"]).parent / "jobs.lock"
    with _job_log(cfg, jobs.now_kst().date()):
        with jobs.job_lock(lock_path):
            conn = init_db(cfg["db_path"])
            try:
                out = recovery.recover(conn, cfg)
            finally:
                conn.close()
        logger.info("복구 결과 %s", out)
    return out


SlotRunner = Callable[[Slot, dict[str, Any]], Any]
RecoveryRunner = Callable[[dict[str, Any]], Any]


class DailyJobScheduler:
    """서버 수명 동안 일별 작업 시각을 기다렸다가 실행한다."""

    def __init__(
        self,
        cfg: dict[str, Any] | None = None,
        *,
        clock: Callable[[], datetime] = jobs.now_kst,
        runner: SlotRunner = run_slot,
        recover: RecoveryRunner | None = run_recovery,
        poll_seconds: float = POLL_SECONDS,
    ) -> None:
        self.cfg = cfg if cfg is not None else load_config()
        self._clock = clock
        self._runner = runner
        self._recover = recover
        self._done: set[tuple[Any, time]] = set()
        self._poll = poll_seconds
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        _ensure_console_log()
        self._task = asyncio.create_task(self._loop(), name="alt-hedge-scheduler")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _loop(self) -> None:
        await self._run_due("서버 시작 시각이 %s 실행 범위 안이라 바로 실행")
        if self._recover is not None:
            await self._in_thread(lambda: self._recover(self.cfg), "빠진 데이터 복구")
        while True:
            # 복구가 길어져 정시를 지났어도 실행 범위 안이면 실행한다.
            await self._run_due("%s 작업 실행")
            when, slot = next_slot(self._clock())
            logger.info("다음 일별 작업 %s", when.isoformat(timespec="minutes"))
            while (remaining := (when - self._clock()).total_seconds()) > 0:
                await asyncio.sleep(min(self._poll, remaining))
            if self._clock() >= datetime.combine(when.date(), slot.run_until, KST):
                logger.warning("%s 작업 실행 범위가 지나 건너뜀", when.isoformat(timespec="minutes"))
                self._done.add((when.date(), slot.at))

    async def _run_due(self, message: str) -> None:
        now = self._clock()
        slot = due_slot(now)
        key = (now.astimezone(KST).date(), slot.at) if slot else None
        if slot is None or key in self._done:
            return
        logger.info(message, slot.at)
        self._done.add(key)
        await self._run(slot)

    async def _run(self, slot: Slot) -> None:
        await self._in_thread(lambda: self._runner(slot, self.cfg), f"일별 작업 슬롯 {slot.at}")

    async def _in_thread(self, fn: Callable[[], Any], label: str) -> None:
        loop = asyncio.get_running_loop()
        done: asyncio.Future[Any] = loop.create_future()

        def settle(result: Any, error: BaseException | None) -> None:
            if done.done():
                return
            if error is None:
                done.set_result(result)
            else:
                done.set_exception(error)

        def target() -> None:
            result, error = None, None
            try:
                result = fn()
            except BaseException as exc:  # 스레드 예외를 이벤트 루프로 넘긴다
                error = exc
            try:
                loop.call_soon_threadsafe(settle, result, error)
            except RuntimeError:  # 서버 종료로 루프가 닫힘
                pass

        # 서버 종료를 막지 않도록 데몬 스레드를 쓴다 (BigQuery 재시도는 최대 수십 분 걸린다).
        threading.Thread(target=target, name="alt-hedge-jobs", daemon=True).start()
        try:
            await done
        except Exception:
            logger.exception("%s 중 오류", label)


def _ensure_console_log() -> None:
    package_logger = logging.getLogger("alt_hedge")
    if any(getattr(h, "_alt_hedge_console", False) for h in package_logger.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    handler._alt_hedge_console = True  # type: ignore[attr-defined]
    package_logger.addHandler(handler)
    package_logger.setLevel(logging.INFO)
    package_logger.propagate = False
