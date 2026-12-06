"""삼성전자 동적 헤지 일별 백테스트.

`signals_daily`(파이프라인 결과)와 현물·주식선물 일봉으로 세 전략을 비교한다.

| 전략 id | 선물 매도 계약 수 |
|---|---|
| strategy | 기본 이월 `N_base`와 당일 청산 `N_intraday` |
| no_hedge | 0 (현물만 보유) |
| h_mkt_only | 전략과 동일한 `N_base` |

체결·손익 규칙:

| 항목 | 규칙 |
|---|---|
| 포지션 | 현물 `shares_held`주 상시 매수 + 선물 N계약 매도 (승수 `contract_multiplier`) |
| 체결 | 시가에 기본 헤지 조정과 추가 헤지 매도(09:05 근사), 종가에 추가분 환매수(15:20 근사) |
| 롤오버 | `front_contract(T, roll_days_before_expiry)`가 바뀌면 T 시가에 구 월물 청산·신 월물 진입 |
| 비용 | 모든 체결에 편도 `cost_rate`(기본 0.05%) × 가격 × 승수 × |계약 수|, 롤 두 다리 모두 포함 |
| N_base NULL·신호 없음 | 직전 기본 포지션 유지, 장중 추가 없음 (롤오버는 수행) |
| 현물 손익 | shares × (종가_T − 종가_T-1) |
| 선물 손익 | 이월분은 직전 기본 계약 수 × 승수 × (전일 종가 − 당일 시가), 당일분은 (기본 + 추가) 계약 수 × 승수 × (시가 − 종가) |
| 자산 | 초기 현물 평가액(시작 직전 거래일 종가 × shares) + 누적 손익 − 누적 비용 |

선물 가격 해석 (월물 = 만기일로 식별):

1. 같은 날짜·같은 만기의 월물 행(`fut_code` != CONT)
2. 연결선물(CONT) 행의 `expiry`가 보유 월물 만기와 같으면 그 행
3. 그 밖(롤 전후 월물 불일치, 결측 구간)은 현물 시가·종가 대용(베이시스 무시)

손익 구간(leg)의 두 가격이 모두 같은 월물 선물 가격일 때만 선물 가격을 쓰고, 하나라도
없으면 그 구간 두 가격 모두 현물로 계산한다. 서로 다른 월물 사이 수익률(롤 갭)은 계산하지 않는다.
`price_source='spot'`이면 모든 구간을 현물 대용으로 계산한다(일관된 민감도 실행).
이전 버전 저장 행은 기존 N_target 이월 규칙으로 읽을 수 있다.
"""

from __future__ import annotations

import argparse
import logging
import math
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from alt_hedge.collect import futures as fut_mod
from alt_hedge.config import PACKAGE_DIR, load_config
from alt_hedge.db import has_intraday_columns, init_db

logger = logging.getLogger(__name__)

STRATEGIES = ("strategy", "no_hedge", "h_mkt_only")
STRATEGY_LABELS = {
    "strategy": "전략 h (기본 + 장중 추가)",
    "no_hedge": "무헤지 (현물만)",
    "h_mkt_only": "h_mkt 단독",
}
PRICE_SOURCES = ("futures", "spot")
DEFAULT_PERIODS = {
    "train": ("2023-01-01", "2024-12-31"),
    "validation": ("2025-01-01", "2026-11-30"),
}
PERIOD_LABELS = {"train": "학습", "validation": "검증", "full": "전체"}
DEFAULT_COST_RATE = 0.0005
TRADING_DAYS = 252
DEFAULT_OUT_ROOT = PACKAGE_DIR / "reports"

DAILY_COLUMNS = [
    "date",
    "strategy",
    "contract_prev",
    "contract",
    "expiry",
    "n_prev",
    "n",
    "n_base",
    "n_intraday",
    "h_applied",
    "spot_close",
    "spot_pnl",
    "fut_pnl_overnight",
    "fut_pnl_intraday",
    "fut_pnl",
    "intraday_pnl",
    "intraday_cost",
    "cost",
    "total_pnl",
    "equity",
    "ret",
    "contracts_traded",
    "fills",
    "roll",
    "price_src_overnight",
    "price_src_intraday",
    "proxy",
    "signal_hold",
]


# ---------------------------------------------------------------------------
# 입력 로드
# ---------------------------------------------------------------------------


