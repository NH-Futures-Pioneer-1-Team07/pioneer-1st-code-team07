"""거래일 T 일별 작업 러너 (`job_runs` 기록).

OS 스케줄러가 정해진 시각에 한 번씩 실행한다 (상시 스케줄러 없음, 설계 §5).
주문 실행은 범위에서 제외한다.

| 단계 | 하는 일 | 실패 시 신호 처리 |
|---|---|---|
| spot | T-10일 ~ 직전 거래일(T-1) 현물 일봉 수집, T-1 종가 확인 | `spot_missing` → 신호 없음 |
| futures | 직전 거래일(T-1) 월물·연결선물 일봉 수집 | 신호에 영향 없음 |
| fomc | 새 FOMC 성명서 확인·수집 후 `lm_version`으로 채점 | 이전 성명서로 계산 |
| gdelt | `[E(T)-7일, E(T)]` 수집 (08:00 KST 마감), I(T) 커버 확인 | `gdelt_missing` → h_gdelt = 0 |
| signals | `pipeline.run(T, T)` | - |

| 단계 묶음(phase) | 단계 | 권장 실행 시각 (KST) |
|---|---|---|
| prepare | spot, futures, fomc | 직전 거래일 18:00, 당일 07:00 (`--retry-failed`) |
| morning | spot(미완료 시만), fomc, gdelt, signals | 당일 07:00 |
| all | spot, futures, fomc, gdelt, signals | 수동 실행 |

- 단계는 정해진 순서로 실행하고, 한 단계가 실패해도 다음 단계(특히 signals)는 실행한다.
- 모든 단계는 upsert라 다시 실행해도 결과가 같다.
- `--retry-failed`는 `job_runs` 상태가 `ok`가 아닌 단계만 실행한다.
- `--only STEP`은 phase와 무관하게 그 단계만 실행한다.
- `--force`는 GDELT 08:00 KST 마감을 적용하지 않는다 (사후 복구용).
- T가 KRX 거래일이 아니면 단계를 실행하지 않고 `skipped`로 기록한다.
- 같은 DB에 대한 작업은 파일 잠금으로 한 번에 하나만 실행한다.
- 이번 실행에서 실패한 단계가 하나라도 있으면 종료 코드가 1이다.
"""

from __future__ import annotations

import errno
import logging
import sqlite3
import time as _time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator

from alt_hedge import pipeline
from alt_hedge.collect import fomc as fomc_mod
from alt_hedge.collect import futures as futures_mod
from alt_hedge.collect import gdelt as gdelt_mod
from alt_hedge.collect import market as market_mod
from alt_hedge.collect.nh import load_settings

try:
    import fcntl
except ImportError:  # Windows
    import msvcrt

    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

KST = gdelt_mod.KST
STEPS = ("spot", "futures", "fomc", "gdelt", "signals")
PHASES: dict[str, tuple[str, ...]] = {
    "prepare": ("spot", "futures", "fomc"),
    "morning": ("spot", "fomc", "gdelt", "signals"),
    "all": STEPS,
}
# phase 안에서 `ok`가 아닐 때만 실행하는 따라잡기 단계 (morning 단독 실행 지원)
CATCHUP: dict[str, frozenset[str]] = {"morning": frozenset({"spot"})}
LOCK_TIMEOUT_SEC = 30 * 60
MESSAGE_MAX = 500


class StepError(RuntimeError):
    """단계는 끝났으나 필요한 데이터가 없음."""


class LockTimeout(RuntimeError):
    """다른 작업이 잠금을 오래 잡고 있음."""


@dataclass
class JobContext:
    conn: sqlite3.Connection
    cfg: dict[str, Any]
    trade_date: date
    force: bool = False
    extras: dict[str, Any] = field(default_factory=dict)


StepFn = Callable[[JobContext], str]


# ---------------------------------------------------------------------------
# 날짜
# ---------------------------------------------------------------------------


def now_kst() -> datetime:
    return datetime.now(KST)


def is_session(d: date) -> bool:
    return bool(gdelt_mod.get_krx_sessions(d, d))


def previous_session(d: date) -> date:
    sessions = gdelt_mod.get_krx_sessions(d - timedelta(days=20), d - timedelta(days=1))
    if not sessions:
        raise StepError(f"{d} 직전 KRX 거래일을 찾지 못함")
    return sessions[-1]


