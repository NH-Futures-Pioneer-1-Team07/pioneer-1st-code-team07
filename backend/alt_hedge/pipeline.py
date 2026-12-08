"""거래일별 헤지 신호 파이프라인 (`signals_daily` 저장).

백테스트(기간)와 라이브(08:00 KST 단일 거래일)가 같은 코드를 쓴다.
거래일 T의 신호는 T 08:00 KST 이전에 알 수 있는 정보만 사용한다.

| 신호 | T에서 사용하는 정보 |
|---|---|
| h_base | 직전 거래일(T-1)까지의 종가 (T 종가 미사용) |
| h_news | T 07:00 KST까지의 GDELT 시간봉으로 계산한 전 거래일 대비 톤 급락 |
| h_add | 상한·반올림을 적용한 당일 추가 계약의 현물 대비 비율 |
| h_cb | T 08:00 KST 이전에 발표된 최근 FOMC 성명서 (참고 전용) |

flags (쉼표 구분):

| flag | 의미 |
|---|---|
| spot_missing | 직전 거래일 종가 없음 → 기본 계약 유지, 장중 추가 없음 |
| mkt_warmup | EWMA·목표변동성 미확정 → 기본 계약 유지, 장중 추가 없음 |
| gdelt_missing | GDELT 미수집 → h_news = 0 (§5) |
| gdelt_gkg | 해당 실행에서 BigQuery GKG 시간봉 사용 |
| gdelt_zero | 구간 기사 0건 |
| gdelt_na | 상태는 정상이나 h_news NaN(백분위 이력 부족 등) → h_news = 0 |
| cb_score_missing | 반영 대상 성명서에 `lm_version` 점수 행 없음 → h_cb = 0 |
| band_hold | 시장 헤지비율과 마지막 적용값의 차이가 밴드 미만 → 기본 계약 유지 |

`N_target`은 호환용 `N_base` 별칭이다. `N_intraday`는 장중에만 보유한다.
"""

from __future__ import annotations

import argparse
import bisect
import logging
import math
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from alt_hedge import signals
from alt_hedge.collect import gdelt as gdelt_mod
from alt_hedge.config import load_config
from alt_hedge.db import has_intraday_columns, init_db

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")
DECISION_TIME_KST = time(8, 0)
GDELT_HISTORY_DAYS = 400

SIGNAL_COLUMNS = [
    "date",
    "sigma_prev",
    "sigma_target",
    "h_base",
    "p_T",
    "p_V",
    "h_news",
    "h_cb",
    "cb_doc_date",
    "cb_age",
    "h_add",
    "h",
    "N_target",
    "flags",
    "N_base",
    "N_intraday",
]


def _parse_date(d: str | date) -> date:
    return gdelt_mod.parse_date(d)


def _isnan(x: Any) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x))


def _num(x: Any) -> float | None:
    if x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) else v


# ---------------------------------------------------------------------------
# h_base
# ---------------------------------------------------------------------------


def _load_spot_closes(conn: sqlite3.Connection, spot_start: str) -> pd.Series:
    rows = conn.execute(
        "SELECT date, spot_close FROM market_daily WHERE date >= ? AND spot_close IS NOT NULL ORDER BY date",
        (spot_start,),
    ).fetchall()
    return pd.Series(
        [float(r[1]) for r in rows],
        index=[str(r[0])[:10] for r in rows],
        dtype=float,
    )


def _sigma_after_close(closes: pd.Series, cfg: dict[str, Any]) -> pd.DataFrame:
    """종가 날짜 d마다 'd 종가까지 반영한' sigma·목표·h_base를 반환한다.

    `compute_h_base`의 행 i 값은 행 i-1 종가까지만 사용하므로, 마지막 종가 뒤에
    더미 행을 붙여 한 칸씩 당긴다. 결과의 d 행이 d 다음 거래일의 신호가 된다.
    """
    if closes.empty:
        return pd.DataFrame(columns=["sigma_prev", "sigma_target", "h_base"])
    sentinel = (pd.Timestamp(closes.index[-1]) + pd.Timedelta(days=1)).date().isoformat()
    ext = pd.concat([closes, pd.Series([closes.iloc[-1]], index=[sentinel])])
    out = signals.compute_h_base(
        ext,
        train_start=str(cfg.get("train_start", "2023-01-01")),
        train_end=str(cfg.get("train_end", "2024-12-31")),
        ewma_lambda=float(cfg.get("ewma_lambda", 0.94)),
    )
    shifted = out.iloc[1:].copy()
    shifted.index = closes.index
    return shifted