def _parse_date(d: str | date) -> date:
    return fut_mod.parse_date(d)


def _num(x: Any) -> float | None:
    if x is None or x is pd.NA:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) else v


def _load_spot(conn: sqlite3.Connection, start: str, end: str) -> list[tuple[str, float | None, float]]:
    """[start, end] 현물 (date, open, close)와 시작 직전 1개 행을 날짜순으로 반환한다."""
    prev = conn.execute(
        "SELECT date, spot_open, spot_close FROM market_daily WHERE date < ? AND spot_close IS NOT NULL "
        "ORDER BY date DESC LIMIT 1",
        (start,),
    ).fetchall()
    rows = conn.execute(
        "SELECT date, spot_open, spot_close FROM market_daily WHERE date >= ? AND date <= ? "
        "AND spot_close IS NOT NULL ORDER BY date",
        (start, end),
    ).fetchall()
    return [(str(r[0])[:10], _num(r[1]), float(r[2])) for r in list(prev) + list(rows)]


def _load_futures(conn: sqlite3.Connection, start: str, end: str) -> dict[tuple[str, str], dict[str, float | None]]:
    """(date, expiry) → {open, close}. 월물 행이 같은 만기의 CONT 행보다 우선한다."""
    rows = conn.execute(
        "SELECT date, fut_code, expiry, CASE WHEN open > 0 THEN open END, CASE WHEN close > 0 THEN close END "
        "FROM futures_daily "
        "WHERE date >= ? AND date <= ? AND expiry IS NOT NULL "
        "AND (volume IS NULL OR volume > 0) "
        "ORDER BY CASE WHEN fut_code = ? THEN 0 ELSE 1 END",
        (start, end, fut_mod.CONT_CODE),
    ).fetchall()
    out: dict[tuple[str, str], dict[str, float | None]] = {}
    for r in rows:
        key = (str(r[0])[:10], str(r[2])[:10])
        cur = out.get(key, {})
        new = {"open": _num(r[3]), "close": _num(r[4])}
        # 월물 행이 뒤에 오므로 값이 있으면 덮어쓴다.
        out[key] = {k: (new[k] if new[k] is not None else cur.get(k)) for k in ("open", "close")}
    return out


def _load_signals(conn: sqlite3.Connection, start: str, end: str) -> dict[str, dict[str, Any]]:
    intraday_columns = "N_base, N_intraday" if has_intraday_columns(conn) else "NULL, NULL"
    rows = conn.execute(
        f"SELECT date, h_mkt, h_gdelt, h_cb, h_alt, h, N_target, flags, {intraday_columns} FROM signals_daily "
        "WHERE date >= ? AND date <= ? ORDER BY date",
        (start, end),
    ).fetchall()
    out = {}
    for r in rows:
        out[str(r[0])[:10]] = {
            "h_mkt": _num(r[1]),
            "h_gdelt": _num(r[2]),
            "h_cb": _num(r[3]),
            "h_alt": _num(r[4]),
            "h": _num(r[5]),
            "N_target": None if r[6] is None else int(r[6]),
            "flags": r[7] or "",
            "N_base": None if r[8] is None else int(r[8]),
            "N_intraday": None if r[9] is None else int(r[9]),
        }
    return out


# ---------------------------------------------------------------------------
# 목표 계약 수
# ---------------------------------------------------------------------------


def _round_contracts(h: float, shares: float, mult: float) -> int:
    """파이프라인 `_target_contracts`와 같은 반올림(0.5 올림)."""
    return int(math.floor(h * shares / mult + 0.5))


def target_paths(
    dates: list[str],
    sig: dict[str, dict[str, Any]],
    *,
    shares: float,
    mult: float,
    band: float,
) -> dict[str, list[int | None]]:
    """전략별 날짜순 목표 계약 수. None이면 직전 포지션 유지."""
    strat: list[int | None] = []
    mkt: list[int | None] = []
    state: tuple[float, int] | None = None
    max_contracts = math.floor(shares / mult)
    for d in dates:
        s = sig.get(d)
        if s is not None and s.get("N_intraday") is not None:
            n_base = s["N_base"]
            if n_base is not None:
                n_base = max(0, min(n_base, max_contracts))
            strat.append(n_base)
            mkt.append(n_base)
            continue
        strat.append(None if s is None else s["N_target"])
        if s is None or s["N_target"] is None or s["h_mkt"] is None:
            # 신호 없음·spot_missing·mkt_warmup: 리밸런싱하지 않는다.
            mkt.append(None)
            continue
        h = s["h_mkt"]
        if state is not None and abs(h - state[0]) < band:
            mkt.append(state[1])
        else:
            n = _round_contracts(h, shares, mult)
            state = (h, n)
            mkt.append(n)
    return {"strategy": strat, "no_hedge": [0] * len(dates), "h_mkt_only": mkt}