def default_trade_date(phase: str, now: datetime | None = None) -> date:
    """`--date`가 없을 때의 거래일.

    - prepare: 결정 시각(08:00 KST)이 아직 지나지 않은 첫 KRX 거래일
      (18:00 실행 → 다음 거래일, 07:00 실행 → 당일).
    - morning·all: 오늘(KST). 오늘이 거래일이 아니면 skipped로 기록된다.
    """
    now = (now or now_kst()).astimezone(KST)
    today = now.date()
    if phase != "prepare":
        return today
    start = today if now.time() < pipeline.DECISION_TIME_KST else today + timedelta(days=1)
    sessions = gdelt_mod.get_krx_sessions(start, start + timedelta(days=20))
    return sessions[0] if sessions else start


# ---------------------------------------------------------------------------
# job_runs
# ---------------------------------------------------------------------------


def _ts() -> str:
    return now_kst().isoformat(timespec="seconds")


def get_status(conn: sqlite3.Connection, trade_date: date | str) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT step, status, started_at, finished_at, message FROM job_runs WHERE trade_date = ?",
        (str(trade_date)[:10],),
    ).fetchall()
    return {r[0]: {"status": r[1], "started_at": r[2], "finished_at": r[3], "message": r[4]} for r in rows}


def _record(
    conn: sqlite3.Connection,
    trade_date: date,
    step: str,
    status: str,
    *,
    started_at: str | None,
    finished_at: str | None,
    message: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO job_runs (trade_date, step, status, started_at, finished_at, message)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(trade_date, step) DO UPDATE SET
            status = excluded.status,
            started_at = excluded.started_at,
            finished_at = excluded.finished_at,
            message = excluded.message
        """,
        (trade_date.isoformat(), step, status, started_at, finished_at, (message or "")[:MESSAGE_MAX] or None),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# 단계
# ---------------------------------------------------------------------------


def step_spot(ctx: JobContext) -> str:
    prev = previous_session(ctx.trade_date)
    last = ctx.conn.execute(
        "SELECT MAX(date) FROM market_daily WHERE date <= ? AND spot_close > 0", (prev.isoformat(),)
    ).fetchone()[0]
    start = prev - timedelta(days=market_mod.DAILY_LOOKBACK_DAYS)
    if last is not None:
        start = min(start, date.fromisoformat(last) + timedelta(days=1))
    # 장중 미확정 봉을 저장하지 않도록 직전 거래일까지만 받는다.
    res = market_mod.collect_spot(ctx.conn, start, prev, ctx.cfg)
    row = ctx.conn.execute(
        "SELECT spot_close FROM market_daily WHERE date = ? AND spot_close IS NOT NULL", (prev.isoformat(),)
    ).fetchone()
    if row is None:
        raise StepError(f"직전 거래일 {prev} 현물 종가 없음 (upserted={res.get('upserted')})")
    return f"prev={prev} close={row[0]} upserted={res.get('upserted')}"


def nh_client(cfg: dict[str, Any]) -> futures_mod.NHClient:
    return futures_mod.NHClient(settings=load_settings(cfg.get("nh_env_file")))


def step_futures(ctx: JobContext) -> str:
    prev = previous_session(ctx.trade_date)
    client = ctx.extras.get("nh_client") or nh_client(ctx.cfg)
    res = futures_mod.collect_daily(
        ctx.conn, client, prev, roll_days_before_expiry=int(ctx.cfg.get("roll_days_before_expiry", 2))
    )
    if not ctx.conn.execute(
        "SELECT 1 FROM futures_daily WHERE date = ? AND fut_code = ? AND open > 0 AND close > 0 AND volume > 0",
        (prev.isoformat(), res["front"]),
    ).fetchone():
        raise StepError(f"직전 거래일 {prev} 선물 {res['front']} 유효 일봉 없음")
    cont = res.get("continuous", {})
    return f"prev={prev} front={res.get('front')} contracts={res.get('contracts')} cont_stored={cont.get('stored')}"


def _fomc_fetcher(cfg: dict[str, Any]) -> fomc_mod.PoliteFetcher:
    raw_dir = Path(cfg.get("raw_dir") or Path(cfg["db_path"]).parent / "raw") / "fomc"
    return fomc_mod.PoliteFetcher(raw_dir)


def step_fomc(ctx: JobContext) -> str:
    version = ctx.cfg.get("lm_version")
    if not version:
        raise StepError("config lm_version이 비어 있음")
    row = ctx.conn.execute("SELECT MAX(doc_date) FROM fomc_docs").fetchone()
    start = row[0] or str(ctx.cfg.get("fomc_start", "2021-12-01"))
    end = datetime.now(fomc_mod.ET).date().isoformat()
    fetch = ctx.extras.get("fomc_fetch") or _fomc_fetcher(ctx.cfg)
    res = fomc_mod.collect_statements(ctx.conn, start, end, fetch)
    scores = fomc_mod.score_docs(ctx.conn, str(version))
    latest = scores[-1]["doc_date"] if scores else None
    return f"new={res.get('stored')} latest={latest} version={version}"


def step_gdelt(ctx: JobContext) -> str:
    res = gdelt_mod.collect_for_trade_date(ctx.conn, ctx.trade_date, ctx.cfg, enforce_deadline=not ctx.force)
    source = ctx.cfg.get("gdelt_history_source", "doc")
    if source == "gkg":
        info = res["gkg"]
        return (f"source=gkg received_at={info['received_at']} job_id={info['job_id']} "
                f"hours={info['row_count']} last_batches={info['last_batches']}")
    df = gdelt_mod.compute_daily_gdelt_metrics(
        ctx.conn,
        ctx.trade_date,
        ctx.trade_date,
        end_offset_hours=int(ctx.cfg.get("gdelt_end_offset_hours", 1)),
        pct_window=int(ctx.cfg.get("pct_window", 252)),
        tone_threshold=float(ctx.cfg.get("gdelt_tone_threshold", 0.75)),
        source=source,
    )
    status = str(df["status"].iloc[0]) if df is not None and not df.empty and "status" in df.columns else "missing"
    rows = {m: (v or {}).get("row_count") for m, v in (res or {}).items()}
    if status == "missing":
        raise StepError(f"I(T) 구간 수집 미완료 (rows={rows})")
    return f"status={status} rows={rows}"


def step_signals(ctx: JobContext) -> str:
    cfg = ctx.cfg
    if cfg.get("gdelt_history_source") == "gkg" and not ctx.force:
        job = get_status(ctx.conn, ctx.trade_date).get("gdelt", {})
        if not _gkg_received_in_time(job, ctx.trade_date, cfg):
            cfg = {**cfg, "gdelt_unavailable_date": ctx.trade_date.isoformat()}
    df = pipeline.run(ctx.conn, ctx.trade_date, ctx.trade_date, cfg)
    if df is None or df.empty:
        raise StepError("신호 행이 계산되지 않음")
    rec = df.iloc[-1]
    n = rec["N_target"]
    if "spot_missing" in (rec["flags"] or "").split(","):
        # pipeline.run이 저장한 거래 보류 행은 상태 확인에 사용한다.
        raise StepError("직전 거래일 현물 종가 없음 (리밸런싱 보류)")
    return f"h={rec['h']} N_target={None if n is None or str(n) == '<NA>' else int(n)} flags={rec['flags'] or ''}"


def _gkg_received_in_time(job: dict[str, Any], trade_date: date, cfg: dict[str, Any]) -> bool:
    message = job.get("message") or ""
    prefix = "source=gkg received_at="
    if job.get("status") != "ok" or not message.startswith(prefix):
        return False
    try:
        received = datetime.fromisoformat(message.removeprefix(prefix).partition(" ")[0])
    except ValueError:
        return False
    cutoff = gdelt_mod.cutoff_utc_for_trade_date(trade_date, int(cfg.get("gdelt_end_offset_hours", 1)))
    deadline = gdelt_mod.deadline_utc_for_trade_date(trade_date, str(cfg.get("gdelt_deadline", "08:00")))
    return received.tzinfo is not None and cutoff <= received < deadline


STEP_FUNCS: dict[str, StepFn] = {
    "spot": step_spot,
    "futures": step_futures,
    "fomc": step_fomc,
    "gdelt": step_gdelt,
    "signals": step_signals,
}


# ---------------------------------------------------------------------------
# 잠금·로그
# ---------------------------------------------------------------------------


@contextmanager
def job_lock(lock_path: Path, timeout_sec: float = LOCK_TIMEOUT_SEC) -> Iterator[None]:
    """같은 DB에 대한 작업을 직렬화한다 (prepare·morning 07:00 동시 실행 대비)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as f:
        f.seek(0)
        deadline = _time.monotonic() + timeout_sec
        while True:
            try:
                if fcntl is None:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                remaining = deadline - _time.monotonic()
                if remaining <= 0:
                    raise LockTimeout(f"잠금 대기 {timeout_sec:.0f}초 초과: {lock_path}")
                _time.sleep(min(5, remaining))
        try:
            yield
        finally:
            if fcntl is None:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f, fcntl.LOCK_UN)


