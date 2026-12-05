"""삼성전자 주식선물 일봉 수집기 (NH선물 `국내_차트(일)`, 조회 전용).

모의 환경 확인 결과 (2026-12-04):
- 만기가 지난 월물 코드는 응답 0건이다. 현재 상장된 월물만 상장일부터 일봉을 준다.
- 연결선물(`cidx_yn=1`)은 상장 월물 아무 코드로 불러도 같은 시계열을 주며 2021-12-27부터 있다.
  최근월물을 만기일까지 들고 만기 다음 거래일에 다음 월물로 넘어간다.
- 연결선물에는 거래량 0인 채움 봉이 있다(2024-04-12~04-19, 2025-12-12~2026-12-03).
  채움 봉은 저장하지 않는다.
- `inq_ed_dt`는 그 날짜를 포함하지 않는다. 종료일 D까지 받으려면 D+1을 보낸다.

저장 규칙 (`futures_daily`):
- 월물 일봉: `fut_code`=종목코드(예: A116C000), `expiry`=그 월물 만기일.
- 연결선물: `fut_code`=`CONT`, `expiry`=그날 연결선물에 들어 있는 월물의 만기일.
  수익률은 같은 `expiry` 행끼리만 계산해야 롤 갭이 섞이지 않는다.
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import exchange_calendars as xcals
import pandas as pd

from alt_hedge.collect.gdelt import EXTRA_KRX_HOLIDAYS
from alt_hedge.collect.nh import DAILY_PATH, NHClient, NHError
from alt_hedge.config import load_config
from alt_hedge.db import init_db

logger = logging.getLogger(__name__)

CONT_CODE = "CONT"
SAMSUNG_UNDERLYING_CODE = "11"
MONTH_CODES = "123456789ABC"
# 2026년부터는 연도 끝자리 숫자(종목 마스터의 A116B000·A1171000로 확인).
# 2025년 이전은 KRX 구 연도 문자로 추정했으나 만기 월물이 조회되지 않아 검증하지 못했다.
LEGACY_YEAR_CODES = {2022: "S", 2023: "T", 2024: "V", 2025: "W"}
MAX_REQ_QTY = 9999
MAX_PAGES = 20
REPO_DIR = Path(__file__).resolve().parents[3]
SYMBOL_MASTER_PATH = REPO_DIR / "docs/nh-api/symbol-master/originals/국내/국내_주식선물스프레드옵션.txt"


@dataclass(frozen=True)
class Contract:
    year: int
    month: int
    code: str
    expiry: date


def parse_date(d: str | date) -> date:
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    s = str(d).strip()
    if len(s) == 8 and s.isdigit():
        return date(int(s[:4]), int(s[4:6]), int(s[6:]))
    return date.fromisoformat(s[:10])


@lru_cache(maxsize=1)
def krx_calendar() -> Any:
    return xcals.get_calendar("XKRX")


def is_session(d: date, calendar: Any | None = None) -> bool:
    if d in EXTRA_KRX_HOLIDAYS:
        return False
    cal = calendar or krx_calendar()
    return bool(cal.is_session(pd.Timestamp(d)))


def sessions_between(start: date, end: date, calendar: Any | None = None) -> list[date]:
    """`[start, end]` 구간의 KRX 거래일 목록."""
    if end < start:
        return []
    cal = calendar or krx_calendar()
    return [
        ts.date()
        for ts in cal.sessions_in_range(pd.Timestamp(start), pd.Timestamp(end))
        if ts.date() not in EXTRA_KRX_HOLIDAYS
    ]


# ---- 종목코드·만기 ----
def year_code(year: int) -> str:
    if year >= 2026:
        return str(year % 10)
    if year in LEGACY_YEAR_CODES:
        return LEGACY_YEAR_CODES[year]
    raise ValueError(f"연도 코드를 알 수 없습니다: {year}")


def contract_code(year: int, month: int, underlying: str = SAMSUNG_UNDERLYING_CODE) -> str:
    """주식선물 단축코드. 예: 삼성전자 2026년 11월물 → A116B000."""
    return f"A{underlying}{year_code(year)}{MONTH_CODES[month - 1]}000"


def contract_expiry(year: int, month: int, calendar: Any | None = None) -> date:
    """최종거래일: 그달 둘째 목요일, 휴장이면 앞당긴 직전 거래일."""
    first = date(year, month, 1)
    first_thu = first + timedelta(days=(3 - first.weekday()) % 7)
    d = first_thu + timedelta(days=7)
    while not is_session(d, calendar):
        d -= timedelta(days=1)
    return d


def make_contract(year: int, month: int, underlying: str = SAMSUNG_UNDERLYING_CODE, calendar: Any | None = None) -> Contract:
    return Contract(year, month, contract_code(year, month, underlying), contract_expiry(year, month, calendar))


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def nearest_contract(trade_date: str | date, calendar: Any | None = None, underlying: str = SAMSUNG_UNDERLYING_CODE) -> Contract:
    """만기가 거래일 이후(당일 포함)인 가장 가까운 월물. NH 연결선물이 담는 월물과 같다."""
    d = parse_date(trade_date)
    c = make_contract(d.year, d.month, underlying, calendar)
    if c.expiry < d:
        c = make_contract(*_next_month(d.year, d.month), underlying=underlying, calendar=calendar)
    return c


def next_contract(contract: Contract, calendar: Any | None = None, underlying: str = SAMSUNG_UNDERLYING_CODE) -> Contract:
    return make_contract(*_next_month(contract.year, contract.month), underlying=underlying, calendar=calendar)


def sessions_to_expiry(trade_date: str | date, expiry: date, calendar: Any | None = None) -> int:
    """거래일 다음 날부터 만기일까지의 거래일 수. 만기일 당일은 0."""
    d = parse_date(trade_date)
    return len(sessions_between(d + timedelta(days=1), expiry, calendar))


def front_contract(
    trade_date: str | date,
    roll_days_before_expiry: int = 2,
    calendar: Any | None = None,
    underlying: str = SAMSUNG_UNDERLYING_CODE,
) -> Contract:
    """전략이 보유할 최근월물.

    가장 가까운 월물의 만기까지 남은 거래일 수(`sessions_to_expiry`)가
    `roll_days_before_expiry` 이하이면 다음 월물을 돌려준다.
    N=2이면 만기 2거래일 전·1거래일 전·만기일에 다음 월물을 보유한다.
    N=0이어도 만기일 당일에는 다음 월물이다(만기 월물은 당일 최종결제).
    """
    c = nearest_contract(trade_date, calendar, underlying)
    if sessions_to_expiry(trade_date, c.expiry, calendar) <= roll_days_before_expiry:
        c = next_contract(c, calendar, underlying)
    return c


def contracts_for_range(
    start: str | date,
    end: str | date,
    calendar: Any | None = None,
    underlying: str = SAMSUNG_UNDERLYING_CODE,
    extra_months: int = 1,
) -> list[Contract]:
    """`[start, end]`에 최근월물이 되는 월물과 그 뒤 `extra_months`개 월물."""
    c = nearest_contract(start, calendar, underlying)
    last = nearest_contract(end, calendar, underlying)
    out = [c]
    while (c.year, c.month) < (last.year, last.month):
        c = next_contract(c, calendar, underlying)
        out.append(c)
    for _ in range(extra_months):
        c = next_contract(c, calendar, underlying)
        out.append(c)
    return out


def master_contracts(name: str = "삼성전자", path: str | Path = SYMBOL_MASTER_PATH) -> list[dict[str, str]]:
    """종목 마스터에서 해당 기초자산의 선물(월물) 행을 읽는다. 열 5=만기, 9=코드, 26=기초자산 코드."""
    p = Path(path)
    if not p.exists():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        cols = line.split(";")
        if len(cols) < 26 or cols[1] != "F" or not cols[10].startswith(name):
            continue
        rows.append({"code": cols[8], "expiry": cols[4], "name": " ".join(cols[10].split()), "underlying": cols[25]})
    return rows


# ---- 조회·저장 ----
def _num(value: Any) -> float | None:
    try:
        s = str(value).strip().replace(",", "")
        return float(s) if s else None
    except ValueError:
        return None


def fetch_daily(
    client: NHClient,
    sym: str,
    *,
    start: str | date | None = None,
    end: str | date | None = None,
    continuous: bool = False,
) -> list[dict[str, Any]]:
    """일봉을 `[start, end]`(양끝 포함)로 받아 날짜 오름차순으로 돌려준다.

    반환 행: date(YYYY-MM-DD), open, close, volume.
    """
    payload = {
        "nght_tp": "1",
        "sym": sym,
        "inq_strt_dt": parse_date(start).strftime("%Y%m%d") if start else "00000000",
        # inq_ed_dt는 그 날짜를 포함하지 않는다.
        "inq_ed_dt": (parse_date(end) + timedelta(days=1)).strftime("%Y%m%d") if end else "99999999",
        "req_qty": str(MAX_REQ_QTY),
        "cidx_yn": "1" if continuous else "0",
        "nxt_key": "99999999",
        "fut_cidx_exp_mod": "0",
    }
    by_date: dict[str, dict[str, Any]] = {}
    seen_keys: set[str] = set()
    for _ in range(MAX_PAGES):
        body = client.call(DAILY_PATH, payload)
        rows = body.get("Occurs1") or []
        if not isinstance(rows, list):
            raise NHError(f"{DAILY_PATH} 응답의 Occurs1 형식이 올바르지 않습니다")
        for r in rows:
            raw = str(r.get("occurs1_ref_dt") or "").strip()
            close = _num(r.get("occurs1_close_pric"))
            if len(raw) != 8 or close is None:
                continue
            d = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
            by_date[d] = {
                "date": d,
                "open": _num(r.get("occurs1_open_pric")),
                "close": close,
                "volume": _num(r.get("occurs1_cum_trd_qty")),
            }
        nxt = str(body.get("nxt_key") or "").strip()
        if len(rows) < MAX_REQ_QTY or not nxt or nxt in seen_keys:
            break
        seen_keys.add(nxt)
        payload = {**payload, "nxt_key": nxt}
    out = sorted(by_date.values(), key=lambda r: r["date"])
    if start:
        out = [r for r in out if r["date"] >= parse_date(start).isoformat()]
    if end:
        out = [r for r in out if r["date"] <= parse_date(end).isoformat()]
    return out


def upsert_futures_rows(conn: sqlite3.Connection, fut_code: str, rows: Iterable[dict[str, Any]], expiry: date | str | None = None) -> int:
    """`futures_daily`에 넣는다. 행에 `expiry`가 있으면 그 값을 쓴다."""
    params = []
    for r in rows:
        exp = r.get("expiry", expiry)
        params.append((r["date"], fut_code, parse_date(exp).isoformat() if exp else None, r["open"], r["close"], r["volume"]))
    if not params:
        return 0
    with conn:
        conn.executemany(
            """
            INSERT INTO futures_daily (date, fut_code, expiry, open, close, volume)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(date, fut_code) DO UPDATE SET
                expiry = excluded.expiry,
                open = excluded.open,
                close = excluded.close,
                volume = excluded.volume
            """,
            params,
        )
    return len(params)


def continuous_rows(raw_rows: list[dict[str, Any]], calendar: Any | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """연결선물 봉에 담긴 월물 만기를 붙이고, 거래량 0인 채움 봉을 걸러 낸다.

    반환: (저장할 행, 버린 날짜 목록)
    """
    kept, dropped = [], []
    for r in raw_rows:
        if not r.get("volume"):
            dropped.append(r["date"])
            continue
        kept.append({**r, "expiry": nearest_contract(r["date"], calendar).expiry})
    return kept, dropped


def collect_contract(
    conn: sqlite3.Connection, client: NHClient, contract: Contract, start: str | date, end: str | date
) -> int:
    rows = fetch_daily(client, contract.code, start=start, end=end)
    rows = [row for row in rows if row["volume"] is None or row["volume"] > 0]
    return upsert_futures_rows(conn, contract.code, rows, contract.expiry)


def collect_continuous(
    conn: sqlite3.Connection,
    client: NHClient,
    start: str | date,
    end: str | date,
    *,
    anchor_code: str | None = None,
    calendar: Any | None = None,
) -> dict[str, Any]:
    """연결선물을 `CONT`로 저장한다. `anchor_code`는 조회에 쓸 상장 월물 코드."""
    anchor = anchor_code or nearest_contract(date.today(), calendar).code
    raw = fetch_daily(client, anchor, start=start, end=end, continuous=True)
    kept, dropped = continuous_rows(raw, calendar)
    n = upsert_futures_rows(conn, CONT_CODE, kept)
    return {"anchor": anchor, "fetched": len(raw), "stored": n, "dropped_zero_volume": dropped}


def backfill(
    conn: sqlite3.Connection,
    client: NHClient,
    start: str | date,
    end: str | date,
    *,
    calendar: Any | None = None,
    anchor_code: str | None = None,
) -> dict[str, Any]:
    """`[start, end]`의 월물별 일봉과 연결선물을 저장한다. 만기 지난 월물은 0건일 수 있다."""
    per_contract: dict[str, int] = {}
    for c in contracts_for_range(start, end, calendar):
        try:
            per_contract[c.code] = collect_contract(conn, client, c, start, end)
        except NHError as error:
            logger.warning("월물 %s 조회 실패: %s", c.code, error)
            per_contract[c.code] = -1
    cont = collect_continuous(conn, client, start, end, anchor_code=anchor_code, calendar=calendar)
    return {"contracts": per_contract, "continuous": cont}


def collect_daily(
    conn: sqlite3.Connection,
    client: NHClient,
    trade_date: str | date,
    *,
    roll_days_before_expiry: int = 2,
    calendar: Any | None = None,
) -> dict[str, Any]:
    """하루치: 가장 가까운 월물, 전략 보유 월물, 그다음 월물과 연결선물을 저장한다."""
    d = parse_date(trade_date)
    near = nearest_contract(d, calendar)
    front = front_contract(d, roll_days_before_expiry, calendar)
    codes = {near.code: near, front.code: front}
    nxt = next_contract(front, calendar)
    codes[nxt.code] = nxt
    out = {code: collect_contract(conn, client, c, d, d) for code, c in codes.items()}
    cont = collect_continuous(conn, client, d, d, anchor_code=near.code, calendar=calendar)
    return {"contracts": out, "continuous": cont, "front": front.code}


def coverage_report(
    conn: sqlite3.Connection,
    start: str | date,
    end: str | date,
    *,
    roll_days_before_expiry: int = 2,
    calendar: Any | None = None,
) -> dict[str, Any]:
    """저장된 행 수와 KRX 거래일 대비 빈 날짜를 요약한다."""
    sessions = [s.isoformat() for s in sessions_between(parse_date(start), parse_date(end), calendar)]
    counts = {
        r["fut_code"]: {"rows": r["n"], "first": r["first"], "last": r["last"], "expiry": r["expiry"]}
        for r in conn.execute(
            """SELECT fut_code, COUNT(*) n, MIN(date) first, MAX(date) last, MAX(expiry) expiry
               FROM futures_daily WHERE date BETWEEN ? AND ? GROUP BY fut_code ORDER BY fut_code""",
            (parse_date(start).isoformat(), parse_date(end).isoformat()),
        )
    }
    stored = {(r["date"], r["fut_code"]) for r in conn.execute(
        "SELECT date, fut_code FROM futures_daily WHERE date BETWEEN ? AND ?",
        (parse_date(start).isoformat(), parse_date(end).isoformat()),
    )}
    cont_missing = [s for s in sessions if (s, CONT_CODE) not in stored]
    front_missing = [
        s for s in sessions
        if (s, front_contract(s, roll_days_before_expiry, calendar).code) not in stored
    ]
    return {
        "sessions": len(sessions),
        "counts": counts,
        "cont_missing": cont_missing,
        "front_missing": front_missing,
    }


def _ranges(days: list[str]) -> list[str]:
    """연속 거래일 목록을 'a~b(n)' 묶음으로 줄인다(달력 7일 이내 간격은 이어진 것으로 본다)."""
    if not days:
        return []
    out, s, prev, n = [], days[0], days[0], 1
    for d in days[1:]:
        if (parse_date(d) - parse_date(prev)).days <= 7:
            prev, n = d, n + 1
            continue
        out.append(f"{s}~{prev}({n})")
        s, prev, n = d, d, 1
    out.append(f"{s}~{prev}({n})")
    return out


def probe(client: NHClient, *, today: date | None = None, calendar: Any | None = None) -> dict[str, Any]:
    """조회 가능 범위 확인: 상장·만기 월물 코드와 연결선물(만기수정 유무)을 불러 본다."""
    today = today or date.today()
    result: dict[str, Any] = {"env": client.settings.env, "master_check": [], "contracts": {}, "continuous": {}}
    for m in master_contracts():
        y, mo = int(m["expiry"][:4]), int(m["expiry"][4:6])
        c = make_contract(y, mo, calendar=calendar)
        result["master_check"].append(
            {"code": m["code"], "computed_code": c.code, "expiry": m["expiry"], "computed_expiry": c.expiry.strftime("%Y%m%d")}
        )
    near = nearest_contract(today, calendar)
    samples = [near]
    c = near
    for _ in range(3):
        c = next_contract(c, calendar)
        samples.append(c)
    y, mo = near.year, near.month
    for _ in range(14):  # 만기 지난 월물
        y, mo = (y - 1, 12) if mo == 1 else (y, mo - 1)
        try:
            samples.append(make_contract(y, mo, calendar=calendar))
        except ValueError:
            break
    for s in samples:
        try:
            rows = fetch_daily(client, s.code)
            result["contracts"][s.code] = {
                "expiry": s.expiry.isoformat(), "rows": len(rows),
                "first": rows[0]["date"] if rows else None, "last": rows[-1]["date"] if rows else None,
            }
        except NHError as error:
            result["contracts"][s.code] = {"expiry": s.expiry.isoformat(), "error": error.code or str(error)}
    for mod in ("0", "1"):
        payload_rows = []
        try:
            body = client.call(DAILY_PATH, {
                "nght_tp": "1", "sym": near.code, "inq_strt_dt": "00000000", "inq_ed_dt": "99999999",
                "req_qty": str(MAX_REQ_QTY), "cidx_yn": "1", "nxt_key": "99999999", "fut_cidx_exp_mod": mod,
            })
            payload_rows = sorted(body.get("Occurs1") or [], key=lambda r: r.get("occurs1_ref_dt", ""))
            zero = [f"{r['occurs1_ref_dt'][:4]}-{r['occurs1_ref_dt'][4:6]}-{r['occurs1_ref_dt'][6:]}"
                    for r in payload_rows if not _num(r.get("occurs1_cum_trd_qty"))]
            result["continuous"][f"exp_mod={mod}"] = {
                "rows": len(payload_rows),
                "first": payload_rows[0]["occurs1_ref_dt"] if payload_rows else None,
                "last": payload_rows[-1]["occurs1_ref_dt"] if payload_rows else None,
                "zero_volume": _ranges(zero),
            }
        except NHError as error:
            result["continuous"][f"exp_mod={mod}"] = {"error": error.code or str(error)}
    return result


# ---- CLI ----
def _print_coverage(rep: dict[str, Any]) -> None:
    print(f"KRX 거래일 {rep['sessions']}일")
    for code, v in rep["counts"].items():
        print(f"  {code}: {v['rows']}행 {v['first']}~{v['last']} expiry={v['expiry']}")
    print(f"  CONT 빈 거래일 {len(rep['cont_missing'])}일: {', '.join(_ranges(rep['cont_missing']))}")
    print(f"  보유 월물(front) 빈 거래일 {len(rep['front_missing'])}일: {', '.join(_ranges(rep['front_missing']))}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="삼성전자 주식선물 일봉 수집 (NH선물 조회 전용)")
    parser.add_argument("--config", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe", help="만기 지난 월물·연결선물 조회 가능 범위 확인")
    p_back = sub.add_parser("backfill", help="기간 일봉 저장")
    p_back.add_argument("--start", default=None)
    p_back.add_argument("--end", default=None)
    p_daily = sub.add_parser("daily", help="하루치 일봉 저장")
    p_daily.add_argument("--date", required=True)
    p_cov = sub.add_parser("coverage", help="저장 행 수와 빈 거래일 요약")
    p_cov.add_argument("--start", default=None)
    p_cov.add_argument("--end", default=None)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config(args.config)
    roll_n = int(cfg.get("roll_days_before_expiry", 2))
    default_start = str(cfg.get("futures_start", "2022-01-01"))
    default_end = (date.today() - timedelta(days=1)).isoformat()

    if args.cmd == "coverage":
        conn = init_db(cfg["db_path"])
        _print_coverage(coverage_report(conn, args.start or default_start, args.end or default_end, roll_days_before_expiry=roll_n))
        return 0

    client = NHClient()
    if args.cmd == "probe":
        res = probe(client)
        print(f"env={res['env']}")
        for m in res["master_check"]:
            ok = m["code"] == m["computed_code"] and m["expiry"] == m["computed_expiry"]
            print(f"  master {m['code']} expiry={m['expiry']} computed={m['computed_code']}/{m['computed_expiry']} {'OK' if ok else 'MISMATCH'}")
        for code, v in res["contracts"].items():
            print(f"  {code} {v}")
        for k, v in res["continuous"].items():
            print(f"  continuous {k}: {v}")
        return 0

    conn = init_db(cfg["db_path"])
    if args.cmd == "backfill":
        start, end = args.start or default_start, args.end or default_end
        res = backfill(conn, client, start, end)
        for code, n in res["contracts"].items():
            print(f"  {code}: {n}행")
        cont = res["continuous"]
        print(f"  CONT: 받음 {cont['fetched']}, 저장 {cont['stored']}, 채움 봉 제외 {', '.join(_ranges(cont['dropped_zero_volume']))}")
        _print_coverage(coverage_report(conn, start, end, roll_days_before_expiry=roll_n))
        return 0
    if args.cmd == "daily":
        if not is_session(parse_date(args.date)):
            print(f"{args.date}는 KRX 거래일이 아닙니다")
            return 0
        res = collect_daily(conn, client, args.date, roll_days_before_expiry=roll_n)
        print(res["front"], res["contracts"], {k: v for k, v in res["continuous"].items() if k != "dropped_zero_volume"})
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