# ---------------------------------------------------------------------------
# 가격 해석
# ---------------------------------------------------------------------------


@dataclass
class PriceBook:
    spot: dict[str, tuple[float, float]]  # date → (open, close)
    fut: dict[tuple[str, str], dict[str, float | None]]
    price_source: str

    def spot_px(self, d: str, field: str) -> float:
        o, c = self.spot[d]
        return o if field == "open" else c

    def fut_px(self, d: str, expiry: str, field: str) -> float | None:
        if self.price_source == "spot":
            return None
        row = self.fut.get((d, expiry))
        return None if row is None else row.get(field)

    def leg(self, expiry: str, d0: str, f0: str, d1: str, f1: str) -> tuple[float, float, str]:
        """같은 월물의 (d0 f0 → d1 f1) 두 가격. 하나라도 없으면 둘 다 현물."""
        a, b = self.fut_px(d0, expiry, f0), self.fut_px(d1, expiry, f1)
        if a is not None and b is not None:
            return a, b, "futures"
        return self.spot_px(d0, f0), self.spot_px(d1, f1), "spot"


# ---------------------------------------------------------------------------
# 시뮬레이션
# ---------------------------------------------------------------------------


def simulate(
    dates: list[str],
    targets: list[int | None],
    contracts: list[fut_mod.Contract],
    book: PriceBook,
    *,
    prev_date: str | None,
    shares: float,
    mult: float,
    cost_rate: float,
    initial_equity: float,
    strategy: str,
    intraday_targets: list[int] | None = None,
) -> pd.DataFrame:
    """시작 포지션은 0이며 장 마감 뒤에는 기본 포지션만 남는다."""
    recs: list[dict[str, Any]] = []
    n_prev = 0
    c_prev: fut_mod.Contract | None = None
    equity = initial_equity
    p = prev_date
    addons = intraday_targets if intraday_targets is not None else [0] * len(dates)
    max_contracts = math.floor(shares / mult)
    for d, target, c, addon in zip(dates, targets, contracts, addons, strict=True):
        spot_open, spot_close = book.spot[d]
        spot_prev_close = book.spot[p][1] if p is not None else spot_open
        spot_pnl = shares * (spot_close - spot_prev_close)

        n = n_prev if target is None else int(target)
        n_intraday = max(0, min(addon, max_contracts - n)) if target is not None else 0
        expiry = c.expiry.isoformat()
        cost = 0.0
        traded = 0
        fills = 0
        on_pnl = 0.0
        src_on = ""
        roll = False

        # 이월분: 직전 포지션을 구 월물로 전일 종가 → 당일 시가
        old_open_px: float | None = None
        if n_prev and c_prev is not None and p is not None:
            a, b, src_on = book.leg(c_prev.expiry.isoformat(), p, "close", d, "open")
            on_pnl = -n_prev * mult * (b - a)
            old_open_px = b

        # 당일분: 새 포지션을 보유 월물로 시가 → 종가
        o, cl, src_in = book.leg(expiry, d, "open", d, "close")
        intraday_pnl = n_intraday * mult * (o - cl)
        in_pnl = n * mult * (o - cl) + intraday_pnl
        if not (n or n_intraday):
            src_in = ""

        if n_prev and c_prev is not None and c_prev.expiry != c.expiry:
            roll = True
            cost += cost_rate * old_open_px * mult * n_prev  # 구 월물 청산
            traded += n_prev
            fills += 1
            if n:
                cost += cost_rate * o * mult * n  # 신 월물 진입
                traded += n
                fills += 1
        elif n != n_prev:
            cost += cost_rate * o * mult * abs(n - n_prev)
            traded += abs(n - n_prev)
            fills += 1

        intraday_cost = cost_rate * mult * n_intraday * (o + cl)
        if n_intraday:
            cost += intraday_cost
            traded += 2 * n_intraday
            fills += 2

        fut_pnl = on_pnl + in_pnl
        total = spot_pnl + fut_pnl - cost
        ret = total / equity if equity else math.nan
        equity += total
        recs.append(
            {
                "date": d,
                "strategy": strategy,
                "contract_prev": c_prev.code if (c_prev is not None and n_prev) else "",
                "contract": c.code if n or n_intraday else "",
                "expiry": expiry if n or n_intraday else "",
                "n_prev": n_prev,
                "n": n,
                "n_base": n,
                "n_intraday": n_intraday,
                "h_applied": n * mult / shares,
                "spot_close": spot_close,
                "spot_pnl": spot_pnl,
                "fut_pnl_overnight": on_pnl,
                "fut_pnl_intraday": in_pnl,
                "fut_pnl": fut_pnl,
                "intraday_pnl": intraday_pnl,
                "intraday_cost": intraday_cost,
                "cost": cost,
                "total_pnl": total,
                "equity": equity,
                "ret": ret,
                "contracts_traded": traded,
                "fills": fills,
                "roll": roll,
                "price_src_overnight": src_on,
                "price_src_intraday": src_in,
                "proxy": "spot" in (src_on, src_in),
                "signal_hold": target is None,
            }
        )
        n_prev, c_prev, p = n, c, d
    return pd.DataFrame(recs, columns=DAILY_COLUMNS)


