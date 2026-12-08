"""대시보드 API(`/api/hedge`)용 읽기 전용 조회.

모든 함수는 DB를 읽기만 하고 외부 API를 부르지 않는다.
반환값은 JSON으로 바로 보낼 수 있게 결측을 None, numpy·pandas 값을 파이썬 기본형으로 바꾼다.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import date, datetime, time, timedelta
from typing import Any

import pandas as pd

from alt_hedge import backtest, jobs, pipeline, scheduler, signals
from alt_hedge.collect import futures as fut_mod
from alt_hedge.collect import gdelt as gdelt_mod

KST = pipeline.KST
MIN_DATE = "1900-01-01"
MAX_DATE = "9999-12-31"
TIE_EPS = 1e-12
SLOT_LABELS = {time(7, 0): "장전", time(18, 0): "장후"}
GDELT_FIELDS = ("cnt", "nrm", "tone", "tone_drop", "lvr", "hours_present", "status")


def clean(value: Any) -> Any:
    """NaN·pd.NA·numpy 값을 JSON 기본형으로 바꾼다 (dict·list는 재귀)."""
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, bool):
        return value
    if hasattr(value, "item") and not isinstance(value, (str, bytes)):
        value = value.item()  # numpy 스칼라
    if isinstance(value, float):
        return None if math.isnan(value) or math.isinf(value) else value
    return value


def _num(x: Any) -> float | None:
    return pipeline._num(clean(x))


def _int(x: Any) -> int | None:
    v = _num(x)
    return None if v is None else int(v)


# ---------------------------------------------------------------------------
# 신호
# ---------------------------------------------------------------------------


def binding(h_base: float | None, h_news: float | None, h: float | None) -> str | None:
    """밴드·상한 적용 전 시장과 뉴스 원신호의 상대 크기."""
    if h is None:
        return None
    if h_base is None:
        return "h_news"
    if h_news is None:
        return "h_base"
    if abs(h_base - h_news) < TIE_EPS:
        return "tie"
    return "h_base" if h_base > h_news else "h_news"


def _spot_closes(conn: sqlite3.Connection, start: str, end: str) -> dict[str, float]:
    rows = conn.execute(
        "SELECT date, spot_close FROM market_daily WHERE date >= ? AND date <= ? AND spot_close IS NOT NULL",
        (start, end),
    ).fetchall()
    return {str(r[0])[:10]: float(r[1]) for r in rows}


def _gdelt_by_date(conn: sqlite3.Connection, start: str, end: str, cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    # 조회 첫날도 직전 거래일과의 톤 차이를 표시한다.
    df = gdelt_mod.compute_daily_gdelt_metrics(
        conn,
        date.fromisoformat(start) - timedelta(days=20),
        end,
        end_offset_hours=int(cfg.get("gdelt_end_offset_hours", 1)),
        pct_window=int(cfg.get("pct_window", 252)),
        tone_threshold=float(cfg.get("gdelt_tone_threshold", 0.75)),
    )
    out: dict[str, dict[str, Any]] = {}
    for rec in df.to_dict("records"):
        g = {k: clean(rec.get(k)) for k in GDELT_FIELDS}
        g["hours_present"] = _int(g["hours_present"])
        out[str(rec["date"])[:10]] = g
    return out


def signal_rows(
    conn: sqlite3.Connection, cfg: dict[str, Any], start: str | None = None, end: str | None = None
) -> list[dict[str, Any]]:
    """`signals_daily` 행에 현물 종가·결정 쪽·GDELT 원본 지표를 붙여 날짜 오름차순으로 반환한다."""
    df = pipeline.load_signals(conn, start or MIN_DATE, end or MAX_DATE)
    if df.empty:
        return []
    first, last = str(df["date"].iloc[0]), str(df["date"].iloc[-1])
    sessions = [s.isoformat() for s in gdelt_mod.get_krx_sessions(date.fromisoformat(first) - timedelta(days=20), last)]
    prev_of = dict(zip(sessions[1:], sessions[:-1]))
    closes = _spot_closes(conn, sessions[0] if sessions else first, last)
    gd = _gdelt_by_date(conn, first, last, cfg)

    rows = []
    for rec in df.to_dict("records"):
        d = str(rec["date"])[:10]
        row: dict[str, Any] = {"date": d}
        row["spot_close"] = closes.get(d)
        prev = prev_of.get(d)
        row["spot_close_prev"] = closes.get(prev) if prev else None
        for k in ("sigma_prev", "sigma_target", "h_base", "p_T", "p_V", "h_news", "h_cb"):
            row[k] = _num(rec[k])
        row["cb_doc_date"] = clean(rec["cb_doc_date"])
        row["cb_age"] = _int(rec["cb_age"])
        row["h_add"] = _num(rec["h_add"])
        row["h"] = _num(rec["h"])
        row["N_target"] = _int(rec["N_target"])
        row["n_base"] = _int(rec["N_base"])
        row["n_intraday"] = _int(rec["N_intraday"])
        row["flags"] = pipeline._split_flags(clean(rec["flags"]))
        has_comparable_signals = row["n_intraday"] is None or row["h_base"] is not None
        row["binding"] = binding(row["h_base"], row["h_news"], row["h"]) if has_comparable_signals else None
        row["gdelt"] = gd.get(d)
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# 개요
# ---------------------------------------------------------------------------


def _params(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "shares_held": int(cfg.get("shares_held", 1000)),
        "contract_multiplier": int(cfg.get("contract_multiplier", 10)),
        "rebalance_band": float(cfg.get("rebalance_band", 0.10)),
        "intraday_cap_ratio": float(cfg.get("intraday_cap_ratio", 0.20)),
        "ewma_lambda": float(cfg.get("ewma_lambda", 0.94)),
        "train_start": str(cfg.get("train_start", "2023-01-01")),
        "train_end": str(cfg.get("train_end", "2024-12-31")),
        "pct_window": int(cfg.get("pct_window", 252)),
        "gdelt_tone_threshold": float(cfg.get("gdelt_tone_threshold", 0.75)),
        "cb_cap": float(cfg.get("cb_cap", 0.02)),
        "cb_half_life_days": float(cfg.get("cb_half_life_days", 5)),
        "lm_version": cfg.get("lm_version"),
        "cost_rate": float(cfg.get("cost_rate", backtest.DEFAULT_COST_RATE)),
        "roll_days_before_expiry": int(cfg.get("roll_days_before_expiry", 2)),
    }


def contract_for(trade_date: str, cfg: dict[str, Any]) -> dict[str, str]:
    c = fut_mod.front_contract(trade_date, int(cfg.get("roll_days_before_expiry", 2)))
    return {"expiry": c.expiry.isoformat(), "label": f"{c.year}-{c.month:02d} 월물"}


def freshness(conn: sqlite3.Connection) -> dict[str, str | None]:
    def one(sql: str) -> str | None:
        v = conn.execute(sql).fetchone()[0]
        return None if v is None else str(v)

    return {
        "spot": one("SELECT max(date) FROM market_daily WHERE spot_close IS NOT NULL"),
        "futures": one("SELECT max(date) FROM futures_daily"),
        "fomc": one("SELECT max(doc_date) FROM fomc_docs"),
        "gdelt": one("SELECT max(ts_utc) FROM gdelt_gkg_hourly WHERE norm IS NOT NULL"),
        "signals": one("SELECT max(date) FROM signals_daily"),
    }


def scheduler_info(enabled: bool, now: datetime | None = None) -> dict[str, Any]:
    when, slot = scheduler.next_slot(now or datetime.now(KST))
    name = SLOT_LABELS.get(slot.at, slot.at.strftime("%H:%M"))
    phases = "→".join(run.phase for run in slot.runs)
    return {"enabled": enabled, "next_run": when.isoformat(), "next_label": f"{name} ({phases})"}


def overview(
    conn: sqlite3.Connection, cfg: dict[str, Any], *, scheduler_enabled: bool, now: datetime | None = None
) -> dict[str, Any]:
    now = (now or datetime.now(KST)).astimezone(KST)
    last_two = conn.execute("SELECT date FROM signals_daily ORDER BY date DESC LIMIT 2").fetchall()
    rows = signal_rows(conn, cfg, str(last_two[-1][0]), str(last_two[0][0])) if last_two else []
    latest = rows[-1] if rows else None
    previous = rows[-2] if len(rows) > 1 else None
    return {
        "as_of": now.replace(microsecond=0).isoformat(),
        "params": _params(cfg),
        "latest": latest,
        "previous": previous,
        "contract": contract_for(latest["date"], cfg) if latest else None,
        "freshness": freshness(conn),
        "scheduler": scheduler_info(scheduler_enabled, now),
    }


# ---------------------------------------------------------------------------
# FOMC
# ---------------------------------------------------------------------------


def fomc(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    version = cfg.get("lm_version")
    cap = float(cfg.get("cb_cap", 0.02))
    half_life = float(cfg.get("cb_half_life_days", 5))
    rows = conn.execute(
        """
        SELECT d.doc_date, d.release_utc, d.url, d.word_count, s.lm_count, s.lm_rate, s.delta_lm
        FROM fomc_docs d
        LEFT JOIN fomc_lm_scores s ON s.doc_date = d.doc_date AND s.version = ?
        ORDER BY d.doc_date DESC
        """,
        (version,),
    ).fetchall()
    out = []
    for r in rows:
        doc_date = str(r[0])[:10]
        release = pipeline._parse_release_utc(r[1], doc_date)
        delta = _num(r[6])
        out.append(
            {
                "doc_date": doc_date,
                "release_utc": r[1],
                "effective_date": pipeline.effective_date_kst(release).isoformat(),
                "url": r[2],
                "word_count": _int(r[3]),
                "lm_count": _int(r[4]),
                "lm_rate": _num(r[5]),
                "delta_lm": delta,
                "h_cb_peak": signals.compute_h_cb(delta or 0.0, 0, cap=cap, half_life_days=half_life),
            }
        )
    return {"version": version, "cap": cap, "half_life_days": half_life, "reference_only": True, "rows": out}


# ---------------------------------------------------------------------------
# 작업 기록
# ---------------------------------------------------------------------------


def job_rows(conn: sqlite3.Connection, limit: int = 60) -> list[dict[str, Any]]:
    order = " ".join(f"WHEN '{s}' THEN {i}" for i, s in enumerate(jobs.STEPS))
    rows = conn.execute(
        f"SELECT trade_date, step, status, started_at, finished_at, message FROM job_runs "
        f"ORDER BY trade_date DESC, CASE step {order} ELSE {len(jobs.STEPS)} END, step LIMIT ?",
        (limit,),
    ).fetchall()
    keys = ("trade_date", "step", "status", "started_at", "finished_at", "message")
    return [dict(zip(keys, tuple(r))) for r in rows]


# ---------------------------------------------------------------------------
# 백테스트
# ---------------------------------------------------------------------------


def _records(df: pd.DataFrame) -> list[dict[str, Any]]:
    return [clean(rec) for rec in df.to_dict("records")] if df is not None and not df.empty else []


def backtest_result(conn: sqlite3.Connection, cfg: dict[str, Any], price_source: str = "futures") -> dict[str, Any]:
    """`run_backtest` 결과를 날짜별 전략 비교 형태로 바꾼다. 계산할 수 없으면 ValueError."""
    res = backtest.run_backtest(conn, cfg, price_source=price_source)
    daily = res["daily"]
    by_date: dict[str, dict[str, Any]] = {}
    columns = ["date", "strategy", "equity", "n", "n_base", "n_intraday", "cost", "roll", "proxy"]
    for rec in daily[columns].to_dict("records"):
        d, s = str(rec["date"]), rec["strategy"]
        row = by_date.setdefault(
            d, {"date": d, "equity": {}, "n": {}, "n_base": {}, "n_intraday": {}, "cost": {}, "roll": False, "proxy": False}
        )
        row["equity"][s] = clean(rec["equity"])
        for key in ("n", "n_base", "n_intraday"):
            row[key][s] = _int(rec[key])
        if s != "no_hedge":
            row["cost"][s] = clean(rec["cost"])
        if s == "strategy":
            row["roll"] = bool(rec["roll"])
            row["proxy"] = bool(rec["proxy"])
    return {
        "params": clean(res["params"]),
        "periods": {k: list(v) for k, v in res["periods"].items()},
        "strategies": [{"id": s, "label": backtest.STRATEGY_LABELS[s]} for s in backtest.STRATEGIES],
        "metrics": _records(res["metrics"]),
        "signal_stats": _records(res["signal_stats"]),
        "daily": [by_date[d] for d in sorted(by_date)],
    }
