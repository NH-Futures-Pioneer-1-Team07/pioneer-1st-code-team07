"""NH선물 API 최소 조회 클라이언트 (시세 조회 전용, 주문 기능 없음).

- `TRADING_ENV`(mock|real), `NH_APP_KEY`, `NH_APP_SECRET`을 환경변수 또는 `backend/.env`에서 읽는다.
- 접근토큰은 메모리에만 두고 로그·예외 메시지에 남기지 않는다.
- 시세 LIMIT(초당 10건)을 지키도록 요청 간격을 벌린다.
- 성공 여부는 HTTP 상태와 본문의 `errorCode`·`msg_cd`까지 보고 판단한다.
- 호출 속도 제한(`EGW036`)과 토큰 거부(401·재발급 코드)만 다시 보낸다.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

BASE_URLS = {"mock": "https://apidemo.futures.co.kr", "real": "https://api.futures.co.kr"}
TOKEN_PATH = "/auth-service/v1/token"
DAILY_PATH = "/trade/v1/domestic/chart-daily"
PRICE_PATH = "/trade/v1/domestic/price"
QUOTE_PER_SECOND = 10
TIMEOUT = httpx.Timeout(15.0)
KST = timezone(timedelta(hours=9))
REFRESH_MARGIN = timedelta(minutes=5)
REISSUE_CODES = {"EG041", "EG042", "EG043", "EG044", "EG045", "EG047", "EG049", "EGW052"}
RATE_LIMITED = "EGW036"
ISSUE_IN_PROGRESS = "EAU046"
RETRIES = 3
BACKOFF_SEC = 1.0
DEFAULT_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


class NHError(RuntimeError):
    """NH API 호출 오류. 메시지에는 경로·코드만 담는다."""

    def __init__(self, message: str, code: str = "", status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class NHSettings:
    env: str
    app_key: str | None
    app_secret: str | None

    def __repr__(self) -> str:  # 비밀정보 노출 방지
        return f"NHSettings(env={self.env!r})"

    @property
    def base_url(self) -> str:
        return BASE_URLS[self.env]


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_settings(env_file: str | Path | None = None) -> NHSettings:
    """환경변수를 먼저 보고, 없으면 `backend/.env`에서 읽는다."""
    file_values = _read_env_file(Path(env_file) if env_file else DEFAULT_ENV_FILE)

    def get(name: str) -> str | None:
        return os.environ.get(name) or file_values.get(name) or None

    env = (get("TRADING_ENV") or "mock").lower()
    if env not in BASE_URLS:
        raise NHError(f"TRADING_ENV는 mock 또는 real이어야 합니다 (현재: {env})")
    return NHSettings(env=env, app_key=get("NH_APP_KEY"), app_secret=get("NH_APP_SECRET"))


def _error_code(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    return str(body.get("errorCode") or body.get("msg_cd") or "").strip()


def _error_message(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    for name in ("errorMessage", "errorMsg", "msg_cntn", "message", "msg"):
        text = str(body.get(name) or "").strip()
        if text:
            return text
    return ""


class NHClient:
    """NH선물 조회 API 클라이언트."""

    def __init__(
        self,
        settings: NHSettings | None = None,
        *,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        per_second: int = QUOTE_PER_SECOND,
    ):
        self.settings = settings or load_settings()
        self.base_url = self.settings.base_url
        self._http = http_client or httpx.Client(timeout=TIMEOUT)
        self._sleep = sleep
        self._monotonic = monotonic
        self._interval = 1.0 / per_second
        self._next_allowed = 0.0
        self._token: str | None = None
        self._token_type = "Bearer"
        self._token_expires: datetime | None = None

    # ---- 호출 간격 ----
    def _wait(self) -> None:
        now = self._monotonic()
        delay = max(0.0, self._next_allowed - now)
        self._next_allowed = max(self._next_allowed, now) + self._interval
        if delay > 0:
            self._sleep(delay)

    # ---- 토큰 ----
    def _authorization(self) -> str:
        now = datetime.now(KST)
        if self._token is None or (self._token_expires and now + REFRESH_MARGIN >= self._token_expires):
            self._issue_token()
        return f"{self._token_type} {self._token}"

    def _issue_token(self) -> None:
        if not self.settings.app_key or not self.settings.app_secret:
            raise NHError("NH_APP_KEY, NH_APP_SECRET 환경변수를 설정하세요")
        form = {
            "grant_type": "client_credentials",
            "appkey": self.settings.app_key,
            "appsecret": self.settings.app_secret,
        }
        for attempt in range(RETRIES + 1):
            try:
                response = self._http.post(f"{self.base_url}{TOKEN_PATH}", data=form)
            except httpx.HTTPError as error:
                raise NHError(f"접근토큰 발급 요청 실패: {type(error).__name__}") from None
            try:
                body = response.json()
            except ValueError:
                body = None
            if _error_code(body) == ISSUE_IN_PROGRESS and attempt < RETRIES:
                self._sleep(BACKOFF_SEC * (attempt + 1))
                continue
            break
        if response.status_code >= 400 or not isinstance(body, dict) or not body.get("access_token"):
            raise NHError(
                f"접근토큰 발급 거부 (HTTP {response.status_code}, code={_error_code(body)})",
                code=_error_code(body),
                status=response.status_code,
            )
        self._token = str(body["access_token"]).strip()
        self._token_type = str(body.get("token_type") or "Bearer").strip()
        expires = None
        raw = str(body.get("expires_at") or "").strip()
        if raw:
            try:
                expires = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
            except ValueError:
                expires = None
        if expires is None:
            try:
                expires = datetime.now(KST) + timedelta(seconds=int(float(body.get("expires_in") or 600)))
            except ValueError:
                expires = datetime.now(KST) + timedelta(minutes=10)
        self._token_expires = expires

    # ---- 조회 ----
    def call(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """조회 API를 부르고 본문을 돌려준다. 실패하면 NHError를 낸다."""
        reissued = False
        rate_retries = 0
        while True:
            self._wait()
            headers = {"Authorization": self._authorization()}
            try:
                response = self._http.post(f"{self.base_url}{path}", headers=headers, json=payload)
            except httpx.HTTPError as error:
                raise NHError(f"{path} 요청 실패: {type(error).__name__}") from None
            try:
                body: Any = response.json()
            except ValueError:
                body = None
            code = _error_code(body)
            if (response.status_code == 401 or code in REISSUE_CODES) and not reissued:
                reissued = True
                self._token = None
                continue
            if code == RATE_LIMITED and rate_retries < RETRIES:
                rate_retries += 1
                self._sleep(BACKOFF_SEC * rate_retries)
                continue
            if code:
                raise NHError(f"{path} 오류 code={code} {_error_message(body)}".strip(), code=code, status=response.status_code)
            if response.status_code >= 400 or not isinstance(body, dict):
                raise NHError(f"{path} 오류 HTTP {response.status_code}", status=response.status_code)
            return body