# ---------------------------------------------------------------------------
# h_news
# ---------------------------------------------------------------------------


def _load_gdelt(conn: sqlite3.Connection, start: date, end: date, cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    hist_start = start - timedelta(days=GDELT_HISTORY_DAYS)
    if not conn.execute(
        "SELECT 1 FROM gdelt_gkg_hourly WHERE norm IS NOT NULL LIMIT 1"
    ).fetchone():
        return {}
    df = gdelt_mod.compute_daily_gdelt_metrics(
        conn,
        hist_start,
        end,
        end_offset_hours=int(cfg.get("gdelt_end_offset_hours", 1)),
        pct_window=int(cfg.get("pct_window", 252)),
        tone_threshold=float(cfg.get("gdelt_tone_threshold", 0.75)),
    )
    out: dict[str, dict[str, Any]] = {}
    if df is None or df.empty:
        return out
    has_status = "status" in df.columns
    for rec in df.to_dict("records"):
        key = str(rec["date"])[:10]
        out[key] = {
            "p_T": _num(rec.get("p_T")),
            "p_V": _num(rec.get("p_V")),
            "h_news": _num(rec.get("h_news")),
            "status": str(rec["status"]) if has_status and rec.get("status") is not None else "ok",
        }
    return out


# ---------------------------------------------------------------------------
# h_cb
# ---------------------------------------------------------------------------


def _parse_release_utc(release_utc: str | None, doc_date: str) -> datetime:
    if release_utc:
        ts = pd.Timestamp(release_utc)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        return ts.tz_convert("UTC").to_pydatetime()
    # 발표 시각이 없으면 FOMC 표준 발표 시각(14:00 ET)으로 가정한다.
    logger.warning("FOMC %s release_utc 없음 → 14:00 America/New_York로 가정", doc_date)
    d = _parse_date(doc_date)
    return datetime(d.year, d.month, d.day, 14, 0, tzinfo=NY).astimezone(timezone.utc)


def effective_date_kst(release: datetime) -> date:
    """08:00 KST가 발표 시각 이후(같거나 늦은)인 첫 달력일을 반환한다."""
    rk = release.astimezone(KST)
    d = rk.date()
    if rk.timetz().replace(tzinfo=None) > DECISION_TIME_KST:
        d += timedelta(days=1)
    return d


def _load_fomc(conn: sqlite3.Connection, version: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT d.doc_date, d.release_utc, s.delta_lm, s.doc_date IS NOT NULL AS has_score
        FROM fomc_docs d
        LEFT JOIN fomc_lm_scores s ON s.doc_date = d.doc_date AND s.version = ?
        ORDER BY d.doc_date
        """,
        (version,),
    ).fetchall()
    docs = []
    for r in rows:
        release = _parse_release_utc(r[1], str(r[0]))
        docs.append(
            {
                "doc_date": str(r[0])[:10],
                "release": release,
                "eff_date": effective_date_kst(release),
                "delta_lm": _num(r[2]),
                "has_score": bool(r[3]),
            }
        )
    return docs


# ---------------------------------------------------------------------------
# 리밸런싱 상태
# ---------------------------------------------------------------------------


def _target_contracts(h: float, shares: float, mult: float) -> int:
    return math.floor(h * shares / mult + 0.5)


def _split_flags(flags: str | None) -> list[str]:
    return [f for f in (flags or "").split(",") if f]


def _market_band_holds(h_base: float, anchor: float | None, band: float) -> bool:
    return anchor is not None and abs(h_base - anchor) < band


def _load_market_anchor(conn: sqlite3.Connection, before: str, start: str, band: float) -> float | None:
    """저장된 기본 밴드 앵커를 읽고, 전환 전 데이터는 시장 신호만으로 복원한다."""
    if has_intraday_columns(conn):
        row = conn.execute(
            """
            SELECT h_base FROM signals_daily
            WHERE date < ? AND h_base IS NOT NULL AND N_base IS NOT NULL AND N_intraday IS NOT NULL
              AND instr(',' || coalesce(flags, '') || ',', ',band_hold,') = 0
            ORDER BY date DESC LIMIT 1
            """,
            (before,),
        ).fetchone()
        if row is not None:
            return float(row[0])

    anchor = None
    rows = conn.execute(
        """
        SELECT h_base FROM signals_daily
        WHERE date >= ? AND date < ? AND h_base IS NOT NULL AND N_target IS NOT NULL
        ORDER BY date
        """,
        (start, before),
    )
    for (h_base,) in rows:
        if not _market_band_holds(h_base, anchor, band):
            anchor = h_base
    return anchor


# ---------------------------------------------------------------------------
# 공개 API
# ---------------------------------------------------------------------------


def compute_signals(conn: sqlite3.Connection, start: str | date, end: str | date, cfg: dict[str, Any]) -> pd.DataFrame:
    """[start, end] KRX 거래일의 신호를 날짜순으로 계산한다 (저장하지 않음)."""
    lm_version = cfg.get("lm_version")
    d_start, d_end = _parse_date(start), _parse_date(end)
    targets = gdelt_mod.get_krx_sessions(d_start, d_end) if d_end >= d_start else []
    if not targets:
        return pd.DataFrame(columns=SIGNAL_COLUMNS)

    docs = _load_fomc(conn, str(lm_version)) if lm_version else []
    hist_start = d_start - timedelta(days=GDELT_HISTORY_DAYS)
    if docs:
        hist_start = min(hist_start, min(doc["eff_date"] for doc in docs) - timedelta(days=7))
    sessions = [s.isoformat() for s in gdelt_mod.get_krx_sessions(hist_start, d_end)]
    sess_idx = {s: i for i, s in enumerate(sessions)}
    for doc in docs:
        i = bisect.bisect_left(sessions, doc["eff_date"].isoformat())
        doc["eff_idx"] = i if i < len(sessions) else None
    docs = [doc for doc in docs if doc["eff_idx"] is not None]
    docs.sort(key=lambda doc: (doc["eff_idx"], doc["release"]))

    closes = _load_spot_closes(conn, str(cfg.get("spot_start", "2022-01-01")))
    mkt = _sigma_after_close(closes, cfg)
    unavailable_date = cfg.get("gdelt_unavailable_date")
    gd = {} if unavailable_date == d_start.isoformat() and d_start == d_end else _load_gdelt(conn, d_start, d_end, cfg)

    band = float(cfg.get("rebalance_band", 0.10))
    cap = float(cfg.get("cb_cap", 0.02))
    half_life = float(cfg.get("cb_half_life_days", 5))
    shares = float(cfg.get("shares_held", 1000))
    mult = float(cfg.get("contract_multiplier", 10))
    cap_ratio = float(cfg.get("intraday_cap_ratio", 0.20))
    if not (math.isfinite(shares) and shares > 0 and math.isfinite(mult) and mult > 0):
        raise ValueError("shares_held와 contract_multiplier는 양수여야 합니다.")
    if not 0 <= cap_ratio <= 1:
        raise ValueError("intraday_cap_ratio는 0 이상 1 이하여야 합니다.")
    max_contracts = math.floor(shares / mult)
    cap_contracts = math.floor(cap_ratio * shares / mult)
    anchor = _load_market_anchor(conn, targets[0].isoformat(), str(cfg.get("backtest_start", "2023-01-01")), band)
    n_base = min(max_contracts, _target_contracts(anchor, shares, mult)) if anchor is not None else 0
    eff_idx = [doc["eff_idx"] for doc in docs]

    records: list[dict[str, Any]] = []
    for t in targets:
        ts = t.isoformat()
        ti = sess_idx[ts]
        flags: list[str] = []
        rec: dict[str, Any] = {c: None for c in SIGNAL_COLUMNS}
        rec["date"] = ts
        rec["N_intraday"] = 0
        rec["h_add"] = 0.0

        # h_news
        flags.append("gdelt_gkg")
        g = None if ts == unavailable_date else gd.get(ts)
        status = g["status"] if g else "missing"
        if g:
            rec["p_T"], rec["p_V"] = g["p_T"], g["p_V"]
        if status == "missing":
            flags.append("gdelt_missing")
            rec["p_T"] = 0.5
            h_news = 0.0
        else:
            if status == "zero":
                flags.append("gdelt_zero")
            h_news = g["h_news"]
            if h_news is None:
                flags.append("gdelt_na")
                h_news = 0.0
        rec["h_news"] = h_news

        # h_cb: 이 거래일 08:00 KST 이전 최근 성명서 (참고 지표)
        h_cb = 0.0
        pos = bisect.bisect_right(eff_idx, ti)
        if pos > 0:
            doc = docs[pos - 1]
            age = ti - doc["eff_idx"]
            rec["cb_doc_date"], rec["cb_age"] = doc["doc_date"], age
            if not doc["has_score"]:
                flags.append("cb_score_missing")
            delta = doc["delta_lm"] if doc["delta_lm"] is not None else 0.0
            h_cb = signals.compute_h_cb(delta, age, cap=cap, half_life_days=half_life)
        rec["h_cb"] = h_cb
        # h_base: 직전 거래일 종가까지
        prev = sessions[ti - 1] if ti > 0 else None
        if prev is None or prev not in mkt.index:
            flags.append("spot_missing")
            rec["flags"] = ",".join(flags)
            records.append(rec)
            continue
        m = mkt.loc[prev]
        rec["sigma_prev"] = _num(m["sigma_prev"])
        rec["sigma_target"] = _num(m["sigma_target"])
        h_base = _num(m["h_base"])
        rec["h_base"] = h_base
        if h_base is None:
            flags.append("mkt_warmup")
        else:
            market_target = _target_contracts(h_base, shares, mult)
            if _market_band_holds(h_base, anchor, band):
                flags.append("band_hold")
            else:
                anchor = h_base
                n_base = min(max_contracts, market_target)
            raw_add = _target_contracts(max(h_base, h_news), shares, mult) - market_target
            rec["N_intraday"] = min(cap_contracts, max(0, raw_add), max_contracts - n_base)

        rec["N_target"] = rec["N_base"] = n_base
        rec["h_add"] = rec["N_intraday"] * mult / shares
        rec["h"] = (n_base + rec["N_intraday"]) * mult / shares
        rec["flags"] = ",".join(flags)
        records.append(rec)

    df = pd.DataFrame(records, columns=SIGNAL_COLUMNS)
    for column in ("N_target", "N_base", "N_intraday", "cb_age"):
        df[column] = df[column].astype("Int64")
    return df


def store_signals(conn: sqlite3.Connection, df: pd.DataFrame) -> int:
    """`signals_daily`에 날짜 기준으로 업서트하고 저장 행 수를 반환한다."""
    if df is None or df.empty:
        return 0
    rows = []
    for rec in df[SIGNAL_COLUMNS].to_dict("records"):
        row = {}
        for k, v in rec.items():
            if v is None or v is pd.NA or (isinstance(v, float) and math.isnan(v)):
                row[k] = None
            elif k in ("N_target", "N_base", "N_intraday", "cb_age"):
                row[k] = int(v)
            elif k in ("date", "cb_doc_date", "flags"):
                row[k] = str(v)
            else:
                row[k] = float(v)
        rows.append(row)
    cols = ", ".join(SIGNAL_COLUMNS)
    params = ", ".join(f":{c}" for c in SIGNAL_COLUMNS)
    updates = ", ".join(f"{c} = excluded.{c}" for c in SIGNAL_COLUMNS if c != "date")
    with conn:
        conn.executemany(
            f"INSERT INTO signals_daily ({cols}) VALUES ({params}) ON CONFLICT(date) DO UPDATE SET {updates}",
            rows,
        )
    return len(rows)


def run(conn: sqlite3.Connection, start: str | date, end: str | date, cfg: dict[str, Any]) -> pd.DataFrame:
    """신호를 계산해 저장하고 계산 결과를 반환한다."""
    df = compute_signals(conn, start, end, cfg)
    store_signals(conn, df)
    return df


def load_signals(conn: sqlite3.Connection, start: str | date, end: str | date) -> pd.DataFrame:
    columns = SIGNAL_COLUMNS if has_intraday_columns(conn) else [
        *SIGNAL_COLUMNS[:-2], "NULL AS N_base", "NULL AS N_intraday"
    ]
    rows = conn.execute(
        f"SELECT {', '.join(columns)} FROM signals_daily WHERE date >= ? AND date <= ? ORDER BY date",
        (_parse_date(start).isoformat(), _parse_date(end).isoformat()),
    ).fetchall()
    return pd.DataFrame([tuple(r) for r in rows], columns=SIGNAL_COLUMNS)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="삼성전자 동적 헤지 일별 신호 파이프라인")
    parser.add_argument("--config", default=None, help="config.yaml 경로")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, help_text in (("run", "신호 계산 후 signals_daily 저장"), ("show", "저장된 signals_daily 출력")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--start", required=True, help="시작 거래일 YYYY-MM-DD")
        p.add_argument("--end", default=None, help="종료 거래일 YYYY-MM-DD (기본: start)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_cli().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    cfg = load_config(args.config)
    conn = init_db(cfg["db_path"])
    end = args.end or args.start
    try:
        if args.cmd == "run":
            df = run(conn, args.start, end, cfg)
            if df.empty:
                print(f"{args.start} ~ {end} 구간에 KRX 거래일이 없습니다.")
                return 0
        else:
            df = load_signals(conn, args.start, end)
        with pd.option_context("display.width", 200, "display.max_columns", None):
            print(df.to_string(index=False))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
