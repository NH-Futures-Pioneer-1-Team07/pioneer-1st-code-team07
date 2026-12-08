"""일별 신호 파이프라인의 시차·결측·FOMC 반영·밴드·재실행을 검증한다."""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from alt_hedge import pipeline
from alt_hedge.collect import gdelt as gdelt_mod
from alt_hedge.collect.gdelt import get_krx_sessions
from alt_hedge.db import _LEGACY_SIGNAL_COLUMNS, has_current_signal_schema, init_db
from alt_hedge.signals import compute_h_cb

KST = ZoneInfo("Asia/Seoul")

CFG = {
    "spot_start": "2023-01-01",
    "train_start": "2023-01-01",
    "train_end": "2023-12-31",
    "ewma_lambda": 0.94,
    "gdelt_end_offset_hours": 1,
    "pct_window": 252,
    "gdelt_tone_threshold": 0.75,
    "lm_version": "test",
    "cb_cap": 0.02,
    "cb_half_life_days": 5,
    "shares_held": 1000,
    "contract_multiplier": 10,
    "rebalance_band": 0.10,
}


class FakeGdelt:
    """`compute_daily_gdelt_metrics` 대체: 날짜별 h_news·status를 지정한다."""

    def __init__(self) -> None:
        self.h: dict[str, float] = {}
        self.status: dict[str, str] = {}
        self.with_status = True

    def __call__(self, conn, start, end, **kwargs) -> pd.DataFrame:
        recs = []
        for s in get_krx_sessions(start, end):
            k = s.isoformat()
            st = self.status.get(k, "ok")
            rec = {
                "date": k,
                "p_T": 0.5,
                "p_V": 0.5,
                "h_news": 0.0 if st == "missing" else self.h.get(k, 0.0),
            }
            if self.with_status:
                rec["status"] = st
            recs.append(rec)
        return pd.DataFrame(recs)


@pytest.fixture
def fake_gdelt(monkeypatch: pytest.MonkeyPatch) -> FakeGdelt:
    fake = FakeGdelt()
    monkeypatch.setattr(gdelt_mod, "compute_daily_gdelt_metrics", fake)
    return fake


@pytest.fixture
def conn(tmp_path):
    c = init_db(tmp_path / "t.db")
    # 2023년은 큰 변동(학습 목표), 2024년은 작은 변동 → 2024년 2~3월 h_base = 0
    sessions = get_krx_sessions("2023-01-01", "2024-03-29")
    rng = np.random.default_rng(7)
    price = 60000.0
    rows = []
    for s in sessions:
        vol = 0.03 if s.year == 2023 else 0.001
        price *= math.exp(rng.normal(0, vol))
        rows.append((s.isoformat(), price, price))
    c.executemany("INSERT INTO market_daily (date, spot_open, spot_close) VALUES (?, ?, ?)", rows)
    c.execute("INSERT INTO lm_versions (version) VALUES ('test')")
    # 지표 계산은 FakeGdelt가 대신하고, 이 행은 GKG 적재 여부 확인만 통과시킨다.
    c.execute(
        "INSERT INTO gdelt_gkg_hourly (ts_utc, count, norm, tone, tone_count, batches_present, translated_count) "
        "VALUES ('2022-12-01T00:00:00Z', 0, 100, NULL, 0, 4, 0)"
    )
    c.commit()
    yield c
    c.close()


def _add_fomc(c, doc_date: str, release_kst: datetime, delta_lm: float | None) -> None:
    rel = release_kst.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    c.execute("INSERT INTO fomc_docs (doc_date, release_utc) VALUES (?, ?)", (doc_date, rel))
    c.execute(
        "INSERT INTO fomc_lm_scores (doc_date, version, delta_lm) VALUES (?, 'test', ?)",
        (doc_date, delta_lm),
    )
    c.commit()


def _row(df: pd.DataFrame, d: str) -> dict:
    return df.set_index("date").loc[d].to_dict()


def _flags(df: pd.DataFrame, d: str) -> list[str]:
    return [f for f in (_row(df, d)["flags"] or "").split(",") if f]


def test_reference_lm_version_is_optional(conn, fake_gdelt) -> None:
    fake_gdelt.h = {"2024-02-01": 0.60}
    row = _row(pipeline.compute_signals(conn, "2024-02-01", "2024-02-01", {**CFG, "lm_version": None}), "2024-02-01")
    assert row["h_cb"] == 0
    assert row["h_news"] == 0.60
    assert row["h_add"] == row["h"] == pytest.approx(0.20)
    assert row["N_base"] == 0 and row["N_intraday"] == 20