def _periods(cfg: dict[str, Any], start: str, end: str) -> dict[str, tuple[str, str]]:
    periods = {
        "train": (
            str(cfg.get("backtest_train_start", cfg.get("train_start", DEFAULT_PERIODS["train"][0]))),
            str(cfg.get("backtest_train_end", cfg.get("train_end", DEFAULT_PERIODS["train"][1]))),
        ),
        "validation": (
            str(cfg.get("backtest_valid_start", DEFAULT_PERIODS["validation"][0])),
            str(cfg.get("backtest_valid_end", DEFAULT_PERIODS["validation"][1])),
        ),
        "full": (start, end),
    }
    return periods


def run_backtest(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    start: str | date | None = None,
    end: str | date | None = None,
    *,
    price_source: str = "futures",
) -> dict[str, Any]:
    """[start, end] 백테스트를 실행한다.

    반환: {"daily": 일별 손익(전략별 long), "metrics": 기간×전략 지표,
    "signal_stats": 기간별 신호 점검, "periods", "params"}.
    """
    if price_source not in PRICE_SOURCES:
        raise ValueError(f"price_source must be one of {PRICE_SOURCES}")
    start_s = _parse_date(start or cfg.get("backtest_start", DEFAULT_PERIODS["train"][0])).isoformat()
    end_s = _parse_date(end or cfg.get("backtest_end", DEFAULT_PERIODS["validation"][1])).isoformat()
    shares = float(cfg.get("shares_held", 1000))
    mult = float(cfg.get("contract_multiplier", 10))
    band = float(cfg.get("rebalance_band", 0.10))
    cap_ratio = float(cfg.get("intraday_cap_ratio", 0.20))
    if not (math.isfinite(shares) and shares > 0 and math.isfinite(mult) and mult > 0):
        raise ValueError("shares_held와 contract_multiplier는 양수여야 합니다.")
    if not 0 <= cap_ratio <= 1:
        raise ValueError("intraday_cap_ratio는 0 이상 1 이하여야 합니다.")
    cap_contracts = math.floor(cap_ratio * shares / mult)
    roll_days = int(cfg.get("roll_days_before_expiry", 2))
    cost_rate = float(cfg.get("cost_rate", DEFAULT_COST_RATE))

    spot_rows = _load_spot(conn, start_s, end_s)
    sessions = {s.isoformat() for s in fut_mod.sessions_between(_parse_date(start_s), _parse_date(end_s))}
    prev_date: str | None = None
    spot: dict[str, tuple[float, float]] = {}
    dates: list[str] = []
    last_close: float | None = None
    for d, o, c in spot_rows:
        if d < start_s:
            prev_date = d
        elif d not in sessions:
            last_close = c
            continue
        else:
            dates.append(d)
        # 시가 결측이면 직전 종가로 대체한다.
        spot[d] = (o if o is not None else (last_close if last_close is not None else c), c)
        last_close = c
    if not dates:
        raise ValueError(f"{start_s} ~ {end_s} 구간에 현물 종가가 없습니다.")

    lookup_start = prev_date or start_s
    fut = _load_futures(conn, lookup_start, end_s)
    sig = _load_signals(conn, start_s, end_s)
    book = PriceBook(spot=spot, fut=fut, price_source=price_source)
    contracts = [fut_mod.front_contract(d, roll_days) for d in dates]
    initial_equity = shares * (spot[prev_date][1] if prev_date else spot[dates[0]][0])

    paths = target_paths(dates, sig, shares=shares, mult=mult, band=band)
    intraday = [min(cap_contracts, (sig.get(d) or {}).get("N_intraday") or 0) for d in dates]
    daily = pd.concat(
        [
            simulate(
                dates,
                paths[name],
                contracts,
                book,
                prev_date=prev_date,
                shares=shares,
                mult=mult,
                cost_rate=cost_rate,
                initial_equity=initial_equity,
                strategy=name,
                intraday_targets=intraday if name == "strategy" else None,
            )
            for name in STRATEGIES
        ],
        ignore_index=True,
    )

    signal_cols = ("h_mkt", "h_gdelt", "h_cb", "h_alt", "h", "N_target", "N_base", "N_intraday", "flags")
    sig_df = pd.DataFrame(
        [
            {
                "date": d,
                "spot_ret": (spot[d][1] / spot[prev][1] - 1) if prev is not None else math.nan,
                **{k: (sig.get(d) or {}).get(k) for k in signal_cols},
                "signal_missing": d not in sig,
            }
            for d, prev in zip(dates, [prev_date] + dates[:-1])
        ]
    )
    strategy_daily = daily[daily["strategy"] == "strategy"]
    sig_df["intraday_traded"] = (strategy_daily["n_intraday"] > 0).to_numpy()
    sig_df["intraday_real_traded"] = sig_df["intraday_traded"] & (
        strategy_daily["price_src_intraday"] == "futures"
    ).to_numpy()

    periods = _periods(cfg, start_s, dates[-1])
    metrics = []
    stats = []
    for pname, (ps, pe) in periods.items():
        for name in STRATEGIES:
            sub = daily[(daily["strategy"] == name) & (daily["date"] >= ps) & (daily["date"] <= pe)]
            if sub.empty:
                continue
            metrics.append({"period": pname, "start": sub["date"].iloc[0], "end": sub["date"].iloc[-1], "strategy": name, **compute_metrics(sub)})
        ss = sig_df[(sig_df["date"] >= ps) & (sig_df["date"] <= pe)]
        if not ss.empty:
            stats.append({"period": pname, **signal_stats(ss)})

    sig_cols = sig_df[["date", "spot_ret", *signal_cols]]
    daily = daily.merge(sig_cols, on="date", how="left")
    versions = {sig[d]["N_intraday"] is not None for d in dates if d in sig}
    version = "current" if versions == {True} else "mixed" if len(versions) > 1 else "legacy"
    return {
        "daily": daily,
        "metrics": pd.DataFrame(metrics),
        "signal_stats": pd.DataFrame(stats),
        "periods": periods,
        "params": {
            "start": start_s,
            "end": dates[-1],
            "price_source": price_source,
            "shares_held": shares,
            "contract_multiplier": mult,
            "rebalance_band": band,
            "intraday_cap_ratio": cap_ratio,
            "strategy_version": version,
            "roll_days_before_expiry": roll_days,
            "cost_rate": cost_rate,
            "initial_equity": initial_equity,
            "days": len(dates),
        },
    }


