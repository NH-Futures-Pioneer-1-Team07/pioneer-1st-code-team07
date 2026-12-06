import pytest

from app.data import vix


@pytest.fixture(autouse=True)
def no_alt_hedge_scheduler(monkeypatch):
    """테스트 서버가 alt_hedge 일별 작업(외부 수집)을 실행하지 않게 한다."""
    monkeypatch.setenv("ALT_HEDGE_SCHEDULER", "false")


@pytest.fixture(autouse=True)
def no_fred(monkeypatch, tmp_path):
    """테스트가 FRED를 부르거나 개발자의 VIX 캐시를 읽고 쓰지 않게 한다. 받기는 실패로 처리한다."""

    def blocked(client=None):
        raise vix.VixError("테스트에서는 FRED를 부르지 않습니다")

    real = vix.download
    monkeypatch.setattr(vix, "download", blocked)
    monkeypatch.setattr(vix, "CACHE_FILE", tmp_path / "vix_cache.csv")
    return real
