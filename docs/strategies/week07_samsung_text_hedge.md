# 7주차 삼성전자 텍스트 불안도 동적 헤지

이 문서는 구현 명세다.
API 키만 넣으면 바로 구현·실행할 수 있도록 데이터 출처, 계산식, 일정, 실패 처리를 확정한다.
기존 저장소의 전략 구조와 무관한 독립 서비스로 설계한다.
외부 사실은 2026-12-01~02에 공식 문서 또는 실제 HTTP 호출로 확인했다.
키가 없어 확인하지 못한 항목은 [§11 키 발급 직후 확인 목록](#11-키-발급-직후-확인-목록)에 모았다.

## 1. 전략 요약

| 항목 | 내용 |
|---|---|
| 보유 자산 | 삼성전자 현물(005930) `Q`주, 매도하지 않는다 |
| 헤지 수단 | 삼성전자 주식선물 최근월물 매도 |
| 결정 주기 | 거래일마다 1회, 기준시각 08:00 KST |
| 결정 값 | 헤지비율 `h` (0~1) |
| 기존 방식 | 숫자 위험 `R_num`만으로 `h_base = f(R_num)` |
| 개선 방식 | 텍스트 위험 `R_txt`가 더 높으면 `h = f(R_num + k·max(0, R_txt − R_num))` |

- 숫자 위험과 텍스트 위험은 둘 다 **최근 252거래일 백분위(0~1)** 로 만든다.
- 두 값의 분포가 같으므로 `R_txt − R_num`이 "텍스트가 가격보다 더 불안한 정도"가 된다.
- 텍스트는 헤지를 늘리는 방향으로만 작동한다.

```mermaid
flowchart LR
  subgraph 숫자
    KRX[KRX Open API<br/>VKOSPI·현물·선물] --> RN[R_num]
    FRED[FRED DGS10] --> RN
  end
  subgraph 텍스트
    GDELT[GDELT DOC API] --> G[G 미디어]
    FED[Fed 성명서] --> LLM[Claude 채점]
    BOK[한국은행 결정문 PDF] --> LLM
    LLM --> C[C 중앙은행]
    DART[OpenDART 공시목록] --> D[D 공시 이벤트]
    G --> RT[R_txt]
    C --> RT
    D --> RT
  end
  RN --> H[헤지비율 h]
  RT --> H
  H --> N[계약 수 → NH 주문]
```

## 2. 필요한 키와 환경변수

| 환경변수 | 발급처 | 필수 | 비고 |
|---|---|---|---|
| `DART_API_KEY` | opendart.fss.or.kr → 인증키 신청 | 필수 | 개인은 즉시 발급, 하루 20,000건 |
| `KRX_API_KEY` | openapi.krx.co.kr → 회원가입 → API 인증키 신청 | 필수 | 하루 10,000건, 유효기간 1년 |
| `ANTHROPIC_API_KEY` | platform.claude.com | 필수 | 중앙은행 문서 채점 |
| `FRED_API_KEY` | fred.stlouisfed.org 계정 | 선택 | 없으면 키 없는 CSV 경로 사용 |
| NH API 키 | 기존 NH선물 발급 키 | 주문 시 필수 | 백테스트에는 불필요 |

- GDELT·Fed·한국은행 웹은 키가 필요 없다.
- 키는 환경변수로만 받고 로그·DB·LLM 입력에 넣지 않는다.
- LLM에는 공개 문서 본문만 보낸다.

## 3. 일정 (KST, 거래일 `T`)

| 시각 | 작업 |
|---|---|
| 03:00/04:00 | FOMC 성명서 발표(서머타임/표준시, 14:00 ET) |
| 07:05 | GDELT 수집 시작(구간 끝 07:00 KST) |
| 08:00 | 기준시각 `cutoff(T)` |
| 08:05 | KRX → FRED → DART → 중앙은행 수집 |
| 08:35 | 모든 수집 마감, 미수집 항목은 §7 처리 |
| 08:40 | 신호·헤지비율 계산, `signals_daily`에 고정 저장 |
| 09:05 | 리밸런싱 주문(현물 시가 형성 이후) |

- 거래일 판정은 `exchange_calendars`의 `XKRX` 캘린더를 쓴다(실측 확인, 1년 뒤까지만 들어 있으므로 패키지를 매년 갱신한다).
- `T−1`은 같은 캘린더의 직전 세션이다.

## 4. 숫자 위험 `R_num` (기존 방식)

### 4.1 데이터

| 데이터 | 엔드포인트 | 사용 필드 | 사용 시점 |
|---|---|---|---|
| VKOSPI | `GET https://data-dbg.krx.co.kr/svc/apis/idx/drvprod_dd_trd?basDd=YYYYMMDD` | `IDX_NM == "코스피 200 변동성지수"` 행의 `CLSPRC_IDX` | `T−1` 종가 |
| 삼성전자 현물 | `GET https://data-dbg.krx.co.kr/svc/apis/sto/stk_bydd_trd?basDd=` | `ISU_CD`에 `005930`이 들어간 행의 `TDD_OPNPRC`, `TDD_CLSPRC` | `T−1` 종가 |
| 삼성전자 선물 | `GET https://data-dbg.krx.co.kr/svc/apis/drv/eqsfu_stk_bydd_trd?basDd=` | `ISU_NM`, `TDD_OPNPRC`, `TDD_CLSPRC` | 백테스트 체결·손익 |
| 미국 10년 금리 | `GET https://api.stlouisfed.org/fred/series/observations?series_id=DGS10&api_key=...&file_type=json` | `observations[].date`, `value` | 아래 규칙 |

- KRX 인증은 요청 헤더 `AUTH_KEY: {KRX_API_KEY}`로 한다.
- KRX 응답 행 목록은 `OutBlock_1`이다.
- KRX 숫자 필드는 쉼표가 들어간 문자열이므로 쉼표를 지우고 변환한다.
- KRX 데이터는 2010-01-04부터 있고, 1회 호출이 하루치 전 종목이다.
- FRED 키가 없으면 `https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10&cosd=YYYY-MM-DD`를 쓴다(실측 확인).
- DGS10 `value`가 `.` 또는 빈 값인 날은 버린다.

**DGS10 사용 규칙**

- DGS10의 관측일 `d` 값은 미국 다음 영업일 `next_us_bday(d)` 오후(ET)에 게시된다.
- `T`에는 `next_us_bday(d) ≤ (T의 달력 날짜 − 2일)`을 만족하는 가장 최근 `d`만 쓴다.
- 미국 영업일은 `pandas.tseries.holiday.USFederalHolidayCalendar` 기준 평일이다.
- 이 규칙은 월요일과 미국 휴일 다음 날에도 미래 값을 쓰지 않는다.

### 4.2 지표

| 지표 | 계산 | 높을수록 |
|---|---|---|
| `x1` VKOSPI | `T−1` 종가 | 위험 |
| `x2` 실현변동성 | 삼성전자 일 로그수익률의 20거래일 표준편차 × √252 | 위험 |
| `x3` 하락 이격 | `−(종가 / MA60 − 1)` | 위험 |
| `x4` 금리 충격 | 사용 가능한 최신 DGS10 − 그보다 5개 관측일 전 DGS10 (%p) | 위험 |

### 4.3 계산

```
pct(x_t) = (#{x in W : x < x_t} + 0.5 · #{x in W : x = x_t}) / |W|
           # W = t를 포함한 최근 252거래일 값
R_num    = pct( (pct(x1) + pct(x2) + pct(x3) + pct(x4)) / 4 )
```

- 평균을 한 번 더 백분위로 바꿔 `R_num`을 0~1에 고르게 퍼뜨린다.

## 5. 텍스트 위험 `R_txt` (개선 방식)

```
R_txt = max( pct(0.7 · G + 0.3 · C) ,  D )
```

| 신호 | 의미 | 범위 | 갱신 |
|---|---|---|---|
| `G` | 글로벌 미디어 불안 | 0~1 | 매일 |
| `C` | 중앙은행 발표 불안 | 0~1 | 연 16회 안팎 |
| `D` | 공시 이벤트 위험 | 0~1, 평소 0 | 이벤트 발생 시 |

- `G`·`C`는 연속 신호라서 가중합한 뒤 백분위로 바꿔 `R_num`과 척도를 맞춘다.
- `D`는 드문 이벤트라서 `max`로 반영해, 중대 공시 하나만으로도 텍스트 위험이 즉시 올라가게 한다.

### 5.1 `G` 글로벌 미디어 (GDELT DOC 2.0 API)

**요청** (하루 2회)

```
GET https://api.gdeltproject.org/api/v2/doc/doc
  ?query=%22samsung%20electronics%22&mode=timelinetone&format=json
  &startdatetime={E−7일}&enddatetime={E}
GET 같은 주소, mode=timelinevolraw
```

- `E`는 `cutoff(T) − 1시간` = `T`의 달력 날짜 전날 22:00 UTC다(`YYYYMMDDHHMMSS`).
- 1시간 여유는 GDELT 15분 집계 지연으로 마지막 시간대가 덜 채워지는 것을 막는다.
- 7일 구간을 요청하면 1시간 해상도로 온다(실측 확인).
- 응답 형태는 `timeline[0].data[] = {date: "YYYYMMDDTHHMMSSZ", value, norm}`이다.
- `timelinetone.value`는 그 시간 기사 평균 톤이다(음수일수록 부정).
- `timelinevolraw.value`는 매칭 기사 수, `norm`은 GDELT가 그 시간에 수집한 전체 기사 수다.
- 2017-01-01 이후 전 기간을 같은 방식으로 조회할 수 있다(공식 블로그 2018-05-18, 실측 확인).

**일 지표**

`T`의 구간 `I(T)`는 `(E(T−1), E(T)]`의 시간들이다(월요일은 72시간).

```
cnt   = Σ_{i∈I} value_i                   # 응답에 없는 시간은 0건
nrm   = Σ_{i∈I, 응답에 있음} norm_i
tone  = Σ (tone_i · value_i) / cnt         # cnt = 0이면 결측
lvr   = log((cnt + 1) / nrm)
G     = 0.5 · pct(−tone) + 0.5 · pct(lvr)  # tone 결측이면 pct(−tone) = 0.5
```

- 원시 기사 수 대신 `norm` 대비 비율을 쓰는 이유는 `norm`이 2017년 중앙값 643k에서 2026년 133k로 줄었기 때문이다.
- 이 축에 실제로 2017-02-17(2,554건) 같은 급증일이 있었다(실측).

**레이트리밋과 오류**

| 상황 | 처리 |
|---|---|
| HTTP 429 + 평문 "limit requests to one every 5 seconds" | 60, 120, 180, 240, 300, 300…초 간격으로 재시도, 08:35에 중단 |
| HTTP 200인데 본문이 JSON이 아님 | 오류로 보고 같은 재시도 |
| 두 요청 사이 | 최소 60초 |

- 실측에서 첫 요청부터 429가 몇 분씩 이어지는 경우가 있었으므로 07:05에 시작한다.

**백필**

- 2017-01-01부터 7일 청크로 받는다. 약 515주 × 2요청 ≈ 1,030요청이다.
- 레이트리밋 때문에 수일 걸릴 수 있으므로 청크마다 원본을 저장하고 이어받는다.
- 라이브와 백필은 같은 함수(7일 요청 → `I(T)` 잘라 쓰기)를 쓴다.
- 원시 테이블은 나중 값으로 갱신해도 되지만, 라이브 결정에 쓴 신호는 `signals_daily`에 고정한다.

### 5.2 `C` 중앙은행 발표 (Fed + 한국은행, Claude 채점)

**대상 문서** (의사록·연설은 넣지 않는다)

| 기관 | 문서 | 목록 | 본문 |
|---|---|---|---|
| Fed | FOMC 성명서 | 2015~2020: `https://www.federalreserve.gov/monetarypolicy/fomchistoricalYYYY.htm`<br/>2021~: `https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm`<br/>라이브: RSS `https://www.federalreserve.gov/feeds/press_monetary.xml`의 제목이 정확히 `Federal Reserve issues FOMC statement`인 항목 | `/newsevents/pressreleases/monetaryYYYYMMDDa.htm`의 `div.col-xs-12.col-sm-8.col-md-8` 텍스트 |
| 한국은행 | 통화정책방향 결정문 | `https://www.bok.or.kr/portal/singl/crncyPolicyDrcMtg/listYear.do?mtgSe=A&menuNo=200755&pYear=YYYY` (라이브도 올해 페이지를 매일 확인) | 첨부 `국문보도자료(YYMM).pdf` → `pypdf` 텍스트 |

- Fed RSS에는 SEP 등 다른 항목도 같은 시각에 올라오므로 제목은 완전일치로 거른다.
- Fed·한국은행 페이지는 정적 HTML이라 `httpx` + `beautifulsoup4`로 충분하다.
- 한국은행 첨부 다운로드(`/portal/cmmn/file/fileDown.do?...`)는 302 리다이렉트를 따라가야 한다(`follow_redirects=True`).
- 한국은행은 라이브와 과거 모두 PDF 하나만 원문으로 쓴다.

**반영 시점**

| 기관 | 발표 | `T`에 반영하는 조건 |
|---|---|---|
| Fed | 성명서 날짜 `d`(ET) 14:00 = `d+1` 03:00/04:00 KST | `T`의 달력 날짜 > `d` |
| 한국은행 | 발표일 `d` 장중(RSS 기준 10:30 KST) | `T` > `d` (다음 거래일부터) |

- 2020-03-03, 2020-03-15 같은 임시 성명도 같은 규칙이다(늦어도 `d+1` 07:00 KST 이전 발표).
- 백필 후 연도별 Fed 성명서 건수를 캘린더 회의 수 + 임시 회의 수와 대조한다.

**채점** (Python `anthropic` SDK, 구조화 출력)

```python
from pydantic import BaseModel, Field
import anthropic

class CBScore(BaseModel):
    growth_risk: int = Field(ge=0, le=100)        # 경기 둔화·고용 악화 우려
    tightening_risk: int = Field(ge=0, le=100)    # 인플레이션·긴축 압력
    uncertainty: int = Field(ge=0, le=100)        # 금융안정·불확실성 언급
    score: int = Field(ge=0, le=100)              # 주식시장 하방 위험 종합
    rationale: str                                # 근거 2~3문장

SYSTEM = """You score central bank policy statements for downside risk to equity markets,
especially Korean semiconductor stocks. Judge ONLY from the given text.
Do not use any knowledge of events after the statement date.
Rubric for `score`: 0-20 clearly supportive, 40-60 neutral, 80-100 clearly alarming.
Score each sub-field on the same 0-100 scale."""

client = anthropic.Anthropic()
resp = client.messages.parse(
    model="claude-opus-5-5",
    max_tokens=2000,
    system=SYSTEM,
    messages=[{"role": "user", "content": f"Institution: {inst}\n\n{text}"}],
    output_format=CBScore,
)
result = resp.parsed_output
```

- `messages.parse`·`output_format`·`parsed_output`은 SDK 소스에서 확인했다.
- 현재 모델은 `temperature`를 받지 않으므로 재현성은 **문서별 점수 캐시**로 보장한다.
- 같은 문서(기관 + 날짜 + 본문 해시 + 프롬프트 버전)는 다시 채점하지 않는다.
- `stop_reason == "refusal"`, `parsed_output is None`, `pydantic.ValidationError`는 결측으로 두고 직전 점수를 유지한다.
- 백필 비용은 문서 약 190건이라 몇 달러 수준이다.

**일 신호**

```
C = (Fed 최신 score + BOK 최신 score) / 200        # 반영 조건을 만족한 최신 문서, 0~1
```

- `C`는 루브릭 자체가 절대척도라서 백분위를 쓰지 않는다.

### 5.3 `D` 공시 이벤트 (OpenDART)

**요청**

```
GET https://opendart.fss.or.kr/api/list.json
  ?crtfc_key={DART_API_KEY}&corp_code=00126380
  &bgn_de={마지막 수집일}&end_de={T}&last_reprt_at=N&page_count=100&page_no={n}
```

- 삼성전자 `corp_code`는 `00126380`이다(실측 확인).
- `status` `000`은 정상, `013`은 데이터 없음(정상), 그 밖은 오류다.
- `total_page`까지 `page_no`를 올려 모두 받아 `dart_filings`에 쌓는다.
- 백필은 2015년부터 연 단위로 나눠 받는다.
- `report_nm`이 `[`로 시작하는 정정·첨부 공시(`[기재정정]`, `[첨부정정]` 등)는 심각도 0으로 둔다. 원본 공시와 그 날짜만 쓴다.
- 응답에는 접수 날짜 `rcept_dt`만 있고 시각이 없으므로 `rcept_dt < T`인 공시만 `T`에 반영한다.
- 이 규칙은 18시 이후 접수분이 하루 늦게 반영될 수 있지만 미래 정보는 쓰지 않는다.

**심각도 표** (`report_nm` 부분 문자열, 위에서부터 첫 일치, 가운뎃점은 `ㆍ` U+318D)

| 키워드 | 심각도 | 2016-12~2026-11 삼성전자 건수 |
|---|---|---|
| `부도발생`, `영업정지`, `회생절차`, `해산사유` | 1.0 | 0 |
| `횡령ㆍ배임혐의발생` | 0.8 | 1 |
| `조회공시요구(풍문또는보도)에대한답변` | 0.4 | 3 |
| `조회공시요구` | 0.7 | 1 |
| `횡령ㆍ배임사실확인` | 0.6 | 6 |
| `종속회사의주요경영사항` | 0.2 | 2 |
| `유상증자결정` | 0.6 | 0 |
| `소송등의제기` | 0.5 | 0 |
| `중대재해발생` | 0.4 | 0 |
| `풍문또는보도에대한해명` | 0.4 | 4 |
| `최대주주변경` | 0.3 | 1 |

- 표에 없는 공시(소유상황보고서, 잠정실적, 배당, 자기주식 등)는 0이다.
- 잠정실적은 방향을 제목으로 알 수 없어 넣지 않는다.

**일 신호**

```
age_i = rcept_dt_i 다음 거래일부터 T까지 거래일 수 (첫 반영일 0)
D     = min(1, Σ severity_i · 0.5^(age_i / 5))      # 반감기 5거래일, 0.5^(age/5) < 0.05인 항목은 제외
```

- `D`는 API 조회 창이 아니라 DB에 쌓인 전체 공시로 계산한다.
- 삼성전자는 하방 공시가 드물어 `D`는 대부분 0이다.

## 6. 헤지비율과 주문

### 6.1 헤지비율

```
f(R)   = clip((R − 0.5) / (0.9 − 0.5), 0, 1)
h_base = f(R_num)                               # 기존 방식
R_eff  = R_num + k · max(0, R_txt − R_num)      # k = 1.0
h      = f(R_eff)                               # 개선 방식
```

- 위험이 백분위 중앙(0.5) 이하면 헤지하지 않는다.
- 위험이 0.9 이상이면 100% 헤지한다.

### 6.2 계약 수와 리밸런싱

```
N        = 보유 매도 계약 수 (양수)
N_target = round(h · Q / 10)                    # 거래승수 10주
trade    = N_target − N                         # 양수면 추가 매도, 음수면 환매수
band     = max(1, round(0.1 · Q / 10))
```

- `|trade| < band`면 주문하지 않는다.
- `N_target == 0`이거나 `h == 1`이면 밴드를 무시하고 맞춘다.
- 주문은 NH `domestic_order`로 최유리지정가(`ord_tp_cd=4`)를 쓴다.
- `trade > 0`이면 매도(`trd_div=2`), `trade < 0`이면 매수(`trd_div=1`), 수량은 `|trade|`다.
- 체결은 `domestic/order-history`, 잔고는 `domestic/open-interest`로 확인한다.

### 6.3 월물과 롤오버

| 항목 | 규칙 |
|---|---|
| 상장 월물 | 분기월 4개 + 비분기월 2개 |
| 최종거래일 | 결제월 두 번째 목요일(휴일이면 앞당김), 15:20 종료 |
| 거래 대상 | 최종거래일까지 2거래일 넘게 남은 가장 가까운 월물 |
| 롤오버 | 최종거래일 2거래일 전 09:05에 기존 월물 `N` 환매수 + 다음 월물 `N_target` 매도(밴드 무시) |

- 종목코드와 최종거래일은 NH 종목 마스터 `국내_주식선물스프레드옵션.txt`에서 읽는다.
- 예: `A116C000`은 202612물, 최종거래일 2026-12-10이다.
- 거래시간은 08:45~15:45, 시가 단일가는 08:30~08:45다.

### 6.4 증거금

- 2026년 11월 정기조정에서 삼성전자 선물 증거금률은 25.20%로 바뀌었고, 위탁(개시)증거금률은 37.80%로 추정된다.
- 실제 값은 NH `domestic/product-detail`의 계약당 개시증거금으로 매일 확인한다.
- 주문 전에 `domestic/orderable-quantity`로 가능 수량을 확인하고, 부족하면 가능 수량까지만 매도한다.

## 7. 실패 처리

| 상황 | 처리 |
|---|---|
| KRX `T−1` 데이터 미제공(08:35까지) | 그날은 주문하지 않고 포지션 유지 |
| GDELT 실패 | 마지막 `G`를 최대 5거래일 유지, 그 뒤에는 `h = h_base` |
| 중앙은행 수집·채점 실패 | 직전 점수 유지 |
| DART 실패 | DB에 있는 공시로 `D` 계산(신규분만 누락) |
| FRED 실패 | 직전 값 유지 |
| 주문 가능 수량 부족 | 가능 수량까지만 주문하고 경고 기록 |

- 모든 결정에는 각 신호 값과 결측·대체 여부를 `flags`에 함께 기록한다.

## 8. 저장소 (SQLite 단일 파일)

| 테이블 | 키 | 주요 컬럼 |
|---|---|---|
| `market_daily` | `date` | `vkospi`, `spot_open`, `spot_close`, `dgs10_used`, `dgs10_date` |
| `futures_daily` | `date, fut_code` | `expiry`, `open`, `close` |
| `gdelt_hourly` | `ts_utc` | `tone`, `count`, `norm` |
| `dart_filings` | `rcept_no` | `rcept_dt`, `report_nm`, `flr_nm`, `rm`, `severity` |
| `cb_docs` | `inst, doc_date` | `url`, `text_hash`, `text` |
| `cb_scores` | `inst, doc_date, prompt_ver` | `model`, `score`, 세부 점수, `rationale` |
| `signals_daily` | `date` | `x1~x4`, `R_num`, `G`, `C`, `D`, `R_txt`, `h_base`, `h`, `N_target`, `flags` |
| `orders` | `date, seq` | `fut_code`, `side`, `qty`, `status`, `fill_price` |

- 원시 응답과 신호를 분리해 두므로 계산식을 바꿔도 다시 수집할 필요가 없다.

## 9. 모듈 구성과 설정

```
text_hedge/
  config.yaml
  collect/krx.py           # drvprod_dd_trd, stk_bydd_trd, eqsfu_stk_bydd_trd
  collect/fred.py          # DGS10 + 사용 규칙
  collect/gdelt.py         # 7일 요청, 백오프, I(T) 자르기
  collect/dart.py          # list.json 페이지 순회
  collect/central_bank.py  # Fed 목록·RSS·본문, BOK 연도 페이지·PDF
  score/cb_llm.py          # Claude 채점 + 캐시
  signals.py               # pct, R_num, G, C, D, R_txt, h
  execute/nh.py            # 계약 수, 주문, 롤오버
  backtest.py              # §10
  run_daily.py             # §3 일정의 단일 진입점
```

- 의존성은 `httpx`, `beautifulsoup4`, `pypdf`, `pandas`, `anthropic`, `pydantic`, `exchange_calendars`, `pyyaml`이다.
- `pykrx`는 쓰지 않는다. KRX 계정 비밀번호가 필요하고 VKOSPI 지수를 주지 않는다.

```yaml
shares_held: 1000            # Q
contract_multiplier: 10
pct_window: 252
gdelt_query: '"samsung electronics"'
gdelt_end_offset_hours: 1
gdelt_deadline: "08:35"
text_weights: {G: 0.7, C: 0.3}
dart_half_life_days: 5
hedge_map: {lo: 0.5, hi: 0.9}
k: 1.0
rebalance_band: 0.10
roll_days_before_expiry: 2
cb_model: claude-opus-5-5
cb_prompt_ver: v1
```

## 10. 백테스트와 검증

### 10.1 구간

| 항목 | 값 |
|---|---|
| 데이터 시작 | 2017-01-02 (GDELT 시작) |
| 평가 시작 | 2018-06-01 (252일 예열, 2018년 5월 액면분할 이후) |
| 파라미터 조정 구간 | 2018-06 ~ 2022-12 |
| 검증 구간 | 2023-01 ~ 2026-11 (조정 금지) |
| 초기 포지션 | `N = 0` |

- 2018년 액면분할(50:1) 이전 현물가는 지표 계산용으로만 50으로 나눈다.

### 10.2 일 손익

```
손익(T) = Q · (S_close(T) − S_close(T−1))
        − 10 · N_old · (F_open(T) − F_close(T−1))      # 같은 월물
        − 10 · N_new · (F_close(T) − F_open(T))        # 같은 월물
        − 비용
비용    = Σ |거래 계약| · (10 · F_open(T) · 0.0001 + 10 · 1틱)
```

- `F`는 각 월물 자기 가격(`TDD_CLSPRC`, `TDD_OPNPRC`)이다.
- 롤오버일에는 `N_old` 구간을 기존 월물, `N_new` 구간을 새 월물로 계산한다.
- 라이브의 09:05 최유리지정가와 백테스트 시가 체결의 차이는 1틱 슬리피지로 흡수한다.
- 최근월물은 `eqsfu_stk_bydd_trd`에서 `ISU_NM`에 `삼성전자`가 들어 있는 행 중 §6.3 규칙의 월물이다.

### 10.3 비교 대상

| 전략 | 헤지비율 |
|---|---|
| 무헤지 | 0 |
| 기존 방식 | `h_base` |
| 개선 방식 | `h` |
| 평균 맞춘 기존 방식 | `min(1, h_base · mean(h)/mean(h_base))` |
| 개선 − G / − C / − D | 해당 신호를 뺀 `R_txt` |

- "평균 맞춘 기존 방식"은 개선 효과가 헤지를 더 많이 해서 생긴 것인지, 타이밍이 좋아서 생긴 것인지 구분한다.

### 10.4 지표와 성공 기준

| 지표 | 목적 |
|---|---|
| 최대낙폭(MDD), 연 변동성, 일 CVaR 5% | 헤지 효과 |
| 연 수익률 | 헤지 비용 |
| 평균 헤지비율, 연 회전 계약 수 | 운용 부담 |
| 선제성: 일 −3% 이하 하락일 직전 1~5거래일의 평균 `h − h_base` | 텍스트가 가격보다 먼저 반응했는지 |

- 성공 기준: 검증 구간에서 개선 방식이 "평균 맞춘 기존 방식"보다 MDD와 CVaR가 낮고 선제성이 양수다.
- `C`는 LLM이 과거 결과를 알 수 있어 검증 구간도 오염될 수 있다.
- 그래서 백테스트 판정은 "개선 − C"로 하고, `C`의 효과는 라이브 운용 기간의 전진 검증으로만 판단한다.

## 11. 키 발급 직후 확인 목록

| 항목 | 확인 방법 | 예상 | 다를 때 |
|---|---|---|---|
| VKOSPI 행 이름 | `drvprod_dd_trd` 1회 호출 후 `IDX_NM` 목록 출력 | `코스피 200 변동성지수` (외부 코드 2곳 일치) | 출력된 이름을 설정에 지정 |
| KRX 인증·서비스 신청 | 3개 엔드포인트 각 1회 호출 | 200 | 401이면 마이페이지에서 서비스별 이용신청 |
| KRX 전일 데이터 제공 시각 | 거래일 08:05에 `T−1` 호출 | 데이터 있음(API 정의상 08시 이후) | 수집 시작을 늦추고 주문 시각도 같이 늦춤 |
| 삼성전자 선물 `ISU_NM` 형식 | `eqsfu_stk_bydd_trd` 1회 호출 후 `삼성전자` 포함 행 출력 | 월물별 행 존재 | 표기에 맞춰 월물 파서 수정 |
| `stk_bydd_trd` 수정주가 여부 | 2018년 4~5월 분할 전후 종가 비교 | 비수정 | §10.1처럼 50으로 나눔 |
| GDELT 정상 응답 | `timelinevolraw` 7일 1회 호출 | `date_resolution: hour` | 429면 다른 시간대에 재시도, 지속되면 GDELT 문의 |
| DART 장기간 조회 | `bgn_de=20150101`로 1회 호출 | 동작 가능 | 연 단위 분할(기본 설계) |
| 주식선물 결제방법·개시증거금 | NH `product-detail` | 현금결제, 선물가 × 10 × 약 37.8% | 조회값 사용 |

## 12. 출처

| 분야 | 출처 |
|---|---|
| OpenDART | https://opendart.fss.or.kr/guide/detail.do?apiGrpCd=DS001&apiId=2019001 |
| GDELT DOC API | https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/ , https://blog.gdeltproject.org/doc-2-0-updates-1-5-year-searching-and-updated-mobile-interface/ |
| GDELT 톤 정의 | http://data.gdeltproject.org/documentation/GDELT-Global_Knowledge_Graph_Codebook-V2.1.pdf |
| Fed | https://www.federalreserve.gov/feeds/press_monetary.xml , https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm |
| 한국은행 | https://www.bok.or.kr/portal/singl/crncyPolicyDrcMtg/listYear.do?mtgSe=A&menuNo=200755&pYear=2026 |
| KRX Open API | https://openapi.krx.co.kr/contents/OPP/INFO/service/OPPINFO004.cmd |
| 주식선물 명세 | https://global.krx.co.kr/contents/GLB/02/0201/0201040401/GLB0201040401.jsp |
| FRED | https://fred.stlouisfed.org/series/DGS10 |
| NH API | [docs/nh-api/README.md](../nh-api/README.md) |