# ---------------------------------------------------------------------------
# 지표
# ---------------------------------------------------------------------------


def compute_metrics(sub: pd.DataFrame) -> dict[str, Any]:
    """한 전략·한 기간의 일별 행으로 성과 지표를 계산한다. 기간 시작 자산 = 첫날 전 자산."""
    eq_end = sub["equity"].to_numpy(dtype=float)
    eq_start = float(eq_end[0] - sub["total_pnl"].iloc[0])
    curve = np.concatenate([[eq_start], eq_end])
    running_max = np.maximum.accumulate(curve)
    rets = sub["ret"].astype(float)
    intraday_traded = sub["n_intraday"] > 0
    return {
        "days": int(len(sub)),
        "total_return": float(curve[-1] / eq_start - 1),
        "ann_vol": float(rets.std(ddof=1) * math.sqrt(TRADING_DAYS)) if len(sub) > 1 else math.nan,
        "max_drawdown": float((curve / running_max - 1).min()),
        "worst_day": float(rets.min()),
        "worst_day_date": str(sub.loc[rets.idxmin(), "date"]),
        "avg_hedge_ratio": float(sub["h_applied"].mean()),
        "trade_days": int((sub["fills"] > 0).sum()),
        "intraday_trade_days": int(intraday_traded.sum()),
        "intraday_real_trade_days": int((intraday_traded & (sub["price_src_intraday"] == "futures")).sum()),
        "intraday_cost": float(sub["intraday_cost"].sum()),
        "intraday_pnl": float(sub["intraday_pnl"].sum()),
        "fills": int(sub["fills"].sum()),
        "rolls": int(sub["roll"].sum()),
        "contracts_traded": int(sub["contracts_traded"].sum()),
        "total_cost": float(sub["cost"].sum()),
        "spot_pnl": float(sub["spot_pnl"].sum()),
        "fut_pnl": float(sub["fut_pnl"].sum()),
        "total_pnl": float(sub["total_pnl"].sum()),
        "proxy_days": int(sub["proxy"].sum()),
        "signal_hold_days": int(sub["signal_hold"].sum()),
    }


