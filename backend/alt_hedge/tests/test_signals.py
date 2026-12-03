"""확정 설계의 시차, 게이트, 문서 점수 및 헤지 결합을 검증한다."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from alt_hedge.signals import (
    combine_final_h,
    combine_h_alt,
    compute_h_cb,
    compute_h_gdelt,
    compute_h_mkt,
    rolling_pct_prior,
    score_lm_document,
)


def test_rolling_pct_prior_excludes_today_and_weights_ties() -> None:
    series = pd.Series([1.0, 2.0, 2.0, 3.0, 2.0], index=pd.bdate_range("2026-11-23", periods=5))
    actual = rolling_pct_prior(series, window=3)
    # 마지막 날은 직전 [2, 2, 3]만 사용하며 동점 둘의 가중치는 각각 0.5다.
    expected = pd.Series([math.nan, 1.0, 0.75, 1.0, 1 / 3], index=series.index)
    pd.testing.assert_series_equal(actual, expected)


def test_rolling_pct_prior_missing_days_do_not_extend_window() -> None:
    series = pd.Series([0.0, math.nan, math.nan, 1.0, 2.0])
    actual = rolling_pct_prior(series, window=2)
    assert actual.iloc[:4].isna().all()
    assert actual.iloc[4] == 1.0


def test_rolling_pct_prior_future_values_do_not_change_history() -> None:
    prefix = pd.Series([3.0, 1.0, 2.0, 2.0])
    extended = pd.concat([prefix, pd.Series([100.0, -100.0])], ignore_index=True)
    pd.testing.assert_series_equal(rolling_pct_prior(prefix, 3), rolling_pct_prior(extended, 3).iloc[:4])


@pytest.fixture
def market_close() -> pd.Series:
    dates = pd.to_datetime([
        "2022-12-29", "2022-12-30", "2023-01-02", "2023-12-29", "2024-01-02",
        "2024-12-31", "2025-01-02", "2025-01-03", "2025-01-06",
    ])
    returns = np.array([0.001, 0.01, -0.01, 0.02, -0.02, 0.4, -0.4, 0.001])
    return pd.Series(100.0 * np.exp(np.r_[0.0, returns.cumsum()]), index=dates)


def test_compute_h_mkt_sigma_prev_uses_previous_close(market_close) -> None:
    actual = compute_h_mkt(market_close)
    assert actual.index.equals(market_close.index)
    assert actual["sigma_prev"].iloc[:2].isna().all()
    assert actual["sigma_prev"].iloc[2] == pytest.approx(math.sqrt(252) * 0.001)
    assert actual["sigma_prev"].iloc[3] == pytest.approx(math.sqrt(252 * (0.94 * 0.001**2 + 0.06 * 0.01**2)))

    shocked = market_close.copy()
    shocked.loc["2025-01-02"] *= math.exp(2.0)
    shocked_result = compute_h_mkt(shocked)
    pd.testing.assert_frame_equal(actual.loc[:"2025-01-02"], shocked_result.loc[:"2025-01-02"])
    assert shocked_result.loc["2025-01-03", "sigma_prev"] > actual.loc["2025-01-03", "sigma_prev"]


def test_compute_h_mkt_target_is_fixed_to_2023_2024(market_close) -> None:
    expected_target = math.sqrt(252) * np.std([0.01, -0.01, 0.02, -0.02], ddof=1)
    actual = compute_h_mkt(market_close)
    assert actual["sigma_target"].to_numpy() == pytest.approx(np.full(len(market_close), expected_target))

    outside_train_changed = market_close.copy()
    outside_train_changed.iloc[0] *= 2.0
    outside_train_changed.loc["2025-01-02":] *= 3.0
    pd.testing.assert_series_equal(actual["sigma_target"], compute_h_mkt(outside_train_changed)["sigma_target"])


def test_compute_h_mkt_clips_target_ratio(market_close) -> None:
    actual = compute_h_mkt(market_close)
    for row in actual.dropna().itertuples():
        expected = min(max(1.0 - row.sigma_target / row.sigma_prev, 0.0), 1.0)
        assert row.h_mkt == pytest.approx(expected)
    assert actual.loc["2023-01-02", "h_mkt"] == 0.0
    assert 0.0 < actual.loc["2025-01-03", "h_mkt"] < 1.0
    assert actual["h_mkt"].dropna().between(0.0, 1.0).all()


@pytest.mark.parametrize("current_tone,expected_p_t", [(10.0, 0.0), (-15.5, 0.75)])
def test_compute_h_gdelt_blocks_positive_news_volume_surge(current_tone, expected_p_t) -> None:
    df = pd.DataFrame({"tone": [-float(i) for i in range(1, 21)] + [current_tone], "lvr": list(range(20)) + [100.0]})
    actual = compute_h_gdelt(df)
    assert actual.iloc[-1]["p_T"] == expected_p_t
    assert actual.iloc[-1]["p_V"] == 1.0
    assert actual.iloc[-1]["h_gdelt"] == 0.0


def test_compute_h_gdelt_initial_bad_news_hedges_36_percent() -> None:
    # 악재 순위 19/20, 거래량 순위 9/20. 당일은 순위 모집단에서 제외한다.
    df = pd.DataFrame({"tone": [-float(i) for i in range(1, 21)] + [-19.5], "lvr": list(range(20)) + [8.5]})
    original = df.copy(deep=True)
    actual = compute_h_gdelt(df)
    assert actual.iloc[-1]["p_T"] == pytest.approx(0.95)
    assert actual.iloc[-1]["p_V"] == pytest.approx(0.45)
    assert actual.iloc[-1]["h_gdelt"] == pytest.approx(0.36)
    pd.testing.assert_frame_equal(df, original)


def test_compute_h_gdelt_missing_tone_is_neutral() -> None:
    df = pd.DataFrame({"tone": [-1.0, -2.0, math.nan], "lvr": [1.0, 2.0, 3.0]})
    actual = compute_h_gdelt(df)
    assert actual.loc[2, "p_T"] == 0.5
    assert actual.loc[2, "p_V"] == 1.0
    assert actual.loc[2, "h_gdelt"] == 0.0
    assert actual.loc[0, ["p_T", "p_V", "h_gdelt"]].isna().all()


def test_score_lm_document_deduplicates_vocab_and_counts_occurrences() -> None:
    negative = {"risk", "RISK"}
    uncertainty = {"Risk", "uncertain", "UNCERTAIN"}
    text = "RISK risk, Uncertain uncertain! growth riskiness."
    # 범주/대소문자 중복을 제거한 두 사전 단어가 본문 6단어 중 총 4회 나온다.
    assert score_lm_document(text, negative | uncertainty) == pytest.approx(4 / 6)
    assert score_lm_document("risk risk RISK growth", negative | uncertainty) == 0.75


@pytest.mark.parametrize("text", ["", "123 !? 한글"])
def test_score_lm_document_without_english_words(text) -> None:
    assert score_lm_document(text, {"risk"}) == 0.0


@pytest.mark.parametrize("delta,expected", [(-0.01, 0.0), (0.0, 0.0), (0.005, 0.25), (0.01, 0.5), (0.02, 1.0), (0.04, 1.0)])
def test_compute_h_cb_linear_cap(delta, expected) -> None:
    assert compute_h_cb(delta, age_days=0, cap=0.02) == pytest.approx(expected)


@pytest.mark.parametrize("age,expected", [(0, 1.0), (5, 0.5), (10, 0.25), (-1, 0.0)])
def test_compute_h_cb_five_trading_day_half_life(age, expected) -> None:
    assert compute_h_cb(0.02, age_days=age) == pytest.approx(expected)
    assert compute_h_cb(0.01, age_days=age) == pytest.approx(expected * 0.5)


@pytest.mark.parametrize("h_gdelt,h_cb,expected", [(0.36, 0.0, 0.36), (0.0, 0.5, 0.5), (0.0, 0.0, 0.0)])
def test_combine_h_alt_does_not_dilute_single_alert(h_gdelt, h_cb, expected) -> None:
    assert combine_h_alt(h_gdelt, h_cb) == pytest.approx(expected)


def test_combine_h_alt_adds_hedge_on_remaining_exposure() -> None:
    actual = combine_h_alt(0.36, 0.5)
    assert actual == pytest.approx(0.68)
    assert 1.0 - actual == pytest.approx((1.0 - 0.36) * (1.0 - 0.5))
    assert actual > max(0.36, 0.5)
    assert combine_h_alt(0.5, 0.36) == pytest.approx(actual)
    assert combine_h_alt(1.0, 0.5) == combine_h_alt(0.36, 1.0) == 1.0


@pytest.mark.parametrize("h_mkt,h_alt,expected", [(0.7, 0.36, 0.7), (0.2, 0.68, 0.68), (0.5, 0.5, 0.5), (0.0, 0.0, 0.0)])
def test_combine_final_h_uses_max(h_mkt, h_alt, expected) -> None:
    assert combine_final_h(h_mkt, h_alt) == expected