def log_dir_for(cfg: dict[str, Any]) -> Path:
    return Path(cfg["db_path"]).parent / "logs"


def setup_logging(cfg: dict[str, Any], trade_date: date, verbose: bool = False) -> Path:
    """`data/logs/jobs-YYYYMMDD.log`(거래일 기준)와 stderr에 로그를 남긴다."""
    path = log_dir_for(cfg) / f"jobs-{trade_date:%Y%m%d}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    for h in list(root.handlers):
        if getattr(h, "_alt_hedge_job", False):
            root.removeHandler(h)
            h.close()
    for h in (logging.FileHandler(path, encoding="utf-8"), logging.StreamHandler()):
        h.setFormatter(fmt)
        h._alt_hedge_job = True  # type: ignore[attr-defined]
        root.addHandler(h)
    # httpx 요청 URL 로그는 줄인다.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return path


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------


def plan_steps(
    status: dict[str, dict[str, Any]],
    *,
    phase: str = "all",
    only: str | None = None,
    retry_failed: bool = False,
) -> list[str]:
    """이번 실행에서 돌릴 단계를 순서대로 반환한다."""
    if only:
        if only not in STEPS:
            raise ValueError(f"알 수 없는 단계: {only} (가능: {', '.join(STEPS)})")
        steps = [only]
    else:
        if phase not in PHASES:
            raise ValueError(f"알 수 없는 phase: {phase} (가능: {', '.join(PHASES)})")
        catchup = CATCHUP.get(phase, frozenset())
        steps = [
            s for s in PHASES[phase] if not (s in catchup and status.get(s, {}).get("status") == "ok")
        ]
    if retry_failed:
        steps = [s for s in steps if status.get(s, {}).get("status") != "ok"]
    return steps