def signal_stats(ss: pd.DataFrame) -> dict[str, Any]:
    """뉴스 발동과 장중 추가 체결을 구분한다."""
    h_gdelt = pd.to_numeric(ss["h_gdelt"], errors="coerce")
    h_alt = pd.to_numeric(ss["h_alt"], errors="coerce")
    h_mkt = pd.to_numeric(ss["h_mkt"], errors="coerce")
    up = ss["spot_ret"] > 0
    gd_on = h_gdelt > 0
    n_on = int(gd_on.sum())
    n_on_up = int((gd_on & up).sum())
    return {
        "days": int(len(ss)),
        "signal_days": int((~ss["signal_missing"]).sum()),
        "n_target_null_days": int(ss["N_target"].isna().sum()),
        "h_gdelt_pos_days": n_on,
        "h_gdelt_pos_freq": n_on / len(ss) if len(ss) else math.nan,
        "h_gdelt_pos_up_days": n_on_up,
        "h_gdelt_pos_up_share": n_on_up / n_on if n_on else math.nan,
        "up_day_share": float(up.mean()),
        "h_cb_pos_days": int((pd.to_numeric(ss["h_cb"], errors="coerce") > 0).sum()),
        "h_alt_gt_h_mkt_days": int((h_alt > h_mkt).sum()),
        "intraday_trade_days": int(ss["intraday_traded"].sum()),
        "intraday_real_trade_days": int(ss["intraday_real_traded"].sum()),
    }


# ---------------------------------------------------------------------------
# 보고서
# ---------------------------------------------------------------------------


def _pct(x: Any, digits: int = 2) -> str:
    v = _num(x)
    return "-" if v is None else f"{v * 100:.{digits}f}%"


def _won(x: Any) -> str:
    v = _num(x)
    return "-" if v is None else f"{v:,.0f}"