def test_h_base_no_lookahead_and_live_without_today_row(conn, fake_gdelt) -> None:
    fake_gdelt.h = {"2024-01-10": 0.0}
    cfg = {**CFG, "train_end": "2023-06-30"}  # h_base > 0 구간을 만들기 위해 2023 하반기는 학습 제외
    t = "2023-09-12"
    base = pipeline.compute_signals(conn, t, t, cfg)
    r0 = _row(base, t)
    assert not math.isnan(r0["h_base"])

    # T 종가를 바꿔도 T 신호는 그대로다.
    conn.execute("UPDATE market_daily SET spot_close = spot_close * 2 WHERE date = ?", (t,))
    changed = _row(pipeline.compute_signals(conn, t, t, cfg), t)
    assert changed["h_base"] == pytest.approx(r0["h_base"])
    assert changed["sigma_prev"] == pytest.approx(r0["sigma_prev"])

    # 라이브: T 이후 행이 없어도 같은 값.
    conn.execute("DELETE FROM market_daily WHERE date >= ?", (t,))
    live = _row(pipeline.compute_signals(conn, t, t, cfg), t)
    assert live["h_base"] == pytest.approx(r0["h_base"])
    assert live["h"] == pytest.approx(r0["h"])
    assert "spot_missing" not in (live["flags"] or "")


def test_spot_missing_skips_signal(conn, fake_gdelt) -> None:
    conn.execute("DELETE FROM market_daily WHERE date = '2024-02-05'")
    df = pipeline.compute_signals(conn, "2024-02-05", "2024-02-07", CFG)
    # 2/5 자체 종가 결측은 2/5 신호에 영향 없음, 2/6은 직전 종가(2/5) 결측
    assert "spot_missing" not in _flags(df, "2024-02-05")
    r = _row(df, "2024-02-06")
    assert "spot_missing" in _flags(df, "2024-02-06")
    assert r["h"] is None or math.isnan(r["h"])
    assert pd.isna(r["N_target"])
    assert pd.isna(r["N_base"]) and r["N_intraday"] == 0
    assert r["h_add"] == 0.0
    assert "spot_missing" not in _flags(df, "2024-02-07")
    assert not pd.isna(_row(df, "2024-02-07")["N_target"])


def test_fomc_release_timing_age_and_holiday(conn, fake_gdelt) -> None:
    # 04:00 KST 발표 → 같은 날 age 0
    _add_fomc(conn, "2024-01-31", datetime(2024, 2, 1, 4, 0, tzinfo=KST), 0.01)
    df = pipeline.compute_signals(conn, "2024-01-31", "2024-02-13", CFG)
    assert pd.isna(_row(df, "2024-01-31")["cb_doc_date"])
    assert _row(df, "2024-01-31")["h_cb"] == 0.0
    expected_ages = {
        "2024-02-01": 0, "2024-02-02": 1, "2024-02-05": 2, "2024-02-06": 3,
        "2024-02-07": 4, "2024-02-08": 5, "2024-02-13": 6,  # 2/9~2/12 설 연휴
    }
    for d, age in expected_ages.items():
        r = _row(df, d)
        assert r["cb_doc_date"] == "2024-01-31"
        assert r["cb_age"] == age
        assert r["h_cb"] == pytest.approx(compute_h_cb(0.01, age, cap=0.02, half_life_days=5))
    assert _row(df, "2024-02-08")["h_cb"] == pytest.approx(0.25)  # 0.5 × 반감 1회
    # FOMC 참고 점수만 높아도 헤지하지 않는다.
    row = _row(df, "2024-02-01")
    assert row["h_add"] == row["h"] == 0
    assert row["N_base"] == row["N_target"] == row["N_intraday"] == 0


def test_fomc_release_after_0800_reflected_next_session(conn, fake_gdelt) -> None:
    _add_fomc(conn, "2024-02-01", datetime(2024, 2, 1, 9, 0, tzinfo=KST), 0.02)
    df = pipeline.compute_signals(conn, "2024-02-01", "2024-02-05", CFG)
    assert pd.isna(_row(df, "2024-02-01")["cb_doc_date"])
    assert _row(df, "2024-02-02")["cb_age"] == 0
    assert _row(df, "2024-02-02")["h_cb"] == pytest.approx(1.0)


