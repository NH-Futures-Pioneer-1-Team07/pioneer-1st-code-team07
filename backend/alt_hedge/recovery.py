"""서버가 꺼져 있던 동안 빠진 원천 데이터와 신호를 채운다.

서버 스케줄러가 시작할 때 한 번 실행한다. CLI는 `python -m alt_hedge.cli recover`.

| 대상 | 채우는 범위 | 방법 |
|---|---|---|
| spot | 가장 이른 빠진 날 ~ 종가가 확정된 마지막 거래일 | FinanceDataReader 기간 조회 (기존 행은 upsert) |
| futures | 같은 범위에서 보유 월물 일봉이 없는 거래일 | NH 조회를 거래일마다 실행 (현물 대용 없이 선물 가격으로 채움) |
| fomc | 마지막 성명서 이후 ~ 오늘 | 새 성명서 수집·`lm_version` 채점 |
| gdelt | 가장 이른 빠진 날 - `gdelt_catchup_days` ~ E(마지막 결정 거래일) | BigQuery GKG 7일 단위 백필 (이미 있는 구간은 건너뜀) |
| signals | 07:00 컷오프가 지난 마지막 거래일까지의 빠진 날 | 과거는 날짜순 `pipeline.run(d, d)`, 오늘은 라이브 규칙 `jobs.step_signals` |

- 대상 거래일은 최근 `recovery_max_days`(기본 90일) 안에서 적용 가능한 신호(h 있음)가 없는 날이다.
  빠진 날이 없으면 외부 호출 없이 끝난다. 원천 데이터는 가장 이른 빠진 날부터 받는다.
- 한 대상이 실패해도 다음 대상을 진행한다.
- 복구로 만든 신호는 `job_runs`의 signals 메시지가 `recovery`로 시작한다.
  오늘 신호는 08:00 전에 만들 때 그 전에 받은 GKG가 없으면 h_news = 0(`gdelt_missing`)이다. 08:00 이후 만들면 마감을 적용하지 않고 복구한 GKG로 계산하며 `recovery late`로 남긴다.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, time, timedelta
from typing import Any

from alt_hedge import jobs, pipeline
from alt_hedge.collect import futures as futures_mod
from alt_hedge.collect import gdelt as gdelt_mod
from alt_hedge.collect import market as market_mod

logger = logging.getLogger(__name__)

KST = jobs.KST
CLOSE_CONFIRMED_KST = time(16, 0)  # KRX 정규장 15:30 마감 뒤 종가 확정 여유


def _sessions(start: date, end: date) -> list[date]:
    return gdelt_mod.get_krx_sessions(start, end) if start <= end else []


def last_closed_session(now: datetime) -> date:
    """종가가 확정된 마지막 거래일."""
    today = now.date()
    if jobs.is_session(today) and now.time() >= CLOSE_CONFIRMED_KST:
        return today
    return jobs.previous_session(today)


def last_decided_session(now: datetime, cfg: dict[str, Any]) -> date:
    """GDELT 컷오프 E(T)가 지난 마지막 거래일 (신호를 계산할 수 있는 마지막 날)."""
    today = now.date()
    offset = int(cfg.get("gdelt_end_offset_hours", 1))
    if jobs.is_session(today) and now >= gdelt_mod.cutoff_utc_for_trade_date(today, offset):
        return today
    return jobs.previous_session(today)


def missing_signal_sessions(conn: sqlite3.Connection, cfg: dict[str, Any], today: date, end: date) -> list[date]:
    """최근 `recovery_max_days`일 안에서 적용 가능한 신호(h 있음)가 없는 거래일.

    서버 시작 직후 장전 작업이 오늘 행을 먼저 써도 그 이전 공백을 놓치지 않도록
    마지막 신호 날짜가 아니라 빠진 날 집합으로 판단한다. `spot_missing`(h 없음) 행도 다시 계산한다.
    """
    floor = today - timedelta(days=int(cfg.get("recovery_max_days", 90)))
    have = {r[0] for r in conn.execute(
        "SELECT date FROM signals_daily WHERE date BETWEEN ? AND ? AND h IS NOT NULL",
        (floor.isoformat(), end.isoformat()))}
    return [d for d in _sessions(floor, end) if d.isoformat() not in have]


def _recover_spot(conn, cfg, start: date, end: date) -> str:
    if start > end:
        return "up-to-date"
    res = market_mod.collect_spot(conn, start - timedelta(days=market_mod.DAILY_LOOKBACK_DAYS), end, cfg)
    return f"{start}~{end} upserted={res.get('upserted')}"


def _recover_futures(conn, cfg, start: date, end: date, client: Any | None) -> str:
    roll = int(cfg.get("roll_days_before_expiry", 2))
    missing = []
    for d in _sessions(start, end):
        front = futures_mod.front_contract(d, roll)
        if not conn.execute(
            "SELECT 1 FROM futures_daily WHERE date = ? AND fut_code = ? AND close > 0 AND volume > 0",
            (d.isoformat(), front.code),
        ).fetchone():
            missing.append(d)
    if not missing:
        return "up-to-date"
    client = client or jobs.nh_client(cfg)
    still = []
    for d in missing:
        res = futures_mod.collect_daily(conn, client, d, roll_days_before_expiry=roll)
        if not conn.execute(
            "SELECT 1 FROM futures_daily WHERE date = ? AND fut_code = ? AND close > 0 AND volume > 0",
            (d.isoformat(), res["front"]),
        ).fetchone():
            still.append(d.isoformat())
    msg = f"requested={len(missing)} filled={len(missing) - len(still)}"
    if still:
        logger.warning("선물 일봉을 NH에서 받지 못한 거래일: %s", ",".join(still))
        msg += f" unavailable={','.join(still)}"
    return msg


def _recover_signals(conn, cfg, todo: list[date], now: datetime, extras: dict[str, Any]) -> str:
    """빠진 날을 날짜순으로 계산한다 (band_hold가 직전 적용값을 이어받도록).

    - 과거 거래일은 복구한 데이터로 사후 계산한다 (`recovery`).
    - 오늘은 `jobs.step_signals`로 계산한다. 08:00 전이면 마감 규칙을 따라 그 전에 받은 GKG가 없을 때 h_news = 0이다.
      08:00 이후 서버를 처음 열었다면 마감을 적용하지 않고(`force`) 복구한 GKG로 h_news를 계산한다.
    - 과거 공백을 채웠는데 오늘 행이 이미 있으면, 08:00 전일 때만 band_hold 기준을 맞추려 오늘을 다시 계산한다.
    """
    today = now.date()
    deadline = gdelt_mod.deadline_utc_for_trade_date(today, str(cfg.get("gdelt_deadline", "08:00")))
    past = [d for d in todo if d < today]
    made = []
    for d in past:
        df = pipeline.run(conn, d, d, cfg)
        rec = df.iloc[-1] if df is not None and not df.empty else None
        stamp = jobs._ts()
        ok = rec is not None and rec["h"] is not None and str(rec["h"]) not in ("nan", "<NA>")
        message = "recovery" + (f" h={rec['h']} flags={rec['flags'] or ''}" if rec is not None else " 신호 행 없음")
        jobs._record(conn, d, "signals", "ok" if ok else "failed", started_at=stamp, finished_at=stamp, message=message)
        made.append(d.isoformat())

    has_today = conn.execute("SELECT 1 FROM signals_daily WHERE date = ?", (today.isoformat(),)).fetchone()
    if today in todo or (past and has_today and now < deadline):
        prefix = "recovery late" if now >= deadline else "recovery"
        stamp = jobs._ts()
        try:
            msg = jobs.step_signals(jobs.JobContext(conn=conn, cfg=cfg, trade_date=today, force=now >= deadline, extras=extras))
            jobs._record(conn, today, "signals", "ok", started_at=stamp, finished_at=jobs._ts(), message=f"{prefix} {msg}")
        except jobs.StepError as error:
            jobs._record(conn, today, "signals", "failed", started_at=stamp, finished_at=jobs._ts(),
                         message=f"{prefix} {error}")
        made.append(today.isoformat())
    return f"computed={len(made)}" + (f" ({made[0]}~{made[-1]})" if made else "")


def recover(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    now: datetime | None = None,
    *,
    extras: dict[str, Any] | None = None,
) -> dict[str, str]:
    """빠진 원천 데이터를 받고 빠진 날의 신호를 계산한다. {대상: 결과 요약}을 반환한다."""
    now = (now or jobs.now_kst()).astimezone(KST)
    extras = extras or {}
    closed = last_closed_session(now)
    decided = last_decided_session(now, cfg)
    todo = missing_signal_sessions(conn, cfg, now.date(), decided)
    catchup = int(cfg.get("gdelt_catchup_days", 30))
    if not todo:
        logger.info("빠진 신호 없음 (최근 %s일)", cfg.get("recovery_max_days", 90))
        return {name: "up-to-date" for name in ("spot", "futures", "fomc", "gdelt", "signals")}
    start = todo[0]
    logger.info("빠진 신호 %d일 (%s~%s), 종가 확정 %s", len(todo), todo[0], todo[-1], closed)

    ctx = jobs.JobContext(conn=conn, cfg=cfg, trade_date=now.date(), extras=extras)
    tasks = [
        ("spot", lambda: _recover_spot(conn, cfg, start, closed)),
        ("futures", lambda: _recover_futures(conn, cfg, start, closed, extras.get("nh_client"))),
        ("fomc", lambda: jobs.step_fomc(ctx)),
        ("gdelt", lambda: str(gdelt_mod.backfill_gkg(conn, start - timedelta(days=catchup), decided, cfg))),
        ("signals", lambda: _recover_signals(conn, cfg, todo, now, extras)),
    ]
    out: dict[str, str] = {}
    for name, fn in tasks:
        try:
            out[name] = fn()
            logger.info("[recover %s] %s", name, out[name])
        except Exception as error:  # 한 대상의 실패가 다음 대상을 막지 않는다
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            out[name] = f"failed {type(error).__name__}: {error}"
            logger.error("[recover %s] %s", name, out[name], exc_info=not isinstance(error, jobs.StepError))
    return out
