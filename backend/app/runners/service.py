"""백테스트 실행 서비스. 요청을 검증하고, 백그라운드에서 데이터 준비와 시뮬레이션을 돌린다."""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from app.config import Settings
from app.nh.auth import KST
from app.nh.client import NHClient
from app.nh.domestic.quotes import fetch_minute_bars, fetch_quote
from app.nh.errors import NHError
from app.nh.overseas.quotes import fetch_minute_bars as fetch_overseas_minutes
from app.data.vix import latest as latest_vix
from app.records.store import RunRecorder, RunStore
from app.runners.availability import (
    AvailableRange,
    NHProbe,
    ProbeSource,
    RangeCache,
    sparse_below,
)
from app.runners.backtest import Assumptions, BacktestEngine, daily_bars, infer_tick
from alt_hedge.config import load_config as load_hedge_config
from app.runners import hedge_backtest
from app.runners.inputs import ExtraInputs
from app.runners.minute_backtest import MinuteBacktestEngine
from app.runners.overseas import (
    OVERSEAS_SESSION_MINUTES,
    OverseasProbe,
    has_keys,
    key_names,
    overseas_instrument_ready,
)
from app.runners.series import DailyFetcher, days_needed, nh_daily_fetcher, warmup_start
from app.runners.spread import SpreadProbe, loader_for, spread_daily_fetcher
from strategy_base.manifest import Manifest
from strategy_base.models import Bar
from strategy_base.registry import RegisteredStrategy, StrategyRegistry

DEFAULT_FEE_RATE = 0.000085
FEE_SOURCE = "NH선물 수수료 부과 기준(2026-09-07 개정) 개별주식선물 온라인 매매 표준수수료 0.0085%"
MAX_DAYS = 366
MAX_SLIPPAGE_TICKS = 20
# `history_bars`를 채우려고 시작일 앞으로 거슬러 조회하는 달력일 수
HISTORY_DAYS = 14