def test_fomc_exactly_0800_and_weekend_holiday_release(conn, fake_gdelt) -> None:
    _add_fomc(conn, "2024-01-25", datetime(2024, 1, 25, 8, 0, tzinfo=KST), 0.0)
    # 설 연휴 첫날 새벽 발표 → 연휴 뒤 첫 거래일 반영, 이전 성명서 대체
    _add_fomc(conn, "2024-02-08", datetime(2024, 2, 9, 3, 0, tzinfo=KST), None)
    df = pipeline.compute_signals(conn, "2024-01-25", "2024-02-14", CFG)
    assert _row(df, "2024-01-25")["cb_age"] == 0
    assert _row(df, "2024-02-08")["cb_doc_date"] == "2024-01-25"
    r = _row(df, "2024-02-13")
    assert r["cb_doc_date"] == "2024-02-08"
    assert r["cb_age"] == 0
    assert r["h_cb"] == 0.0  # delta_lm NULL → 0
    assert _row(df, "2024-02-14")["cb_age"] == 1
    # 주말·휴장일은 행이 없다
    assert "2024-02-10" not in set(df["date"])
    assert "2024-02-12" not in set(df["date"])


def test_gdelt_status_flags(conn, fake_gdelt) -> None:
    fake_gdelt.h = {"2024-02-05": 0.9, "2024-02-06": 0.4}
    fake_gdelt.status = {"2024-02-05": "missing", "2024-02-06": "zero"}
    df = pipeline.compute_signals(conn, "2024-02-05", "2024-02-07", CFG)
    assert "gdelt_missing" in _flags(df, "2024-02-05")
    assert _row(df, "2024-02-05")["h_news"] == 0.0
    assert "gdelt_zero" in _flags(df, "2024-02-06")
    assert _row(df, "2024-02-06")["h_news"] == pytest.approx(0.4)
    assert _flags(df, "2024-02-07") == ["gdelt_gkg", "band_hold"]


def test_gdelt_without_status_column_is_ok(conn, fake_gdelt) -> None:
    fake_gdelt.with_status = False
    fake_gdelt.h = {"2024-02-05": 0.3}
    df = pipeline.compute_signals(conn, "2024-02-05", "2024-02-05", CFG)
    assert _flags(df, "2024-02-05") == ["gdelt_gkg"]
    assert _row(df, "2024-02-05")["h"] == pytest.approx(0.2)


def test_band_hold_and_live_state_from_db(conn, fake_gdelt, monkeypatch) -> None:
    sessions = [d.isoformat() for d in get_krx_sessions("2024-01-31", "2024-02-08")]
    market = pd.DataFrame(
        {"sigma_prev": 0.3, "sigma_target": 0.2, "h_base": [0.30, 0.35, 0.39, 0.41, 0.33, 0.30]},
        index=sessions[:-1],
    )
    monkeypatch.setattr(pipeline, "_sigma_after_close", lambda closes, cfg: market)
    fake_gdelt.h = dict(zip(sessions[1:], [0.50, 0.35, 0.40, 0.90, 0.33, 0.31]))
    df = pipeline.compute_signals(conn, "2024-02-01", "2024-02-08", CFG)
    assert list(df["N_base"]) == list(df["N_target"]) == [30, 30, 30, 41, 41, 30]
    assert list(df["N_intraday"]) == [20, 0, 1, 20, 0, 1]
    assert df["h_add"].tolist() == pytest.approx([.20, 0, .01, .20, 0, .01])
    assert df["h"].tolist() == pytest.approx([.50, .30, .31, .61, .41, .31])
    assert ["band_hold" in _flags(df, d) for d in df["date"]] == [False, True, True, False, True, False]

    # 라이브: 2/7까지 저장 후 2/8 단일 실행은 DB의 마지막 적용 상태(2/6, h=0.41)를 쓴다.
    pipeline.run(conn, "2024-02-01", "2024-02-07", CFG)
    live = pipeline.run(conn, "2024-02-08", "2024-02-08", CFG)
    assert live["N_target"].iloc[0] == 30
    stored = pipeline.load_signals(conn, "2024-02-01", "2024-02-08")
    assert list(stored["N_base"]) == list(df["N_base"])
    assert list(stored["N_intraday"]) == list(df["N_intraday"])