def run_job(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    trade_date: str | date,
    *,
    phase: str = "all",
    only: str | None = None,
    retry_failed: bool = False,
    force: bool = False,
    step_funcs: dict[str, StepFn] | None = None,
    extras: dict[str, Any] | None = None,
) -> dict[str, str]:
    """거래일 T의 단계를 실행하고 {단계: 상태}를 반환한다."""
    t = gdelt_mod.parse_date(trade_date)
    funcs = step_funcs or STEP_FUNCS
    status = get_status(conn, t)
    steps = plan_steps(status, phase=phase, only=only, retry_failed=retry_failed)
    use_gkg = cfg.get("gdelt_history_source") == "gkg"
    deadline = gdelt_mod.deadline_utc_for_trade_date(t, str(cfg.get("gdelt_deadline", "08:00"))) if use_gkg else None
    preserve_decision = deadline is not None and not force and status.get("signals", {}).get("status") == "ok"
    if use_gkg:
        if preserve_decision and now_kst() >= deadline:
            steps = [step for step in steps if step not in {"gdelt", "signals"}]
        elif not force and "gdelt" in steps and _gkg_received_in_time(status.get("gdelt", {}), t, cfg):
            steps.remove("gdelt")
        elif only is None and "gdelt" in steps and "signals" not in steps:
            steps.append("signals")
    results: dict[str, str] = {}

    if not is_session(t):
        for s in steps:
            now = _ts()
            _record(conn, t, s, "skipped", started_at=now, finished_at=now, message="KRX 거래일 아님")
            results[s] = "skipped"
        logger.info("%s는 KRX 거래일이 아님 → %s skipped", t, ",".join(steps) or "-")
        return results

    ctx = JobContext(conn=conn, cfg=cfg, trade_date=t, force=force, extras=extras or {})
    logger.info("거래일 %s phase=%s only=%s steps=%s", t, phase, only, ",".join(steps) or "-")
    for s in steps:
        if s == "signals" and preserve_decision and now_kst() >= deadline:
            continue
        started = _ts()
        _record(conn, t, s, "running", started_at=started, finished_at=None, message=None)
        try:
            msg = funcs[s](ctx)
            _record(conn, t, s, "ok", started_at=started, finished_at=_ts(), message=msg)
            results[s] = "ok"
            logger.info("[%s] ok: %s", s, msg)
        except Exception as error:  # 단계 실패는 다음 단계를 막지 않는다
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            msg = f"{type(error).__name__}: {error}"
            _record(conn, t, s, "failed", started_at=started, finished_at=_ts(), message=msg)
            results[s] = "failed"
            logger.error("[%s] failed: %s", s, msg, exc_info=not isinstance(error, StepError))
    return results


def exit_code(results: dict[str, str]) -> int:
    return 1 if any(v == "failed" for v in results.values()) else 0
