"""alt_hedge 운영 명령 (`python -m alt_hedge.cli`).

| 명령 | 하는 일 |
|---|---|
| bootstrap | Git 스냅샷에서 전략 원천 데이터 적재 |
| backfill | 소스별 과거 데이터 수집 (lm, fomc, spot, futures, gdelt 순) |
| coverage | 거래일별 소스 가용 여부와 결측 수 요약 |
| status | 거래일 T의 `job_runs` 출력 |
| daily | 거래일 T 일별 작업 실행 (`jobs.run_job`) |
| recover | 마지막 신호 이후 빠진 원천 데이터·신호 복구 (`recovery.recover`, 서버 시작 시 자동 실행) |
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from alt_hedge import jobs, pipeline
from alt_hedge.bootstrap import seed_inputs
from alt_hedge.collect import fomc as fomc_mod
from alt_hedge.collect import futures as futures_mod
from alt_hedge.collect import gdelt as gdelt_mod
from alt_hedge.collect import lm_dict as lm_mod
from alt_hedge.collect import market as market_mod
from alt_hedge.config import load_config
from alt_hedge.db import init_db

logger = logging.getLogger(__name__)

SOURCES = ("lm", "fomc", "spot", "futures", "gdelt")
DEFAULT_LM_FILE = "lm/LoughranMcDonald_MasterDictionary_2020.csv"  # data/ 기준
SOURCE_START_KEYS = {
    "fomc": ("fomc_start", "2021-12-01"),
    "spot": ("spot_start", "2022-01-01"),
    "futures": ("futures_start", "2022-01-01"),
    "gdelt": ("gdelt_backfill_start", "2021-12-01"),
}


def _today_kst() -> str:
    return datetime.now(jobs.KST).date().isoformat()


def _parse_sources(text: str) -> list[str]:
    items = [s.strip() for s in text.split(",") if s.strip()]
    bad = [s for s in items if s not in SOURCES]
    if bad:
        raise SystemExit(f"알 수 없는 소스: {', '.join(bad)} (가능: {', '.join(SOURCES)})")
    return [s for s in SOURCES if s in items]


# ---------------------------------------------------------------------------
# backfill
# ---------------------------------------------------------------------------


def backfill_source(conn, cfg: dict[str, Any], source: str, start: str | None, end: str, args: argparse.Namespace) -> Any:
    if source == "lm":
        version = cfg.get("lm_version")
        if not version:
            raise lm_mod.LmDictError("config lm_version이 비어 있음")
        path = Path(args.lm_file) if args.lm_file else Path(cfg["db_path"]).parent / DEFAULT_LM_FILE
        return {"version": version, **lm_mod.load_dictionary(conn, path, str(version))}

    key, fallback = SOURCE_START_KEYS[source]
    s = start or str(cfg.get(key, fallback))
    if source == "fomc":
        res = fomc_mod.collect_statements(conn, s, end, jobs._fomc_fetcher(cfg))
        version = cfg.get("lm_version")
        if version:
            res["scored"] = len(fomc_mod.score_docs(conn, str(version)))
        return res
    if source == "spot":
        res = market_mod.collect_spot(conn, s, end, cfg)
        res["skipped"] = len(res.get("skipped") or [])
        return res
    if source == "futures":
        res = futures_mod.backfill(conn, jobs.nh_client(cfg), s, end)
        cont = res["continuous"]
        return {"contracts": res["contracts"], "cont_stored": cont.get("stored"), "cont_fetched": cont.get("fetched")}
    if source == "gdelt":
        return gdelt_mod.backfill_gkg(conn, s, end, cfg, max_chunks=args.gdelt_max_chunks)
    raise ValueError(source)


def cmd_backfill(conn, cfg: dict[str, Any], args: argparse.Namespace) -> int:
    end = args.end or _today_kst()
    failed = []
    for source in _parse_sources(args.sources):
        logger.info("backfill %s: %s ~ %s", source, args.start or "(config 시작일)", end)
        try:
            res = backfill_source(conn, cfg, source, args.start, end, args)
            print(f"[{source}] " + json.dumps(res, ensure_ascii=False, default=str))
        except Exception as error:
            conn.rollback()
            failed.append(source)
            logger.error("backfill %s 실패: %s: %s", source, type(error).__name__, error)
    if failed:
        print(f"실패한 소스: {', '.join(failed)}")
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# coverage
# ---------------------------------------------------------------------------


def coverage_rows(conn, cfg: dict[str, Any], start: str, end: str) -> list[dict[str, Any]]:
    """거래일별 소스 가용 여부.

    | 열 | 값 |
    |---|---|
    | spot | 그 날짜 현물 종가 행 유무 |
    | futures | 보유 월물 종가 있으면 front, 없고 연결선물 있으면 CONT, 둘 다 없으면 빈 값 |
    | gdelt | `compute_daily_gdelt_metrics` status (ok, zero, missing) |
    | fomc | 그 거래일 08:00 KST에 반영되는 최신 성명서 날짜, `lm_version` 점수 없으면 `*` |
    | signals | `signals_daily` 행이 있으면 flags(없으면 ok), 행이 없으면 빈 값 |
    """
    sessions = gdelt_mod.get_krx_sessions(start, end)
    if not sessions:
        return []
    s, e = sessions[0].isoformat(), sessions[-1].isoformat()
    spot = {r[0] for r in conn.execute(
        "SELECT date FROM market_daily WHERE date BETWEEN ? AND ? AND spot_close IS NOT NULL", (s, e))}
    fut = {tuple(r) for r in conn.execute(
        "SELECT date, fut_code, expiry FROM futures_daily "
        "WHERE date BETWEEN ? AND ? AND close > 0 AND (volume IS NULL OR volume > 0)", (s, e))}
    gd = gdelt_mod.compute_daily_gdelt_metrics(
        conn, s, e,
        end_offset_hours=int(cfg.get("gdelt_end_offset_hours", 1)),
        pct_window=int(cfg.get("pct_window", 252)),
        tone_threshold=float(cfg.get("gdelt_tone_threshold", 0.75)),
    )
    gd_status = {str(r["date"])[:10]: str(r["status"]) for r in gd.to_dict("records")} if not gd.empty else {}
    docs = pipeline._load_fomc(conn, str(cfg.get("lm_version") or ""))
    sig = {r[0]: (r[1] or "ok") for r in conn.execute(
        "SELECT date, flags FROM signals_daily WHERE date BETWEEN ? AND ?", (s, e))}
    roll_n = int(cfg.get("roll_days_before_expiry", 2))

    out = []
    for d in sessions:
        ds = d.isoformat()
        front = futures_mod.front_contract(d, roll_n)
        expiry = front.expiry.isoformat()
        futures = ""
        if (ds, front.code, expiry) in fut:
            futures = "front"
        elif (ds, futures_mod.CONT_CODE, expiry) in fut:
            futures = "CONT"
        latest = None
        for doc in docs:
            if doc["eff_date"] <= d:
                latest = doc
        fomc = "" if latest is None else latest["doc_date"] + ("" if latest["has_score"] else "*")
        out.append({
            "date": ds,
            "spot": "Y" if ds in spot else "",
            "futures": futures,
            "gdelt": gd_status.get(ds, "missing"),
            "fomc": fomc,
            "signals": sig.get(ds, ""),
        })
    return out


def summarize_coverage(rows: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "sessions": len(rows),
        "spot_missing": sum(1 for r in rows if not r["spot"]),
        "futures_missing": sum(1 for r in rows if not r["futures"]),
        "futures_cont_only": sum(1 for r in rows if r["futures"] == "CONT"),
        "gdelt_missing": sum(1 for r in rows if r["gdelt"] == "missing"),
        "fomc_none": sum(1 for r in rows if not r["fomc"]),
        "fomc_score_missing": sum(1 for r in rows if r["fomc"].endswith("*")),
        "signals_missing": sum(1 for r in rows if not r["signals"]),
    }


def cmd_coverage(conn, cfg: dict[str, Any], args: argparse.Namespace) -> int:
    rows = coverage_rows(conn, cfg, args.start, args.end)
    if not args.summary_only:
        print(f"{'date':<10}  {'spot':<4}  {'futures':<7}  {'gdelt':<7}  {'fomc':<11}  signals")
        for r in rows:
            print(f"{r['date']:<10}  {r['spot'] or '-':<4}  {r['futures'] or '-':<7}  {r['gdelt']:<7}  "
                  f"{r['fomc'] or '-':<11}  {r['signals'] or '-'}")
    print(json.dumps(summarize_coverage(rows), ensure_ascii=False))
    return 0


# ---------------------------------------------------------------------------
# status·daily
# ---------------------------------------------------------------------------


def cmd_status(conn, cfg: dict[str, Any], args: argparse.Namespace) -> int:
    status = jobs.get_status(conn, args.date)
    print(f"trade_date={args.date}")
    for step in jobs.STEPS:
        r = status.get(step)
        if r is None:
            print(f"  {step:<8} -")
            continue
        print(f"  {step:<8} {r['status']:<8} {r['started_at'] or ''} ~ {r['finished_at'] or ''}  {r['message'] or ''}")
    return 0


def cmd_daily(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    t = jobs.gdelt_mod.parse_date(args.date) if args.date else jobs.default_trade_date(args.phase)
    log_path = jobs.setup_logging(cfg, t, verbose=args.verbose)
    lock_path = Path(cfg["db_path"]).parent / "jobs.lock"
    try:
        with jobs.job_lock(lock_path):
            conn = init_db(cfg["db_path"])
            try:
                results = jobs.run_job(
                    conn, cfg, t,
                    phase=args.phase, only=args.only, retry_failed=args.retry_failed, force=args.force,
                )
            finally:
                conn.close()
    except jobs.LockTimeout as error:
        logger.error("%s", error)
        return 2
    logger.info("결과 %s %s (log: %s)", t, results, log_path)
    return jobs.exit_code(results)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m alt_hedge.cli", description="삼성전자 동적 헤지 운영 명령")
    parser.add_argument("--config", default=None, help="config.yaml 경로")
    parser.add_argument("--verbose", action="store_true", help="상세 로그")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("bootstrap", help="Git 스냅샷에서 전략 원천 데이터 적재")

    p = sub.add_parser("backfill", help="소스별 과거 데이터 수집")
    p.add_argument("--start", default=None, help="시작일 YYYY-MM-DD (기본: 소스별 config 시작일)")
    p.add_argument("--end", default=None, help="종료일 YYYY-MM-DD (기본: 오늘 KST)")
    p.add_argument("--sources", default=",".join(SOURCES), help=f"쉼표 구분 ({','.join(SOURCES)})")
    p.add_argument("--lm-file", default=None, help=f"LM Master Dictionary CSV (기본: data/{DEFAULT_LM_FILE})")
    p.add_argument("--gdelt-max-chunks", type=int, default=None, help="이번 실행에서 받을 GDELT 7일 청크 수 상한")

    p = sub.add_parser("coverage", help="거래일별 소스 가용 여부")
    p.add_argument("--start", required=True)
    p.add_argument("--end", required=True)
    p.add_argument("--summary-only", action="store_true", help="결측 요약만 출력")

    p = sub.add_parser("status", help="거래일 T의 job_runs 출력")
    p.add_argument("--date", required=True)

    sub.add_parser("recover", help="빠진 원천 데이터·신호 복구")

    p = sub.add_parser("daily", help="거래일 T 일별 작업 실행")
    p.add_argument("--date", default=None, help="거래일 YYYY-MM-DD (기본: phase별 규칙, jobs.default_trade_date)")
    p.add_argument("--phase", choices=sorted(jobs.PHASES), default="all")
    p.add_argument("--only", choices=jobs.STEPS, default=None, help="이 단계만 실행")
    p.add_argument("--retry-failed", action="store_true", help="ok가 아닌 단계만 실행")
    p.add_argument("--force", action="store_true", help="GDELT 08:00 KST 마감 미적용 (사후 복구용)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    if args.cmd == "daily":
        return cmd_daily(cfg, args)
    if args.cmd == "recover":
        from alt_hedge.scheduler import _ensure_console_log, run_recovery

        _ensure_console_log()
        out = run_recovery(cfg)
        print(json.dumps(out, ensure_ascii=False))
        return 1 if any(v.startswith("failed") for v in out.values()) else 0

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        stream=sys.stderr,
    )
    conn = init_db(cfg["db_path"])
    try:
        if args.cmd == "bootstrap":
            counts = seed_inputs(
                conn,
                version=str(cfg["lm_version"]),
                end=str(cfg["backtest_end"]),
                end_offset_hours=int(cfg.get("gdelt_end_offset_hours", 1)),
            )
            print(json.dumps(counts, ensure_ascii=False))
            return 0
        if args.cmd == "backfill":
            return cmd_backfill(conn, cfg, args)
        if args.cmd == "coverage":
            return cmd_coverage(conn, cfg, args)
        if args.cmd == "status":
            return cmd_status(conn, cfg, args)
    finally:
        conn.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
