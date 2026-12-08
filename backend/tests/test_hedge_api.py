"""`/api/hedge` 읽기 전용 대시보드 API를 임시 SQLite로 검증한다."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from alt_hedge.db import _LEGACY_SIGNAL_COLUMNS, has_current_signal_schema, init_db
from app.api import hedge
from app.config import Settings
from app.main import create_app
from tests.test_registry import make_folder

CFG = {
    "lm_version": "LM_2020",
    "shares_held": 1000,
    "contract_multiplier": 10,
    "rebalance_band": 0.10,
    "roll_days_before_expiry": 2,
    "cost_rate": 0.0005,
    "cb_cap": 0.02,
    "cb_half_life_days": 5,
    "gdelt_end_offset_hours": 1,
    "train_start": "2023-01-01",
    "train_end": "2023-03-06",
    "backtest_start": "2023-03-03",
    "backtest_end": "2023-03-07",
    "backtest_valid_start": "2023-03-07",
    "backtest_valid_end": "2023-12-31",
}


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "alt_hedge.db"


@pytest.fixture
def client(tmp_path, db_path):
    hedge._backtest_cache.clear()
    make_folder(tmp_path, "week02_sample")
    settings = Settings(trading_env="mock", strategies_dir=tmp_path, runs_dir=tmp_path / "runs", alt_hedge_scheduler=False)
    app = create_app(settings)
    app.state.alt_hedge_cfg = {**CFG, "db_path": str(db_path)}
    return TestClient(app)


def seed(db_path):
    conn = init_db(db_path)
    conn.executemany(
        "INSERT INTO market_daily VALUES (?, ?, ?)",
        [("2023-03-02", 99, 100), ("2023-03-03", 101, 102), ("2023-03-06", 103, 101), ("2023-03-07", 100, 104)],
    )
    conn.executemany(
        "INSERT INTO futures_daily (date, fut_code, expiry, open, close, volume) VALUES (?, ?, ?, ?, ?, 1)",
        [
            ("2023-03-03", "A11T3000", "2023-03-09", 101.5, 102.5),
            ("2023-03-06", "A11T3000", "2023-03-09", 103.5, 101.5),
            ("2023-03-07", "A11T4000", "2023-04-13", 100.5, 104.5),
        ],
    )
    conn.executemany(
        "INSERT INTO signals_daily (date, sigma_prev, sigma_target, h_base, p_T, p_V, h_news, h_cb, cb_doc_date, cb_age, "
        "h, N_target, flags) VALUES (?, 0.3, 0.2, ?, 0.5, 0.5, ?, 0, ?, ?, ?, ?, ?)",
        [
            ("2023-03-03", 0.5, 0.0, None, None, 0.5, 50, "gdelt_gkg"),
            ("2023-03-06", 0.3, 0.8, "2023-02-01", 20, 0.8, 80, "gdelt_gkg"),
            ("2023-03-07", None, 0.0, "2023-02-01", 21, None, None, "gdelt_gkg,spot_missing"),
        ],
    )
    # 2023-03-06 거래일 구간 [03-02 22:00Z, 03-05 22:00Z) 72시간을 모두 채운다.
    start = datetime(2023, 3, 2, 22, tzinfo=timezone.utc)
    conn.executemany(
        "INSERT INTO gdelt_gkg_hourly VALUES (?, 2, 100, -1.0, 2, 4, 0)",
        [((start + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),) for i in range(72)],
    )
    conn.execute(
        "INSERT INTO fomc_docs VALUES ('2023-02-01', '2023-02-01T19:00:00Z', 'https://example.com/a', 'h', 't', 400)"
    )
    conn.execute("INSERT INTO lm_versions (version) VALUES ('LM_2020')")
    conn.execute("INSERT INTO fomc_lm_scores VALUES ('2023-02-01', 'LM_2020', 10, 0.025, 0.03)")
    conn.executemany(
        "INSERT INTO job_runs VALUES (?, ?, 'ok', 's', 'f', NULL)",
        [("2023-03-06", "signals"), ("2023-03-06", "spot"), ("2023-03-06", "gdelt"), ("2023-03-07", "futures")],
    )
    conn.commit()
    conn.close()


def test_빈_DB에서도_개요가_응답한다(client):
    body = client.get("/api/hedge/overview").json()

    assert body["latest"] is None and body["previous"] is None and body["contract"] is None
    assert body["freshness"] == {"spot": None, "futures": None, "fomc": None, "gdelt": None, "signals": None}
    assert body["scheduler"]["enabled"] is False
    assert body["params"]["lm_version"] == "LM_2020"


def test_빈_DB의_백테스트는_400이다(client):
    response = client.get("/api/hedge/backtest")

    assert response.status_code == 400
    assert "신호" in response.json()["detail"]


def test_first_api_read_migrates_old_signal_columns(client, db_path):
    seed(db_path)
    conn = init_db(db_path)
    with conn:
        conn.execute(
            "UPDATE signals_daily SET N_target=30, N_base=30, N_intraday=20, h=0.5, h_add=h_news "
            "WHERE date='2023-03-06'"
        )
        for old, new in _LEGACY_SIGNAL_COLUMNS.items():
            conn.execute(f'ALTER TABLE signals_daily RENAME COLUMN "{new}" TO "{old}"')
    conn.close()

    response = client.get("/api/hedge/overview")
    assert response.status_code == 200
    previous = response.json()["previous"]
    assert previous["h_base"] == 0.30 and previous["h_news"] == 0.80
    assert previous["h_add"] == pytest.approx(0.20)
    assert previous["binding"] == "h_news"
    assert (previous["n_base"], previous["n_intraday"], previous["h"]) == (30, 20, .50)
    for endpoint in ("/signals", "/fomc", "/jobs", "/backtest"):
        assert client.get("/api/hedge" + endpoint).status_code == 200
    conn = init_db(db_path)
    assert has_current_signal_schema(conn)
    conn.close()


def test_신호에_현물_종가_결정_쪽_GDELT가_붙는다(client, db_path):
    seed(db_path)
    rows = client.get("/api/hedge/signals").json()["rows"]

    assert [r["date"] for r in rows] == ["2023-03-03", "2023-03-06", "2023-03-07"]
    first, second, third = rows
    assert first["spot_close"] == 102 and first["spot_close_prev"] == 100
    assert first["binding"] == "h_base"
    assert first["cb_doc_date"] is None and first["cb_age"] is None
    assert second["spot_close_prev"] == 102
    assert second["binding"] == "h_news"
    assert second["h_add"] is None
    assert second["flags"] == ["gdelt_gkg"]
    assert second["N_target"] == 80 and second["cb_age"] == 20
    assert second["n_base"] is None and second["n_intraday"] is None
    g = second["gdelt"]
    assert (g["cnt"], g["nrm"], g["tone"], g["hours_present"], g["status"]) == (144.0, 7200.0, -1.0, 72, "ok")
    assert isinstance(g["lvr"], float)
    assert first["gdelt"]["status"] == "missing" and first["gdelt"]["cnt"] is None
    assert third["h"] is None and third["binding"] is None and third["N_target"] is None
    assert third["flags"] == ["gdelt_gkg", "spot_missing"]

    ranged = client.get("/api/hedge/signals?start=2023-03-06&end=2023-03-06").json()["rows"]
    assert [r["date"] for r in ranged] == ["2023-03-06"]
    assert client.get("/api/hedge/signals?start=2023-3-6").status_code == 400


def test_개요는_마지막_두_행과_보유_월물을_준다(client, db_path):
    seed(db_path)
    body = client.get("/api/hedge/overview").json()

    assert body["latest"]["date"] == "2023-03-07"
    assert body["previous"]["date"] == "2023-03-06"
    assert body["contract"] == {"expiry": "2023-04-13", "label": "2023-04 월물"}
    assert body["freshness"] == {
        "spot": "2023-03-07",
        "futures": "2023-03-07",
        "fomc": "2023-02-01",
        "gdelt": "2023-03-05T21:00:00Z",
        "signals": "2023-03-07",
    }
    assert body["scheduler"]["next_label"] in ("장전 (prepare→morning)", "장후 (prepare)")


def test_FOMC_반영일과_최대_h_cb(client, db_path):
    seed(db_path)
    body = client.get("/api/hedge/fomc").json()

    assert body["version"] == "LM_2020" and body["cap"] == 0.02
    assert body["reference_only"] is True
    row = body["rows"][0]
    # 19:00Z = 02-02 04:00 KST → 그날 08:00 KST 신호부터 반영
    assert row["effective_date"] == "2023-02-02"
    assert row["word_count"] == 400 and row["lm_count"] == 10
    assert row["h_cb_peak"] == 1.0


def test_작업_기록은_거래일_내림차순_단계_순(client, db_path):
    seed(db_path)
    rows = client.get("/api/hedge/jobs?limit=3").json()["rows"]

    assert [(r["trade_date"], r["step"]) for r in rows] == [
        ("2023-03-07", "futures"),
        ("2023-03-06", "spot"),
        ("2023-03-06", "gdelt"),
    ]


def test_백테스트를_날짜별_전략_비교로_준다(client, db_path):
    seed(db_path)
    body = client.get("/api/hedge/backtest").json()

    assert [s["id"] for s in body["strategies"]] == ["strategy", "no_hedge", "h_base_only"]
    assert body["params"]["price_source"] == "futures"
    assert set(body["periods"]) == {"train", "validation", "full"}
    assert [d["date"] for d in body["daily"]] == ["2023-03-03", "2023-03-06", "2023-03-07"]
    d0 = body["daily"][0]
    assert set(d0["equity"]) == {"strategy", "no_hedge", "h_base_only"}
    assert d0["n"] == {"strategy": 50, "no_hedge": 0, "h_base_only": 50}
    assert set(d0["cost"]) == {"strategy", "h_base_only"}
    assert body["daily"][2]["roll"] is True
    assert {m["strategy"] for m in body["metrics"]} == {"strategy", "no_hedge", "h_base_only"}
    assert all(isinstance(s["period"], str) for s in body["signal_stats"])
    assert client.get("/api/hedge/backtest?price_source=spot").json()["params"]["price_source"] == "spot"
    assert client.get("/api/hedge/backtest?price_source=x").status_code == 422


def test_hedge_api_splits_base_and_intraday_contracts(client, db_path):
    seed(db_path)
    conn = init_db(db_path)
    with conn:
        conn.executemany(
            "UPDATE signals_daily SET N_target = ?, N_base = ?, N_intraday = ? WHERE date = ?",
            [(50, 50, 0, "2023-03-03"), (30, 30, 20, "2023-03-06"), (None, None, 0, "2023-03-07")],
        )
    conn.close()

    overview = client.get("/api/hedge/overview").json()
    assert overview["params"]["intraday_cap_ratio"] == 0.20
    assert overview["previous"]["n_base"] == overview["previous"]["N_target"] == 30
    assert overview["previous"]["n_intraday"] == 20
    assert overview["latest"]["n_base"] is None and overview["latest"]["n_intraday"] == 0

    report = client.get("/api/hedge/backtest").json()
    assert report["params"]["strategy_version"] == "current"
    assert report["strategies"][0] == {"id": "strategy", "label": "전략 h (기본 + 장중 추가)"}
    active, next_day = report["daily"][1:]
    assert active["n"]["strategy"] == active["n_base"]["strategy"] == active["n_base"]["h_base_only"] == 30
    assert active["n_intraday"]["strategy"] == 20
    assert next_day["n_base"]["strategy"] == 30 and next_day["n_intraday"]["strategy"] == 0
    full = next(row for row in report["metrics"] if (row["period"], row["strategy"]) == ("full", "strategy"))
    assert full["intraday_trade_days"] == full["intraday_real_trade_days"] == 1
    assert full["intraday_pnl"] == 400
    assert full["intraday_cost"] == pytest.approx(20.5)
