"""7주차 삼성전자 동적 헤지 대시보드 (읽기 전용).

`alt_hedge` SQLite를 요청마다 새로 열어 읽고 닫는다. 외부 API를 부르거나 데이터를 쓰지 않는다.
"""

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request

from alt_hedge import dashboard
from alt_hedge.db import connect, init_db

router = APIRouter(prefix="/api/hedge")

_schema_ready: set[str] = set()
_backtest_cache: dict[str, tuple[tuple, dict[str, Any]]] = {}  # price_source → (키, 결과)
_lock = threading.Lock()


def _cfg(request: Request) -> dict[str, Any]:
    return request.app.state.alt_hedge_cfg


@contextmanager
def _conn(cfg: dict[str, Any]) -> Iterator[sqlite3.Connection]:
    path = str(cfg["db_path"])
    with _lock:
        if path not in _schema_ready:
            # 처음 한 번만 표가 없을 때 만든다 (서버 스케줄러·CLI와 같은 스키마).
            init_db(path).close()
            _schema_ready.add(path)
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


def _mtimes(path: str) -> tuple[int | None, ...]:
    """DB 본 파일과 WAL 파일의 수정 시각 (WAL 모드는 체크포인트 전까지 본 파일이 그대로다)."""
    out = []
    for p in (path, f"{path}-wal"):
        try:
            out.append(os.stat(p).st_mtime_ns)
        except OSError:
            out.append(None)
    return tuple(out)


def _date(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as error:
        raise HTTPException(400, f"{name}는 YYYY-MM-DD 형식이어야 합니다.") from error


@router.get("/overview")
def overview(request: Request) -> dict[str, Any]:
    """최근 두 거래일 신호, 보유 월물, 데이터 최신일, 스케줄러 다음 실행."""
    enabled = bool(request.app.state.settings.alt_hedge_scheduler)
    with _conn(_cfg(request)) as conn:
        return dashboard.overview(conn, _cfg(request), scheduler_enabled=enabled)


@router.get("/signals")
def signals(request: Request, start: str | None = None, end: str | None = None) -> dict[str, Any]:
    """거래일별 신호. `start`·`end`(YYYY-MM-DD)를 빼면 전체. 날짜 오름차순."""
    s, e = _date(start, "start"), _date(end, "end")
    with _conn(_cfg(request)) as conn:
        return {"rows": dashboard.signal_rows(conn, _cfg(request), s, e)}


@router.get("/fomc")
def fomc(request: Request) -> dict[str, Any]:
    """FOMC 성명서별 LM 점수와 반영 거래일. 날짜 내림차순."""
    with _conn(_cfg(request)) as conn:
        return dashboard.fomc(conn, _cfg(request))


@router.get("/jobs")
def jobs(request: Request, limit: int = Query(60, ge=1, le=1000)) -> dict[str, Any]:
    """일별 작업 기록. 거래일 내림차순, 같은 날은 spot·futures·fomc·gdelt·signals 순."""
    with _conn(_cfg(request)) as conn:
        return {"rows": dashboard.job_rows(conn, limit)}


@router.get("/backtest")
def backtest(request: Request, price_source: Literal["futures", "spot"] = "futures") -> dict[str, Any]:
    """전략·무헤지·h_mkt 단독 백테스트. 신호·가격이 없으면 400."""
    cfg = _cfg(request)
    with _conn(cfg) as conn:
        count, last = conn.execute("SELECT count(*), max(date) FROM signals_daily").fetchone()
        if not count:
            raise HTTPException(400, "백테스트를 계산할 수 없습니다: 저장된 신호(signals_daily)가 없습니다.")
        key = (str(cfg["db_path"]), price_source, count, last, _mtimes(cfg["db_path"]))
        cached = _backtest_cache.get(price_source)
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            result = dashboard.backtest_result(conn, cfg, price_source)
        except ValueError as error:
            raise HTTPException(400, f"백테스트를 계산할 수 없습니다: {error}") from error
    _backtest_cache[price_source] = (key, result)
    return result