def test_intraday_cap_respects_held_base_and_fractional_full_contracts(conn, fake_gdelt, monkeypatch) -> None:
    market = pd.DataFrame(
        {"sigma_prev": 0.3, "sigma_target": 0.2, "h_base": [0.97, 0.89, 0.85, 1.0]},
        index=["2024-01-31", "2024-02-01", "2024-02-02", "2024-02-05"],
    )
    monkeypatch.setattr(pipeline, "_sigma_after_close", lambda closes, cfg: market)
    fake_gdelt.h = {"2024-02-02": 1.0, "2024-02-05": 1.0}
    df = pipeline.run(conn, "2024-02-01", "2024-02-06", {**CFG, "shares_held": 1009})
    assert list(df["N_base"]) == [98, 98, 86, 100]
    assert list(df["N_intraday"]) == [0, 2, 14, 0]
    assert df["h_add"].tolist() == pytest.approx(np.array([0, 2, 14, 0]) * 10 / 1009)


def test_market_warmup_disables_intraday(conn, fake_gdelt) -> None:
    fake_gdelt.h = {"2024-02-01": 1.0}
    row = _row(pipeline.compute_signals(conn, "2024-02-01", "2024-02-01", {**CFG, "train_start": "2026-01-01"}), "2024-02-01")
    assert "mkt_warmup" in row["flags"]
    assert row["N_base"] == row["N_intraday"] == 0


def test_init_db_migrates_legacy_signals_without_relabeling(tmp_path) -> None:
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as legacy:
        legacy.execute("CREATE TABLE signals_daily (date TEXT PRIMARY KEY, N_target INTEGER)")
        legacy.execute("INSERT INTO signals_daily VALUES ('2024-02-01', 70)")
    legacy.close()
    for _ in range(2):
        with init_db(path) as migrated:
            row = migrated.execute("SELECT N_target, N_base, N_intraday FROM signals_daily").fetchone()
            assert tuple(row) == (70, None, None)
        migrated.close()


@pytest.mark.parametrize("has_split_positions", [True, False])
def test_migrate_signal_names_preserves_positions_and_rebuilds_add_ratio(tmp_path, has_split_positions):
    path = tmp_path / "old_signals.db"
    original = init_db(path)
    with original:
        original.executemany(
            "INSERT INTO signals_daily (date, h_base, h_news, h_add, h, N_target, N_base, N_intraday, flags) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("2024-02-01", .48, .92, .92, .625, 4, 4, 1, "band_hold"),
                ("2024-02-02", None, .70, .70, None, None, None, 0, "spot_missing"),
                ("2024-02-05", .30, .55, .80, .80, 8, None, None, ""),
            ],
        )
        for old, new in _LEGACY_SIGNAL_COLUMNS.items():
            original.execute(f'ALTER TABLE signals_daily RENAME COLUMN "{new}" TO "{old}"')
        if not has_split_positions:
            original.execute("ALTER TABLE signals_daily DROP COLUMN N_base")
            original.execute("ALTER TABLE signals_daily DROP COLUMN N_intraday")
    original.close()

    expected = [
        (.48, .92, .125 if has_split_positions else None, .625, 4, 4 if has_split_positions else None,
         1 if has_split_positions else None, "band_hold"),
        (None, .70, 0.0 if has_split_positions else None, None, None, None, 0 if has_split_positions else None,
         "spot_missing"),
        (.30, .55, None, .80, 8, None, None, ""),
    ]
    for _ in range(2):
        migrated = init_db(path)
        assert has_current_signal_schema(migrated)
        rows = migrated.execute(
            "SELECT h_base, h_news, h_add, h, N_target, N_base, N_intraday, flags FROM signals_daily ORDER BY date"
        )
        assert [tuple(row) for row in rows] == expected
        migrated.close()


def test_idempotent_rerun(conn, fake_gdelt) -> None:
    fake_gdelt.h = {"2024-02-02": 0.5}
    first = pipeline.run(conn, "2024-02-01", "2024-02-08", CFG)
    a = pipeline.load_signals(conn, "2024-01-01", "2024-12-31")
    second = pipeline.run(conn, "2024-02-01", "2024-02-08", CFG)
    b = pipeline.load_signals(conn, "2024-01-01", "2024-12-31")
    assert len(a) == len(b) == 6
    pd.testing.assert_frame_equal(a, b)
    pd.testing.assert_frame_equal(first, second)
    assert conn.execute("SELECT COUNT(*) FROM signals_daily").fetchone()[0] == 6


def test_non_session_range_returns_empty(conn, fake_gdelt) -> None:
    df = pipeline.compute_signals(conn, "2024-02-10", "2024-02-12", CFG)
    assert df.empty
    assert pipeline.store_signals(conn, df) == 0