class BacktestRejected(Exception):
    """요청을 받아들이지 않았다. `status_code`는 API 응답 코드다."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass(frozen=True)
class LoadedData:
    days: dict[date, list[Bar]]
    last_trading_day: date | None
    # 스프레드 종목의 수수료 계산 가격(두 종목 체결대금 합의 기간 평균). 일반 종목은 `None`이다.
    fee_price: float | None = None


# (종목코드, 봉 분 단위, 시작일, 종료일, 진행 알림(완료 일수, 전체 일수)) -> 데이터
DataLoader = Callable[[str, int, date, date, Callable[[int, int], None]], LoadedData]


def describe_assumptions(
    settings: Settings,
    tick_size: float | None = None,
    slippage_ticks: int | None = None,
    fee_price: float | None = None,
) -> dict[str, Any]:
    """백테스트의 비용·체결 가정. 실행 기록과 수수료 조회 API가 같은 내용을 쓴다."""
    rate = settings.backtest_fee_rate
    return {
        "fee": {
            "rate": rate,
            "basis": (
                "체결대금(체결가 × 거래승수 × 수량)"
                if fee_price is None
                else f"두 종목 체결대금의 합(기간 평균 {fee_price:.4f} × 거래승수 × 수량)"
            ),
            "source": FEE_SOURCE if rate == DEFAULT_FEE_RATE else "환경변수 BACKTEST_FEE_RATE로 지정",
        },
        "slippage": {
            "ticks": settings.backtest_slippage_ticks if slippage_ticks is None else slippage_ticks,
            "tick_size": tick_size,
            "direction": "시장가 체결마다 불리한 방향" if fee_price is None else "시장가 체결마다 두 종목 모두 1호가씩 불리한 방향(스프레드 1틱)",
        },
        "fill": {
            "on_bar": "봉 마감 판단의 시장가 주문은 다음 봉 시가에 전량 체결(그날 마지막 봉이면 그 봉 종가)",
            "on_price": "장중 가격 판단의 시장가 주문은 그 가격에 전량 체결",
            "intrabar_path": "봉마다 시가 → 불리한 극단 → 유리한 극단 → 종가 순으로 호가 단위씩 이동",
        },
        "margin": "증거금과 주문가능수량을 제한하지 않음",
    }


def nh_loader(client: NHClient) -> DataLoader:
    def load(code: str, minutes: int, start: date, end: date, on_progress: Callable[[int, int], None]) -> LoadedData:
        quote = fetch_quote(client, code)
        weekdays = [start + timedelta(days=n) for n in range((end - start).days + 1)]
        weekdays = [day for day in weekdays if day.weekday() < 5]
        days: dict[date, list[Bar]] = {}
        for number, day in enumerate(weekdays, 1):
            bars = fetch_minute_bars(client, code, minutes=minutes, start=day, end=day)
            if bars:
                days[day] = bars
            on_progress(number, len(weekdays))
        return LoadedData(days, quote.last_trading_day)

    return load


def overseas_loader(client: NHClient, exchange: str) -> DataLoader:
    """기간의 분봉을 한 번에 받아 한국 시간 날짜별로 나눈다. 최종거래일은 알 수 없다."""

    def load(code: str, minutes: int, start: date, end: date, on_progress: Callable[[int, int], None]) -> LoadedData:
        bars = fetch_overseas_minutes(client, exchange, code, minutes=minutes, start=start, end=end)
        days: dict[date, list[Bar]] = {}
        for bar in bars:
            days.setdefault(bar.time.date(), []).append(bar)
        on_progress(1, 1)
        return LoadedData(days, None)

    return load


class BacktestService:
    def __init__(
        self,
        settings: Settings,
        registry: StrategyRegistry,
        store: RunStore,
        *,
        loader_factory: Callable[[], DataLoader] | None = None,
        probe_factory: Callable[[str, int], ProbeSource] | None = None,
        daily_fetcher: DailyFetcher | None = None,
        today: Callable[[], date] | None = None,
        hedge_cfg: dict[str, Any] | None = None,
    ):
        self._hedge_cfg = hedge_cfg
        self._settings = settings
        self._registry = registry
        self._store = store
        self._loader_factory = loader_factory
        self._probe_factory = probe_factory
        self._daily_fetcher = daily_fetcher or nh_daily_fetcher(settings)
        self._today = today or (lambda: datetime.now(KST).date())
        self._ranges = RangeCache(lambda: self._today())
        self._lock = threading.Lock()
        self._current: dict[str, str] | None = None
        self._thread: threading.Thread | None = None

    def assumptions(self) -> dict[str, Any]:
        return describe_assumptions(self._settings)

    def available_range(self, strategy_id: str) -> dict[str, Any]:
        """전략의 첫 번째 종목으로 백테스트할 수 있는 기간."""
        registered = self._registry.get(strategy_id)
        if registered is None:
            raise BacktestRejected(404, "전략을 찾을 수 없습니다")
        instrument = registered.manifest.instruments[0]
        if registered.manifest.backtest_engine == "alt_hedge":
            found_hedge = hedge_backtest.signal_range(self._hedge_config())
            return {
                "strategy_id": strategy_id,
                "instrument": {"name": instrument.name, "market": instrument.market, "code": instrument.code},
                "start": found_hedge[0].isoformat() if found_hedge else None,
                "end": found_hedge[1].isoformat() if found_hedge else None,
                "last_trading_day": found_hedge[1].isoformat() if found_hedge else None,
                "sparse_days": {},
            }
        if not instrument.code:
            raise BacktestRejected(422, "전략의 종목에 종목코드가 필요합니다")
        self._check_market(instrument)
        found = self._range(instrument, registered.manifest.bar.size)
        return {
            "strategy_id": strategy_id,
            "instrument": {"name": instrument.name, "market": instrument.market, "code": instrument.code},
            "start": found.start.isoformat() if found else None,
            "end": found.end.isoformat() if found else None,
            "last_trading_day": found.last_trading_day.isoformat() if found and found.last_trading_day else None,
            "sparse_days": {day.isoformat(): bars for day, bars in found.sparse_days.items()} if found else {},
        }

    def _hedge_config(self) -> dict[str, Any]:
        return self._hedge_cfg if self._hedge_cfg is not None else load_hedge_config()

    def _check_market(self, instrument: Any) -> None:
        """종목의 시장에 필요한 값과 NH 인증 정보가 있는지 확인한다."""
        if instrument.market == "overseas":
            problem = overseas_instrument_ready(instrument)
            if problem:
                raise BacktestRejected(422, problem)
        if not has_keys(self._settings, instrument.market):
            raise BacktestRejected(503, f"{key_names(instrument.market)} 환경변수를 설정하세요")

    def _make_loader(self, instrument: Any) -> DataLoader:
        if self._loader_factory is not None:
            return loader_for(instrument, self._loader_factory())
        if instrument.market == "overseas":
            return loader_for(instrument, overseas_loader(NHClient(self._settings, market="overseas"), instrument.exchange or ""))
        return loader_for(instrument, nh_loader(NHClient(self._settings)))

    def _make_probe(self, instrument: Any, minutes: int) -> ProbeSource:
        if instrument.legs:
            return SpreadProbe([self._make_probe(instrument.model_copy(update={"code": leg.code, "legs": None}), minutes) for leg in instrument.legs])
        if self._probe_factory is not None:
            return self._probe_factory(instrument.code or "", minutes)
        if instrument.market == "overseas":
            return OverseasProbe(NHClient(self._settings, market="overseas"), instrument.exchange or "", instrument.code or "", minutes)
        return NHProbe(NHClient(self._settings), instrument.code or "", minutes)

    def _range(self, instrument: Any, minutes: int) -> AvailableRange | None:
        session = OVERSEAS_SESSION_MINUTES if instrument.market == "overseas" else None
        try:
            return self._ranges.get(
                f"{instrument.market}:{instrument.code}",
                self._make_probe(instrument, minutes),
                sparse_below(minutes, session) if session else sparse_below(minutes),
            )
        except NHError as error:
            raise BacktestRejected(502, f"가능 기간을 확인하지 못했습니다: {type(error).__name__}") from error

    def current(self) -> dict[str, str] | None:
        """실행 중인 백테스트의 식별자. 없으면 `None`."""
        with self._lock:
            return dict(self._current) if self._current else None

    def join(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def start(
        self,
        strategy_id: str,
        start: date,
        end: date,
        initial_capital: float,
        params: dict[str, Any] | None = None,
        slippage_ticks: int | None = None,
    ) -> dict[str, str]:
        registered = self._registry.get(strategy_id)
        if registered is None:
            raise BacktestRejected(404, "전략을 찾을 수 없습니다")
        manifest = registered.manifest
        instrument = manifest.instruments[0]
        if manifest.backtest_engine == "alt_hedge":
            return self._start_hedge(registered, start, end, initial_capital, params)
        if manifest.bar.unit != "minute":
            raise BacktestRejected(422, "분봉 전략만 백테스트할 수 있습니다")
        if not instrument.code or not instrument.multiplier:
            raise BacktestRejected(422, "전략의 종목에 종목코드와 거래승수가 필요합니다")
        self._validate_period(start, end, initial_capital)
        if slippage_ticks is not None and not 0 <= slippage_ticks <= MAX_SLIPPAGE_TICKS:
            raise BacktestRejected(422, f"슬리피지는 0틱부터 {MAX_SLIPPAGE_TICKS}틱까지 입력할 수 있습니다")
        merged = self._merge_params(manifest, params)
        if manifest.backtest and "tick_size" in merged and merged["tick_size"] != manifest.backtest.tick_size:
            raise BacktestRejected(422, "전략의 틱 간격과 백테스트의 틱 간격이 일치해야 합니다")
        self._check_market(instrument)
        available = self._range(instrument, manifest.bar.size)
        if available is None:
            raise BacktestRejected(422, "백테스트할 수 있는 분봉이 없습니다")
        if start < available.start or end > available.end:
            raise BacktestRejected(
                422, f"백테스트할 수 있는 기간은 {available.start.isoformat()}부터 {available.end.isoformat()}까지입니다"
            )

        with self._lock:
            if self._current is not None:
                raise BacktestRejected(409, "이미 실행 중인 백테스트가 있습니다")
            recorder = self._store.start_run(
                strategy_id=strategy_id,
                strategy_name=manifest.name,
                mode="backtest",
                instrument={"name": instrument.name, "market": instrument.market, "code": instrument.code, "multiplier": instrument.multiplier},
                params=merged,
                period={"start": start.isoformat(), "end": end.isoformat()},
                initial_capital=initial_capital,
                assumptions=describe_assumptions(self._settings, slippage_ticks=slippage_ticks),
            )
            self._current = {"strategy_id": strategy_id, "mode": "backtest", "run_id": recorder.run_id}
            self._thread = threading.Thread(
                target=self._job,
                args=(recorder, registered, merged, start, end, initial_capital, slippage_ticks),
                daemon=True,
            )
            self._thread.start()
            return dict(self._current)

    def _start_hedge(
        self, registered: RegisteredStrategy, start: date, end: date, initial_capital: float, params: dict[str, Any] | None
    ) -> dict[str, str]:
        """삼성전자 동적 헤지: 저장된 일별 신호로 계산한다. 슬리피지는 적용하지 않는다."""
        manifest, cfg = registered.manifest, self._hedge_config()
        instrument = manifest.instruments[0]
        self._validate_period(start, end, initial_capital)
        merged = self._merge_params(manifest, params)
        available = hedge_backtest.signal_range(cfg)
        if available is None:
            raise BacktestRejected(422, "백테스트할 수 있는 저장된 헤지 신호가 없습니다")
        if start < available[0] or end > available[1]:
            raise BacktestRejected(
                422, f"백테스트할 수 있는 기간은 {available[0].isoformat()}부터 {available[1].isoformat()}까지입니다"
            )
        with self._lock:
            if self._current is not None:
                raise BacktestRejected(409, "이미 실행 중인 백테스트가 있습니다")
            recorder = self._store.start_run(
                strategy_id=registered.id,
                strategy_name=manifest.name,
                mode="backtest",
                instrument={"name": instrument.name, "market": instrument.market, "code": instrument.code, "multiplier": instrument.multiplier},
                params=merged,
                period={"start": start.isoformat(), "end": end.isoformat()},
                initial_capital=initial_capital,
                assumptions=hedge_backtest.describe_assumptions(cfg),
            )
            self._current = {"strategy_id": registered.id, "mode": "backtest", "run_id": recorder.run_id}
            self._thread = threading.Thread(
                target=self._hedge_job, args=(recorder, cfg, start, end, initial_capital), daemon=True
            )
            self._thread.start()
            return dict(self._current)

    def _hedge_job(self, recorder: RunRecorder, cfg: dict[str, Any], start: date, end: date, initial_capital: float) -> None:
        try:
            recorder.record("event", text="백테스트 시작", start=start.isoformat(), end=end.isoformat())

            def compute(done: int, total: int) -> None:
                recorder.update_meta(progress={"stage": "compute", "done": done, "total": total})

            compute(0, 0)
            result = hedge_backtest.run(recorder, cfg, start, end, initial_capital, compute)
            recorder.record("event", text="백테스트 완료", net_pnl=result["net_pnl"], trades=result["trade_count"])
            recorder.update_meta(progress={"stage": "done", "done": result["days"], "total": result["days"]})
            recorder.finish(result)
        except Exception as error:
            recorder.record("event", level="error", text=f"백테스트가 오류로 멈췄습니다: {type(error).__name__}: {error}")
            recorder.finish(status="error")
        finally:
            with self._lock:
                self._current = None

    def _extra_inputs(self, manifest: Manifest, instrument: Any, start: date, recorder: RunRecorder) -> ExtraInputs:
        series = {}
        if manifest.series:
            bars = spread_daily_fetcher(self._daily_fetcher)(instrument, days_needed(start, self._today()))
            series = {name: bars for name in manifest.series}
        vix = latest_vix()
        recorder.record("event", **vix.event())
        return ExtraInputs(series=series, vix=vix.history, margin=instrument.margin)

    def _validate_period(self, start: date, end: date, initial_capital: float) -> None:
        if initial_capital <= 0:
            raise BacktestRejected(422, "초기자금은 0보다 커야 합니다")
        if start > end:
            raise BacktestRejected(422, "시작일이 종료일보다 늦습니다")
        if end >= self._today():
            raise BacktestRejected(422, "종료일은 오늘보다 이전이어야 합니다")
        if (end - start).days + 1 > MAX_DAYS:
            raise BacktestRejected(422, f"기간은 {MAX_DAYS}일 이하여야 합니다")

    def _merge_params(self, manifest: Manifest, overrides: dict[str, Any] | None) -> dict[str, Any]:
        problem = manifest.override_problem(overrides)
        if problem:
            raise BacktestRejected(422, problem)
        return {**manifest.default_params(), **(overrides or {})}

    # ---- 백그라운드 실행 ----

    def _job(
        self,
        recorder: RunRecorder,
        registered: RegisteredStrategy,
        params: dict[str, Any],
        start: date,
        end: date,
        initial_capital: float,
        slippage_ticks: int | None,
    ) -> None:
        try:
            self._run(recorder, registered, params, start, end, initial_capital, slippage_ticks)
        except Exception as error:
            recorder.record("event", level="error", text=f"백테스트가 오류로 멈췄습니다: {type(error).__name__}: {error}")
            recorder.finish(status="error")
        finally:
            with self._lock:
                self._current = None

    def _run(
        self,
        recorder: RunRecorder,
        registered: RegisteredStrategy,
        params: dict[str, Any],
        start: date,
        end: date,
        initial_capital: float,
        slippage_ticks: int | None,
    ) -> None:
        manifest = registered.manifest
        instrument = manifest.instruments[0]
        minutes = manifest.bar.size
        recorder.record("event", text="백테스트 시작", start=start.isoformat(), end=end.isoformat())

        def prepare(done: int, total: int) -> None:
            recorder.update_meta(progress={"stage": "prepare", "done": done, "total": total})

        recorder.update_meta(progress={"stage": "prepare", "done": 0, "total": 0})
        loader = self._make_loader(instrument)
        loaded = loader(instrument.code or "", minutes, start, end, prepare)
        if not loaded.days:
            raise RuntimeError("조회 기간에 분봉 데이터가 없습니다")

        price_data = None
        if manifest.backtest is not None:
            price_data = loader(instrument.code or "", manifest.backtest.price_minutes, start, end, prepare)
            if set(price_data.days) != set(loaded.days):
                raise ValueError("신호 봉과 1분 가격 자료의 거래일이 일치하지 않습니다")
        tick = (
            manifest.backtest.tick_size
            if manifest.backtest
            else instrument.tick_size or infer_tick(loaded.days)
        )
        described = describe_assumptions(self._settings, tick, slippage_ticks, loaded.fee_price)
        if price_data is not None:
            described["fill"]["on_bar"] = "봉 마감 청산 주문은 다음 관측 1분 시가에 체결. 진입은 다음 가격에서 조건 검사. 당일 청산 미완료는 오류"
            described["fill"]["on_price"] = "관측 1분 가격 경로 판단의 시장가 주문은 해당 재현 가격에 전량 체결"
            described["fill"]["intrabar_path"] = "관측 1분봉 시가 → 보유 방향에 불리한 극단 → 유리한 극단 → 종가"
            described["fill"]["signal_minutes"] = minutes
            described["fill"]["price_minutes"] = 1
            described["fill"]["missing_minutes"] = "합성하지 않으며 다음 관측 가격에서 처리"
        recorder.update_meta(assumptions=described)
        assumptions = Assumptions(
            fee_rate=self._settings.backtest_fee_rate,
            slippage_ticks=self._settings.backtest_slippage_ticks if slippage_ticks is None else slippage_ticks,
            multiplier=instrument.multiplier or 1,
            tick_size=tick,
            fee_price=loaded.fee_price,
        )
        engine_type = MinuteBacktestEngine if price_data is not None else BacktestEngine
        extra = {"minute_days": price_data.days} if price_data is not None else {}
        if manifest.history_bars:
            warmup = loader(instrument.code or "", minutes, warmup_start(start, HISTORY_DAYS), start - timedelta(days=1), lambda done, total: None)
            extra["history"] = [bar for day in sorted(warmup.days) for bar in warmup.days[day]]
            extra["history_bars"] = manifest.history_bars
        extra["extras"] = self._extra_inputs(manifest, instrument, start, recorder)
        engine = engine_type(
            registered.strategy_class(params),
            recorder,
            assumptions,
            initial_capital=initial_capital,
            minutes=minutes,
            last_trading_day=loaded.last_trading_day,
            **extra,
        )

        def compute(done: int, total: int) -> None:
            recorder.update_meta(progress={"stage": "compute", "done": done, "total": total})

        compute(0, len(loaded.days))
        result = engine.run(loaded.days, compute)
        result["daily_bars"] = daily_bars(loaded.days)
        recorder.record("event", text="백테스트 완료", net_pnl=result["net_pnl"], trades=result["trade_count"])
        recorder.update_meta(progress={"stage": "done", "done": len(loaded.days), "total": len(loaded.days)})
        recorder.finish(result)
