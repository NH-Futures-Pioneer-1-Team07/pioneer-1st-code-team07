import pytest


@pytest.fixture(autouse=True)
def no_bigquery_project(monkeypatch):
    """개발자 셸의 GDELT_BIGQUERY_PROJECT로 테스트가 실제 BigQuery를 부르지 않게 한다."""
    monkeypatch.delenv("GDELT_BIGQUERY_PROJECT", raising=False)
