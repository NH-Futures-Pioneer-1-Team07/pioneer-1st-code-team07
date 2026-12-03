"""확정 설계의 시장·GDELT·FOMC 헤지 신호 계산."""

from __future__ import annotations

import math
import re

import numpy as np
import pandas as pd


def rolling_pct_prior(series: pd.Series, window: int = 252) -> pd.Series:
    """당일을 제외한 직전 window개 거래일의 유효 관측으로 중간순위 백분위를 구한다.

    과거 구간에 결측이 있어도 더 오래된 거래일로 대체하지 않는다.
    당일 값이 결측이거나 과거 유효 관측이 없으면 NaN을 반환한다.
    """
    if window <= 0:
        raise ValueError("window must be positive")
    values = series.to_numpy(dtype=float, na_value=math.nan)
    out = np.full(len(values), math.nan)
    for i, current in enumerate(values):
        if math.isnan(current):
            continue
        prior = values[max(0, i - window) : i]
        prior = prior[~np.isnan(prior)]
        if prior.size:
            out[i] = ((prior < current).sum() + 0.5 * (prior == current).sum()) / prior.size
    return pd.Series(out, index=series.index, dtype=float)


def compute_h_mkt(
    close_series: pd.Series,
    train_start: str = "2023-01-01",
    train_end: str = "2024-12-31",
    ewma_lambda: float = 0.94,
) -> pd.DataFrame:
    """날짜순 종가에서 전일 EWMA 변동성과 학습기간 고정 목표로 시장 헤지를 계산한다.

    반환 열은 sigma_prev, sigma_target, h_mkt이다. 목표는 학습기간에 속하는
    로그수익률의 표본 표준편차(ddof=1)를 연율화한다. 입력 인덱스는 보존한다.
    """
    if not 0 <= ewma_lambda < 1:
        raise ValueError("ewma_lambda must be in [0, 1)")
    dates = pd.DatetimeIndex(pd.to_datetime(close_series.index))
    if not dates.is_monotonic_increasing or not dates.is_unique:
        raise ValueError("close_series must have unique dates in increasing order")
    close = close_series.astype(float)
    returns = np.log(close / close.shift(1))
    variance = returns.pow(2).ewm(alpha=1 - ewma_lambda, adjust=False).mean()
    sigma_prev = np.sqrt(252 * variance.shift(1))
    train_mask = (dates >= pd.Timestamp(train_start)) & (dates <= pd.Timestamp(train_end))
    sigma_target = math.sqrt(252) * returns.loc[train_mask].std(ddof=1)
    h_mkt = (1 - sigma_target / sigma_prev).clip(0, 1)
    return pd.DataFrame(
        {"sigma_prev": sigma_prev, "sigma_target": sigma_target, "h_mkt": h_mkt},
        index=close_series.index,
    )


def compute_h_gdelt(
    df: pd.DataFrame,
    window: int = 252,
    tone_threshold: float = 0.75,
) -> pd.DataFrame:
    """원본 일 지표에 과거 기준 p_T, p_V와 악재 게이트 h_gdelt를 추가한다."""
    if not 0 <= tone_threshold < 1:
        raise ValueError("tone_threshold must be in [0, 1)")
    result = df.copy()
    tone = result["tone"].astype(float)
    result["p_T"] = rolling_pct_prior(-tone, window).where(tone.notna(), 0.5)
    result["p_V"] = rolling_pct_prior(result["lvr"].astype(float), window)
    result["h_gdelt"] = (
        (result["p_T"] - tone_threshold).clip(lower=0) / (1 - tone_threshold)
    ) * result["p_V"]
    return result


def score_lm_document(text: str, lm_vocab: set[str]) -> float:
    """영문 단어 중 Negative∪Uncertainty 사전 단어의 총 출현 비율을 반환한다.

    범주·대소문자 중복은 제거하되 본문 내 반복 출현은 각각 집계한다.
    빈 문서 또는 영문 단어가 없는 문서는 0.0이다.
    """
    vocab = {word.lower() for word in lm_vocab}
    tokens = re.findall(r"[a-zA-Z]+", text.lower())
    if not tokens:
        return 0.0
    return sum(token in vocab for token in tokens) / len(tokens)


def compute_h_cb(
    delta_lm: float,
    age_days: float,
    cap: float = 0.02,
    half_life_days: float = 5.0,
) -> float:
    """LM 비율 증가분을 cap으로 제한하고 반영 후 거래일 수로 반감시킨다."""
    if cap <= 0 or half_life_days <= 0:
        raise ValueError("cap and half_life_days must be positive")
    if age_days < 0:
        return 0.0
    return min(max(0.0, delta_lm) / cap, 1.0) * (0.5 ** (age_days / half_life_days))


def combine_h_alt(h_gdelt: float, h_cb: float) -> float:
    """Noisy-OR로 잔여 노출에 중앙은행 헤지를 추가한다."""
    return h_gdelt + (1 - h_gdelt) * h_cb


def combine_final_h(h_mkt: float, h_alt: float) -> float:
    """시장 기본 방어선과 대체지표 중 큰 헤지비율을 사용한다."""
    return max(h_mkt, h_alt)
