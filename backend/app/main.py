from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from alt_hedge.config import load_config as load_alt_hedge_config
from app.api import backtests, chat, health, hedge, market, reports, runs, strategies, stream, sweeps, trading
from app.chat.service import ChatService
from app.config import Settings, load_settings
from app.nh.domestic.market import MarketService
from app.nh.hub import MarketHub
from app.records.store import RunStore
from app.reports.store import ReportStore
from app.runners.paper_service import PaperService
from app.runners.service import BacktestService
from app.sweep.store import SweepStore
from strategy_base.registry import StrategyRegistry


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        scheduler = None
        if settings.alt_hedge_scheduler:
            from alt_hedge.scheduler import DailyJobScheduler

            cfg = dict(app.state.alt_hedge_cfg)
            if settings.gdelt_bigquery_project:
                cfg["gdelt_bigquery_project"] = settings.gdelt_bigquery_project
            scheduler = DailyJobScheduler(cfg)
            scheduler.start()
        yield
        if scheduler is not None:
            await scheduler.stop()
        app.state.chat.close()
        await app.state.hub.close()

    app = FastAPI(title="모의매매·백테스트 API", lifespan=lifespan)
    app.state.settings = settings
    app.state.registry = StrategyRegistry(settings.strategies_dir)
    app.state.run_store = RunStore(settings.runs_dir)
    app.state.run_store.mark_interrupted()
    app.state.reports = ReportStore(settings.reports_dir)
    app.state.sweeps = SweepStore(settings.sweeps_dir)
    app.state.backtests = BacktestService(settings, app.state.registry, app.state.run_store)
    app.state.trading = PaperService(settings, app.state.registry, app.state.run_store)
    app.state.hub = MarketHub(settings)
    app.state.market = MarketService(settings)
    app.state.alt_hedge_cfg = load_alt_hedge_config()
    app.state.chat = ChatService(
        settings, app.state.registry, app.state.run_store, app.state.trading, app.state.market
    )
    app.include_router(health.router)
    app.include_router(strategies.router)
    app.include_router(runs.router)
    app.include_router(backtests.router)
    app.include_router(reports.router)
    app.include_router(sweeps.router)
    app.include_router(trading.router)
    app.include_router(market.router)
    app.include_router(stream.router)
    app.include_router(hedge.router)
    app.include_router(chat.router)
    return app
