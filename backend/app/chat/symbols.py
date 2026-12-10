"""NH 종목 마스터에서 선물 종목을 찾는다. 옵션·스프레드는 다루지 않는다."""

import re
from dataclasses import asdict, dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

MASTER_DIR = Path(__file__).resolve().parents[3] / "docs" / "nh-api" / "symbol-master" / "originals"
DOMESTIC_FILES = ("국내/국내_지수선물스프레드옵션.txt", "국내/국내_주식선물스프레드옵션.txt", "국내/국내_상품선물스프레드옵션.txt")
OVERSEAS_FILES = ("해외/해외_cme선물스프레드.txt", "해외/해외_기타선물.txt")


@dataclass(frozen=True)
class Symbol:
    code: str
    name: str
    market: str  # domestic | overseas
    exchange: str  # 국내는 빈 문자열
    expiry: str  # 국내 YYYYMMDD, 해외 YYYYMM
    keywords: tuple[str, ...]  # 검색에 쓰는 이름들

    def view(self) -> dict[str, str]:
        data = asdict(self)
        del data["keywords"]
        return data


def _norm(value: str) -> str:
    return "".join(value.split()).lower()


@lru_cache(maxsize=1)
def load_symbols() -> tuple[Symbol, ...]:
    symbols: list[Symbol] = []
    for name in DOMESTIC_FILES:
        for line in (MASTER_DIR / name).read_text(encoding="utf-8").splitlines():
            row = line.split(";")
            if len(row) > 11 and row[1] == "F":
                label = re.sub(r"\s*\(\s*\d*\s*\)$", "", " ".join(row[10].split()))  # 끝의 승수 표기 "( 10)"는 뺀다
                keywords = (_norm(label.split(" F ")[0]), _norm(row[11].split(" F ")[0]))
                symbols.append(Symbol(row[8], label, "domestic", "", row[4], keywords))
    for name in OVERSEAS_FILES:
        for line in (MASTER_DIR / name).read_text(encoding="utf-8").splitlines():
            row = line.split(";")
            if len(row) > 15 and row[6] == "F":
                keywords = (_norm(row[4].split(" (")[0]), _norm(row[3].split(" (")[0]), _norm(row[14]))
                symbols.append(Symbol(row[0], row[4].strip(), "overseas", row[2], row[15], keywords))
    return tuple(symbols)


def find_symbol(code: str) -> Symbol | None:
    wanted = code.strip().upper()
    return next((s for s in load_symbols() if s.code.upper() == wanted), None)


def search_symbols(query: str, today: date | None = None, limit: int = 10) -> list[Symbol]:
    """종목명·종목코드·품목코드로 찾는다. 이름이 정확히 같은 것, 만기가 가까운 것이 앞에 온다."""
    exact = find_symbol(query)
    if exact:
        return [exact]
    wanted = _norm(query)
    if not wanted:
        return []
    day = (today or date.today()).strftime("%Y%m%d")
    found = []
    for symbol in load_symbols():
        if symbol.expiry < day[: len(symbol.expiry)]:
            continue
        if wanted in symbol.keywords:
            rank = 0
        elif any(wanted in keyword for keyword in symbol.keywords):
            rank = 1
        else:
            continue
        found.append((rank, symbol.expiry[:6], symbol.market, symbol.code, symbol))
    found.sort(key=lambda item: item[:4])
    return [item[4] for item in found[:limit]]


def symbol_name(code: str) -> str:
    symbol = find_symbol(code)
    return symbol.name if symbol else code
