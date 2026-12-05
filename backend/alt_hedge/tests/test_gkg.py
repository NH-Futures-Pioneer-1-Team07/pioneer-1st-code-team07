import csv
from datetime import datetime, timedelta, timezone

import pytest

from alt_hedge.collect import bigquery_gkg
from alt_hedge.collect.gdelt import backfill_gkg, collect_for_trade_date, compute_daily_gdelt_metrics, iso_utc
from alt_hedge.collect.gkg import CSV_FIELDS, import_hourly_csv
from alt_hedge.db import init_db


def test_gkg_import_preserves_cutoff_and_distinguishes_missing_from_zero(tmp_path):
    db = init_db(tmp_path / "test.db")
    path = tmp_path / "gkg.csv"
    friday_cutoff = datetime(2024, 2, 1, 22, tzinfo=timezone.utc)
    rows = [
        [iso_utc(friday_cutoff + timedelta(hours=i)), 0, 100, None, 0, 4, 5]
        for i in range(96)
    ]
    rows[0][1:5] = [4, 100, -6, 1]
    rows[1][1:5] = [2, 100, 3, 2]

    def write(rows_to_import):
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(CSV_FIELDS)
            writer.writerows(rows_to_import)

    try:
        write(rows)
        assert import_hourly_csv(db, path)["missing_hours"] == 0
        days = compute_daily_gdelt_metrics(db, "2024-02-05", "2024-02-06", source="gkg")
        assert list(days["status"]) == ["ok", "zero"]
        assert list(days["hours_present"]) == [72, 24]
        assert list(days["cnt"]) == [6, 0]
        assert list(days["nrm"]) == [7200, 2400]
        assert days.iloc[0]["tone"] == pytest.approx(0)
        assert db.execute("SELECT COUNT(*) FROM gdelt_chunks").fetchone()[0] == 0

        write([[rows[0][0], None, None, None, 0, 0, 0]])
        assert import_hourly_csv(db, path)["missing_hours"] == 1
        days = compute_daily_gdelt_metrics(db, "2024-02-05", "2024-02-06", source="gkg")
        assert list(days["status"]) == ["missing", "zero"]
        assert days.iloc[0]["hours_present"] == 71
        assert days.iloc[0]["h_gdelt"] == 0
    finally:
        db.close()