def write_report(results: dict[str, Any], out_dir: str | Path) -> Path:
    """report.md(한국어 표), daily.csv, metrics.csv, signal_stats.csv를 쓴다."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    results["daily"].to_csv(out / "daily.csv", index=False)
    results["metrics"].to_csv(out / "metrics.csv", index=False)
    results["signal_stats"].to_csv(out / "signal_stats.csv", index=False)

    p = results["params"]
    m = results["metrics"]
    version = p["strategy_version"]
    labels = dict(STRATEGY_LABELS)
    if version != "current":
        labels["strategy"] = "전략 h (이전 방식)" if version == "legacy" else "전략 h (이전·현행 신호 혼합)"
    lines = [
        "# 삼성전자 동적 헤지 백테스트",
        "",
        f"- 실행: {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        f"- 구간: {p['start']} ~ {p['end']} ({p['days']}거래일)",
        f"- 선물 가격: `{p['price_source']}`"
        + (" (월물·연결선물, 없으면 현물 대용)" if p["price_source"] == "futures" else " (전 구간 현물 대용)"),
        f"- 현물 {p['shares_held']:,.0f}주 보유, 선물 승수 {p['contract_multiplier']:,.0f}, "
        f"밴드 {p['rebalance_band']}, 만기 {p['roll_days_before_expiry']}거래일 전 롤, 편도 비용 {p['cost_rate'] * 100:.3f}%",
        f"- 전략: {labels['strategy']} (`strategy`)",
        f"- 장중 추가 한도: 현물 보유량의 {_pct(p['intraday_cap_ratio'], 1)}, 1계약부터 집행",
        f"- 초기 자산(시작 직전 종가 × 보유 주식): {_won(p['initial_equity'])}원",
        "",
        "## 기간",
        "",
        "| 기간 | 시작 | 종료 |",
        "|---|---|---|",
    ]
    for k, (s, e) in results["periods"].items():
        lines.append(f"| {PERIOD_LABELS.get(k, k)} | {s} | {e} |")

    lines += [
        "",
        "## 성과 지표",
        "",
        "| 기간 | 전략 | 거래일 | 총수익률 | 연율 변동성 | 최대낙폭 | 최악일 | 평균 이월 헤지율 | 거래일수 | 체결 | 롤 | 거래 계약 | 비용(원) | 대용 가격일 | 장중 추가일 | 추가일 중 실제 선물가 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in m.to_dict("records"):
        lines.append(
            f"| {PERIOD_LABELS.get(r['period'], r['period'])} | {labels[r['strategy']]} | {r['days']} | "
            f"{_pct(r['total_return'])} | {_pct(r['ann_vol'])} | {_pct(r['max_drawdown'])} | "
            f"{_pct(r['worst_day'])} ({r['worst_day_date']}) | {r['avg_hedge_ratio']:.3f} | {r['trade_days']} | "
            f"{r['fills']} | {r['rolls']} | {r['contracts_traded']} | {_won(r['total_cost'])} | {r['proxy_days']} | "
            f"{r['intraday_trade_days']} | {r['intraday_real_trade_days']} |"
        )

    lines += [
        "",
        "## 손익 분해 (원)",
        "",
        "장중 추가 손익과 비용은 선물 손익과 전체 비용에 각각 포함됩니다.",
        "",
        "| 기간 | 전략 | 현물 손익 | 선물 손익 | 비용 | 합계 | 장중 추가 손익(비용 전) | 장중 추가 왕복 비용 |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in m.to_dict("records"):
        lines.append(
            f"| {PERIOD_LABELS.get(r['period'], r['period'])} | {labels[r['strategy']]} | {_won(r['spot_pnl'])} | "
            f"{_won(r['fut_pnl'])} | {_won(-r['total_cost'])} | {_won(r['total_pnl'])} | "
            f"{_won(r['intraday_pnl'])} | {_won(-r['intraday_cost'])} |"
        )

    st = results["signal_stats"]
    lines += [
        "",
        "## 신호 점검",
        "",
        "| 기간 | 거래일 | 신호 있는 날 | 이월 목표 없음 | 뉴스 신호일 | 빈도 | 신호일 중 현물 상승일 | 상승일 비중 | 전체 상승일 비중 | FOMC 참고 경보일 | h_alt>h_mkt 일수 | 장중 추가일 | 실제 선물가 추가일 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in st.to_dict("records"):
        lines.append(
            f"| {PERIOD_LABELS.get(r['period'], r['period'])} | {r['days']} | {r['signal_days']} | {r['n_target_null_days']} | "
            f"{r['h_gdelt_pos_days']} | {_pct(r['h_gdelt_pos_freq'], 1)} | {r['h_gdelt_pos_up_days']} | "
            f"{_pct(r['h_gdelt_pos_up_share'], 1)} | {_pct(r['up_day_share'], 1)} | {r['h_cb_pos_days']} | "
            f"{r['h_alt_gt_h_mkt_days']} | {r['intraday_trade_days']} | {r['intraday_real_trade_days']} |"
        )

    lines += [
        "",
        "## 계산 규칙",
        "",
        "| 항목 | 규칙 |",
        "|---|---|",
        "| 체결 | 선물 시가에 기본 헤지 조정과 추가분 매도(09:05 근사), 종가에 추가분만 환매수(15:20 근사) |",
        "| 롤오버 | `front_contract(T)` 변경일 시가에 구 월물 청산·신 월물 진입, 두 다리 모두 비용 |",
        "| 비용 | 모든 체결에 편도 비용률 × 체결가 × 승수 × 계약 수. 장중 추가분은 시가·종가 양쪽에 적용 |",
        "| 현물 손익 | 보유 주식 × (종가_T − 종가_T-1) |",
        "| 선물 손익 | 이월은 직전 `n_base`만 구 월물로 평가. 장중은 `n_base + n_intraday`를 보유 월물로 평가 |",
        "| 선물 가격 | 같은 만기 월물 행 → 같은 만기 연결선물 행 → 현물 시가·종가 대용(베이시스 무시) |",
        "| 대용 규칙 | 손익 구간 두 가격 중 하나라도 선물 가격이 없으면 그 구간 전체를 현물로 계산, 월물 간 수익률 미계산 |",
        "| 신호 결측 | 이월 목표 결측이면 직전 기본 포지션 유지. 장중 추가 수량은 0 |",
        "| h_mkt 단독 | 전략 h의 `N_base`로 동일한 기본 포지션을 적용. `N_target`은 기본 목표의 호환 필드 |",
        "| 뉴스 및 FOMC | 전일 대비 톤 급락과 기사량으로 장중 추가를 결정. FOMC는 참고 지표 |",
        "| 일수익률 | 당일 손익 / 전일 자산, 연율 변동성 = 표준편차 × √252 |",
        "| 기간 지표 | 전체 구간 한 번 실행 후 기간별로 잘라 계산 (기간 시작 자산 = 직전일 자산) |",
        "| 오경보 점검 | h_gdelt>0인 날 중 현물 종가 상승(종가_T > 종가_T-1) 비중 |",
        "",
    ]
    path = out / "report.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="삼성전자 동적 헤지 백테스트")
    parser.add_argument("--config", default=None, help="config.yaml 경로")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="백테스트 실행 후 보고서 저장")
    p.add_argument("--start", default=None, help=f"시작일 (기본 {DEFAULT_PERIODS['train'][0]})")
    p.add_argument("--end", default=None, help=f"종료일 (기본 {DEFAULT_PERIODS['validation'][1]})")
    p.add_argument("--price-source", choices=PRICE_SOURCES, default="futures")
    p.add_argument("--out", default=None, help="출력 폴더 (기본 backend/alt_hedge/reports/<시각>_<가격원>)")
    return parser


def _check_saved_signals(conn: sqlite3.Connection, cfg: dict[str, Any], start: str, end: str) -> None:
    sessions = fut_mod.sessions_between(_parse_date(start), _parse_date(end))
    signals = _load_signals(conn, start, end)
    dates = [session.isoformat() for session in sessions]
    missing = [
        day for day in dates
        if day not in signals
        or signals[day]["N_intraday"] is None
        or "gdelt_gkg" not in signals[day]["flags"].split(",")
    ]
    if missing:
        raise ValueError(
            f"현행 전략 신호 누락 {len(missing)}거래일 (첫 날짜 {missing[0]}). "
            "먼저 alt_hedge.pipeline run으로 같은 기간의 신호를 저장하세요."
        )


def main(argv: list[str] | None = None) -> int:
    args = _build_cli().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    cfg = load_config(args.config)
    start = _parse_date(args.start or cfg.get("backtest_start", DEFAULT_PERIODS["train"][0])).isoformat()
    end = _parse_date(args.end or cfg.get("backtest_end", DEFAULT_PERIODS["validation"][1])).isoformat()
    conn = init_db(cfg["db_path"])
    try:
        _check_saved_signals(conn, cfg, start, end)
        results = run_backtest(conn, cfg, start, end, price_source=args.price_source)
    except ValueError as error:
        logger.error("%s", error)
        return 1
    finally:
        conn.close()
    out = Path(args.out) if args.out else DEFAULT_OUT_ROOT / f"{datetime.now():%Y%m%d-%H%M%S}_{args.price_source}"
    path = write_report(results, out)
    cols = ["period", "strategy", "total_return", "ann_vol", "max_drawdown", "avg_hedge_ratio", "total_cost", "proxy_days"]
    with pd.option_context("display.width", 200, "display.max_columns", None):
        print(results["metrics"][cols].to_string(index=False))
    print(f"보고서: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