def _query_rows(start, end):
    return [dict(zip(CSV_FIELDS, (iso_utc(start + timedelta(hours=i)), 0, 100, None, 0, 4, 5)))
            for i in range((end - start) // timedelta(hours=1))]


def test_live_gkg_retries_partial_last_hour_without_writing_and_includes_weekend(monkeypatch):
    db = init_db(":memory:")
    friday = datetime(2024, 2, 1, 22, tzinfo=timezone.utc)
    monday = datetime(2024, 2, 4, 22, tzinfo=timezone.utc)
    now = monday
    calls = []

    def fetch(project, start, end, budget, timeout):
        assert (project, start, end, budget, timeout) == ("test-project", friday, monday, 1_073_741_824, 90)
        assert db.execute("SELECT COUNT(*) FROM gdelt_gkg_hourly").fetchone()[0] == 0
        calls.append(start)
        rows = _query_rows(start, end)
        if len(calls) == 1:
            rows[-1]["batches_present"] = 3
        return "test-job", rows

    def sleep(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)

    monkeypatch.delenv("GDELT_BIGQUERY_PROJECT", raising=False)
    monkeypatch.setattr(bigquery_gkg, "_now_utc", lambda: now)
    monkeypatch.setattr(bigquery_gkg, "_query_hourly", fetch)
    monkeypatch.setattr(bigquery_gkg.time, "sleep", sleep)
    cfg = {"gdelt_history_source": "gkg", "gdelt_bigquery_project": "test-project"}
    try:
        result = collect_for_trade_date(db, "2024-02-05", cfg)
        assert len(calls) == 2
        assert result["gkg"] == {"job_id": "test-job", "row_count": 72, "missing_hours": 0,
                                 "last_batches": 4, "received_at": "2024-02-04T22:15:00+00:00"}
        day = compute_daily_gdelt_metrics(db, "2024-02-05", "2024-02-05", source="gkg").iloc[0]
        assert day["status"] == "zero" and day["hours_present"] == 72
    finally:
        db.close()


def test_live_gkg_discards_query_finishing_at_deadline(monkeypatch):
    db = init_db(":memory:")
    end = datetime(2024, 2, 4, 22, tzinfo=timezone.utc)
    deadline = end + timedelta(hours=1)
    now = deadline - timedelta(seconds=5)

    def fetch(project, start, stop, budget, timeout):
        nonlocal now
        assert timeout == 5
        now = deadline
        return "late-job", _query_rows(start, stop)

    monkeypatch.setenv("GDELT_BIGQUERY_PROJECT", "test-project")
    monkeypatch.setattr(bigquery_gkg, "_now_utc", lambda: now)
    monkeypatch.setattr(bigquery_gkg, "_query_hourly", fetch)
    try:
        with pytest.raises(bigquery_gkg.GkgQueryError, match="late-job"):
            bigquery_gkg.collect_gkg_window(db, end - timedelta(days=1), end, {}, deadline=deadline)
        assert db.execute("SELECT COUNT(*) FROM gdelt_gkg_hourly").fetchone()[0] == 0
    finally:
        db.close()


def test_gkg_catchup_keeps_known_gap_and_skips_it_on_resume(monkeypatch):
    db = init_db(":memory:")
    calls = []

    def fetch(project, start, end, budget, timeout):
        calls.append((iso_utc(start), iso_utc(end)))
        rows = _query_rows(start, end)
        rows[-1].update(count=None, norm=None, batches_present=0, translated_count=0)
        return "historic-job", rows

    monkeypatch.setenv("GDELT_BIGQUERY_PROJECT", "test-project")
    monkeypatch.setattr(bigquery_gkg, "_query_hourly", fetch)
    try:
        first = backfill_gkg(db, "2024-02-05", "2024-02-06", {})
        second = backfill_gkg(db, "2024-02-05", "2024-02-06", {})
        assert calls == [("2024-02-01T22:00:00Z", "2024-02-05T22:00:00Z")]
        assert first["fetched_chunks"] == second["skipped_chunks"] == 1
        assert db.execute("SELECT COUNT(*) FROM gdelt_gkg_hourly WHERE norm IS NULL").fetchone()[0] == 1
    finally:
        db.close()


def test_bigquery_job_uses_typed_partition_parameters_and_byte_cap(monkeypatch):
    from google.cloud import bigquery
    from requests.exceptions import ConnectionError

    start = datetime(2026, 11, 22, 22, tzinfo=timezone.utc)
    end = datetime(2026, 11, 29, 22, tzinfo=timezone.utc)

    class FakeJob:
        job_id = "fake-job"

        def result(self, *, timeout, retry, job_retry):
            assert 0 < timeout <= 30 and retry is None and job_retry is None
            return _query_rows(start, end)

    class FakeClient:
        def __init__(self, *, project):
            assert project == "test-project"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def query(self, sql, *, job_config, timeout, retry, job_retry):
            assert "_PARTITIONTIME >= @partition_start" in sql and "_PARTITIONTIME < @partition_end" in sql
            assert "batch_ts >= start_utc AND batch_ts < end_utc" in sql
            assert job_config.maximum_bytes_billed == 1024 and int(job_config.job_timeout_ms) == 30_000
            assert job_config.use_query_cache is False
            assert timeout == 30 and retry is None and job_retry is None
            assert {param.name: param.value for param in job_config.query_parameters} == {
                "start_utc": start, "end_utc": end,
                "partition_start": start.replace(hour=0), "partition_end": datetime(2026, 12, 1, tzinfo=timezone.utc),
            }
            return FakeJob()

    monkeypatch.setattr(bigquery, "Client", FakeClient)
    job_id, rows = bigquery_gkg._query_hourly("test-project", start, end, 1024, 30)
    assert job_id == "fake-job" and len(rows) == 168

    cancelled = []

    def disconnected(self, **kwargs):
        raise ConnectionError("test transport disconnected")

    def cancel(self, *, retry, timeout):
        assert retry is None and timeout == 1
        cancelled.append(self.job_id)

    monkeypatch.setattr(FakeJob, "result", disconnected)
    monkeypatch.setattr(FakeJob, "cancel", cancel, raising=False)
    with pytest.raises(bigquery_gkg.GkgRetryableError, match="job_id=fake-job"):
        bigquery_gkg._query_hourly("test-project", start, end, 1024, 30)
    assert cancelled == ["fake-job"]
