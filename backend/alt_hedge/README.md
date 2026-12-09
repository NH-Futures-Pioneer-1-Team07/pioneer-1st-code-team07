# alt_hedge (삼성전자 동적 헤지)

일별 신호·데이터 수집 패키지다. 화면에서는 `backend/strategies/week07_samsung_dynamic_hedge`가 이 패키지의 저장 신호를 읽어 모의매매·백테스트 전략으로 실행한다.
설계 기준 문서는 [docs/strategies/week07_samsung_dynamic_hedge.md](../../docs/strategies/week07_samsung_dynamic_hedge.md)다.
장전 작업은 기본 이월 계약과 당일 추가 계약을 계산·저장한다. 시가 진입과 종가 청산은 백테스트 체결 모형이며 NH 주문 API에는 연결되어 있지 않다.

## 전략 h (기본 + 장중 추가)

- `h_base`는 2023~2024년 고정 목표변동성과 전일 EWMA(0.94)로 계산한 기본 목표비율이다. 0.10 밴드를 적용한 기본 계약 수 `N_base`를 다음 거래일로 이월한다.
- `h_news`는 전 거래일 대비 톤 급락 `-Δtone`의 직전 252거래일 백분위에 Q3(0.75) 게이트를 적용하고, 기사량 비중 백분위 `p_V`를 곱한 뉴스 경보다. FOMC LM의 `h_cb`는 참고 지표다.
- 반올림 전 뉴스 추가 목표비율은 `min(intraday_cap_ratio, max(0, h_news - h_base))`다. 실제 `N_intraday`는 밴드 적용 전 기본 신호와 기본·뉴스 중 큰 신호를 각각 계약 수로 반올림한 뒤 양의 차이로 구한다. 총 보유량의 20%와 남은 미헤지 수량이 상한이며 1계약부터 집행한다. 시가 매도와 종가 청산 양쪽에 편도 비용을 계산한다.
- `h_add`는 `N_intraday × 승수 ÷ 보유 주식 수`이고, `h`는 `(N_base + N_intraday) × 승수 ÷ 보유 주식 수`다. 기본 헤지 비교군의 ID는 `h_base_only`다.
- 기존 DB를 처음 열 때 신호 열 이름을 자동 이전한다. 저장된 장중 계약 수를 기준으로 `h_add`를 복원한다. 공식 백테스트 전에는 해당 기간의 현행 신호를 저장한다. 현행 `N_target`은 호환용 `N_base` 별칭이다.

## 전략 목록 연동

| 화면 | 동작 |
|---|---|
| 모의매매 | 5분봉 전략이다. 09:05 이후 첫 봉에서 그날 `signals_daily`의 `N_base`에 맞춰 선물 기본 계약을 조정하고 `N_intraday`를 매도한다. 15:20 이후 첫 봉에서 추가 계약만 환매수한다. NH 모의계좌에 실제 주문을 전송한다. 장전 신호가 없으면 판단을 건너뛴다. |
| 백테스트 | 분봉 시뮬레이션 대신 `alt_hedge.backtest`로 계산하고(`manifest.json`의 `backtest_engine: alt_hedge`) 결과를 다른 전략과 같은 `runs/` 기록 형식으로 남긴다. 순손익은 현물 보유 손익·선물 손익·비용의 합이고 `result.json`의 `comparison`에 무헤지·`h_base_only`를 함께 둔다. 슬리피지는 적용하지 않는다. |

- 백테스트 가능 기간은 현행 신호(계약 수 포함)와 현물 종가가 모두 저장된 구간이다. 신호가 비어 있으면 `alt pipeline run --start 2023-01-02 --end <어제>`로 먼저 저장한다.
- 모의 종목은 manifest의 월물 하나로 고정한다. 월물이 만기되면 `manifest.json`의 종목명·코드를 다음 월물로 바꾼다. 모의매매를 멈추면 기존 규칙대로 보유 계약을 모두 청산한다.

## 패키지 구성

| 모듈 | 역할 | 실행 |
|---|---|---|
| `collect/market.py` | 삼성전자 현물 일봉 (FinanceDataReader) → `market_daily` | `python -m alt_hedge.collect.market` |
| `collect/futures.py` | 삼성전자 주식선물 월물·연결선물 일봉 (NH 조회) → `futures_daily` | `python -m alt_hedge.collect.futures` |
| `collect/nh.py` | NH선물 조회 API 클라이언트 (`backend/.env`의 키 사용) | - |
| `collect/fomc.py` | FOMC 성명서 수집·LM 채점 → `fomc_docs`, `fomc_lm_scores` | `python -m alt_hedge.collect.fomc` |
| `collect/lm_dict.py` | LM Master Dictionary 버전별 적재 → `lm_versions`, `lm_words` | `python -m alt_hedge.collect.lm_dict` |
| `collect/gdelt.py` | GDELT GKG 수집·일 지표 → `gdelt_gkg_hourly` | `python -m alt_hedge.collect.gdelt` |
| `signals.py` | 기본 목표비율 `h_base`, 뉴스 경보 `h_news`, 참고용 `h_cb` 계산식 | - |
| `pipeline.py` | 거래일별 신호 계산 → `signals_daily` | `python -m alt_hedge.pipeline run --start --end` |
| `backtest` | 신호 기반 백테스트 | `python -m alt_hedge.backtest run [--start] [--end] [--price-source futures\|spot] [--out DIR]` |
| `jobs.py` | 거래일 T 일별 작업 단계 실행 → `job_runs` | `python -m alt_hedge.cli daily` |
| `cli.py` | 운영 명령 (bootstrap, backfill, coverage, status, daily) | `python -m alt_hedge.cli` |
| `scheduler.py` | 백엔드 서버 실행 중 일별 작업을 정해진 시각에 실행 | `uv run uvicorn app.main:create_app --factory` |
| `recovery.py` | 서버가 꺼져 있던 동안 빠진 원천 데이터·신호 복구 (서버 시작 시 자동) | `python -m alt_hedge.cli recover` |
| `dashboard.py` | 읽기 전용 조회 API(`/api/hedge`) | 백엔드 서버 |

## 설치와 테스트

모든 명령은 `backend/`에서 실행한다.

```bash
cd backend
PYTHONPATH=. uv run --with-requirements alt_hedge/requirements.txt pytest alt_hedge/tests tests -q
```

- 단위 테스트는 외부 API를 호출하지 않는다.
- 아래 명령의 `alt <명령>`은 `PYTHONPATH=. uv run --with-requirements alt_hedge/requirements.txt python -m alt_hedge.<명령>`을 줄여 쓴 것이다.
- 선물 수집은 환경변수 또는 `backend/.env`의 `NH_APP_KEY`, `NH_APP_SECRET`, `TRADING_ENV`를 쓴다. 별도 작업 폴더에서 기존 설정을 재사용하려면 로컬 YAML의 `nh_env_file`에 파일 경로를 지정한다.

## Git 스냅샷으로 시작

`backend/`에서 `alt cli bootstrap`을 실행한다. [원천 데이터 SQLite](snapshots/alt_hedge_inputs_2026-11-30.sqlite)에서 2026-11-30까지의 현물·선물·FOMC·LM_2020·GKG 시간봉을 가져온다. 기존 행은 유지한다.

스냅샷에는 원천 데이터만 둔다. 신호·작업 이력·주문은 로컬 DB에서 다시 계산하거나 기록한다.

1. `alt cli coverage --start 2023-01-02 --end 2026-11-30 --summary-only`로 입력 범위를 확인한다. 거래량이 0인 채움 봉은 선물 가격에서 제외한다. 해당 만기 실제 가격이 없으면 백테스트에서 현물 대용으로 처리한다.
2. 성과 검증을 실행할 때 `alt pipeline run --start 2023-01-02 --end 2026-11-30`으로 먼저 신호를 저장한 뒤 `alt backtest run`을 실행한다. 설정에 맞는 신호가 누락되면 백테스트 명령은 중단한다.

## 원천별 백필

| 순서 | 명령 | 비고 |
|---|---|---|
| 1 | `alt cli backfill --sources lm` | `data/lm/LoughranMcDonald_MasterDictionary_2020.csv`를 `config.yaml`의 `lm_version`으로 적재 (`--lm-file`로 경로 지정) |
| 2 | `alt cli backfill --sources fomc` | 성명서 수집 후 `lm_version`으로 채점 |
| 3 | `alt cli backfill --sources spot` | `spot_start`부터 오늘까지 |
| 4 | `alt cli backfill --sources futures` | 상장 월물과 연결선물(`CONT`) |
| 5 | `alt cli backfill --sources gdelt` | GKG 스냅샷을 준비한 뒤 필요한 기간을 `--start`·`--end`로 지정한다 |
| 6 | `alt pipeline run --start 2023-01-02 --end <어제>` | `signals_daily` 저장 |
| 7 | `alt backtest run` | 백테스트 결과 출력 |
| 8 | `alt cli coverage --start 2023-01-02 --end <오늘>` | 소스별 결측 확인 |

- `--start`·`--end`를 생략하면 소스별 config 시작일부터 오늘(KST)까지 받는다.
- GKG 백필은 `gdelt_gkg_hourly`에 해당 청크의 시간 격자가 있으면 건너뛴다. 원천 공백이 뒤늦게 복구되면 해당 구간을 다시 내려받아 `import-gkg`로 갱신한다.
- `--gdelt-max-chunks N`으로 한 번에 받을 청크 수를 제한한다.
- 한 소스가 실패해도 다음 소스를 진행하고 종료 코드 1을 반환한다.

## BigQuery GKG로 뉴스 백필

DOC API의 5년 시간봉 수집이 마감에 맞지 않아 백테스트 백필에 GKG를 사용한다. [gkg_hourly.sql](collect/gkg_hourly.sql)을 BigQuery Studio에 붙여 넣으면 `2026-11-23 07:00`부터 `2026-11-30 07:00 KST` 직전까지 168개 시간봉을 집계한다. `batches_present`는 중복 제거 후 남은 15분 배치 수이고, `translated_count`는 번역 기사 수다. `norm`이 비어 있는 시간은 원천 공백이다.

표본 확인 뒤 SQL 주석에 적힌 대로 `start_utc`와 첫 파티션 시작일을 바꾼다. 종료 컷오프는 `2026-11-30 07:00 KST`로 동일하다. 전체 쿼리의 예상 스캔량을 콘솔에서 확인한 뒤 실행하고, 결과를 **Save results → CSV (local file)**로 저장한다. UTC 시간순으로 정렬된 원본 CSV를 사용한다.

```powershell
$env:PYTHONPATH = "."
uv run --with-requirements alt_hedge/requirements.txt python -m alt_hedge.collect.gdelt import-gkg <CSV 경로>
uv run --with-requirements alt_hedge/requirements.txt python -m alt_hedge.collect.gdelt metrics --start 2026-11-24 --end 2026-11-30
uv run --with-requirements alt_hedge/requirements.txt python -m alt_hedge.cli coverage --start 2023-01-02 --end 2026-11-30 --summary-only
uv run --with-requirements alt_hedge/requirements.txt python -m alt_hedge.pipeline run --start 2023-01-02 --end 2026-11-30
uv run --with-requirements alt_hedge/requirements.txt python -m alt_hedge.backtest run
```

표본 기간에는 적재와 `metrics`만 실행한다. 전체 기간의 자료 가용성을 확인한 뒤 신호 계산과 백테스트를 실행한다. GKG는 `gdelt_gkg_hourly`에 저장되고 사용한 신호에 `gdelt_gkg` 플래그가 남는다. 거래일 구간에서 한 시간이라도 `norm`이 없으면 `gdelt_missing`을 기록한다. `norm`이 있는 시간대의 삼성전자 기사 0건은 `zero`로 처리한다.

## 장전 GKG 조회 설정

[Google Cloud ADC 설정](https://docs.cloud.google.com/bigquery/docs/authentication/getting-started)에 따라 운영 명령을 실행할 계정에서 `gcloud auth application-default login`으로 로그인한다. 그 계정은 조회 프로젝트에서 BigQuery 쿼리 작업을 생성할 권한이 필요하다. 프로젝트 ID는 실행 환경의 `GDELT_BIGQUERY_PROJECT` 또는 `gdelt_bigquery_project` 설정으로 지정한다.

`alt cli bootstrap`으로 원천 데이터를 넣는다. 스냅샷 종료 후 빠진 거래일은 `alt cli backfill --sources spot,fomc`와 `alt cli backfill --sources gdelt`에 각각 `--start`와 `--end`를 지정해 보충한다. 장전 신호는 직전 거래일 종가를 기준으로 계산한다. 선물 시세 확인은 NH 인증이 필요한 `prepare` 단계에서 실행한다.

수동 실행 예시는 다음과 같다. 평소에는 아래 "서버 스케줄러"가 실행한다.

```powershell
$env:PYTHONPATH = "."
$env:GDELT_BIGQUERY_PROJECT = "gdelt-hedge-test"
uv run --with-requirements alt_hedge/requirements.txt python -m alt_hedge.cli daily --phase morning
```

장전 작업은 백필에 사용한 SQL에 조회 범위를 바인딩한다. 쿼리당 기본 스캔 상한은 1 GiB이며, 미완료 또는 일시 오류는 15분 간격으로 최대 3회 시도한다. 장전에는 모든 시간봉의 `norm`과 마지막 시간봉의 15분 배치 4개를 확인한다. 08:00 KST 전에 받아 적재한 결과의 수집 시각, BigQuery 작업 ID, 시간봉 수를 `job_runs`에 남긴다.

## 일별 운영

서버 스케줄러가 아래 시각에 같은 작업을 실행한다. 표의 명령은 수동 실행할 때 쓴다.

| 시각 (KST) | 명령 | 단계 |
|---|---|---|
| 직전 거래일 18:00 | `alt cli daily --phase prepare --retry-failed` | spot, futures, fomc |
| 당일 07:00 | `alt cli daily --phase prepare --retry-failed` | 전날 실패한 단계 재시도 |
| 당일 07:00 | `alt cli daily --phase morning` | spot(미완료 시), fomc 재확인, gdelt, signals |

| 단계 | 하는 일 | 실패 시 |
|---|---|---|
| spot | 직전 거래일까지 현물 일봉 수집, T-1 종가 확인 | signals에 `spot_missing`, 신호 없음 |
| futures | 직전 거래일 월물·연결선물 일봉 수집 | 신호에 영향 없음 |
| fomc | 새 성명서 수집·`lm_version` 채점 | 이전 성명서로 참고용 h_cb 계산 |
| gdelt | `[E(T-1), E(T))`의 GKG를 조회하고 마지막 시간봉의 배치 4개를 확인, 08:00 KST 마감. 이어서 최근 `gdelt_catchup_days`(30)일의 빈 구간을 백필 | signals에 `gdelt_missing`, `h_news = 0` (백필 실패는 단계 결과에 영향 없음) |
| signals | `pipeline.run(T, T)` | - |

| 옵션 | 동작 |
|---|---|
| `--date T` | 거래일 지정 (생략 시 prepare는 08:00이 지나지 않은 첫 거래일, morning은 오늘) |
| `--phase` | `prepare`, `morning`, `all`(기본) |
| `--only STEP` | 그 단계만 실행 |
| `--retry-failed` | `ok`가 아닌 단계를 재시도하고, 장전 GKG 재수집 시 신호도 다시 계산 |
| `--force` | GDELT 08:00 마감을 적용하지 않는다 (사후 복구용, 그날 신호가 다시 계산된다) |

- 단계는 위 표 순서로 실행하고, 앞 단계가 실패해도 signals까지 실행한다.
- GKG 수집을 마감 내 완료했으면 같은 날 쿼리를 다시 실행하지 않는다. 마감이 지난 뒤 이미 계산된 장전 신호는 사후 복구를 명시한 경우에 갱신한다.
- T가 KRX 거래일이 아니면 단계를 `skipped`로 기록하고 종료 코드 0을 반환한다.
- 실패한 단계가 있으면 종료 코드 1, 잠금 대기 30분 초과면 2를 반환한다.
- 같은 DB의 작업은 `data/jobs.lock` 파일 잠금으로 한 번에 하나만 실행한다.
- 상태는 `alt cli status --date T`로 확인한다.
- 로그는 `data/logs/jobs-YYYYMMDD.log`(거래일 기준)와 stderr에 남는다.

## 서버 스케줄러

백엔드 서버(`backend/`에서 `uv run uvicorn app.main:create_app --factory`)를 실행하면 `scheduler.py`가 일별 작업을 실행한다. OS 스케줄러는 쓰지 않는다.

| 시각 (KST, 월~금) | 실행 | 서버가 정시를 놓쳤을 때 |
|---|---|---|
| 07:00 | `prepare --retry-failed` → `morning` | 08:00 전에 서버가 켜지면 바로 실행 |
| 18:00 | `prepare --retry-failed` | 당일 자정 전에 서버가 켜지면 바로 실행 |

- 서버가 시작하면 실행 범위 안의 작업을 먼저 실행한 뒤 복구(`recovery.py`)를 한 번 실행한다. 복구 중 07:00이 되면 복구가 끝난 직후 실행 범위 안에서 장전 작업을 실행한다.
- 장전 gdelt 단계도 당일 구간을 받은 뒤 최근 `gdelt_catchup_days`(30)일의 빈 GKG 시간봉을 채운다.

### 서버 시작 시 복구

최근 `recovery_max_days`(90)일 안에서 적용 가능한 신호(h 있음)가 없는 거래일을 찾아, 가장 이른 날부터 빠진 데이터를 받고 신호를 계산한다. 빠진 날이 없으면 외부 호출 없이 끝난다. 같은 내용을 `alt cli recover`로 직접 실행할 수 있다.

| 대상 | 범위 | 비고 |
|---|---|---|
| spot | 가장 이른 빠진 날 ~ 종가가 확정된 마지막 거래일 (당일은 16:00 KST 이후) | FinanceDataReader 기간 조회 |
| futures | 같은 범위에서 보유 월물 일봉이 없는 거래일 | NH 조회. 현물 대용 없이 선물 가격으로 채운다. NH가 돌려주지 않는 날은 결과에 `unavailable`로 남는다 |
| fomc | 마지막 성명서 이후 | 새 성명서 수집·채점 |
| gdelt | 가장 이른 빠진 날 30일 전 ~ 07:00 컷오프가 지난 마지막 거래일 | BigQuery 백필, 이미 있는 7일 구간은 건너뜀 |
| signals | 07:00 컷오프가 지난 마지막 거래일까지의 빠진 날 (`spot_missing` 보류 행 포함) | 과거는 날짜순 사후 계산(`recovery`). 오늘은 08:00 전이면 마감 규칙을 따라 그 전에 받은 GKG가 없을 때 `h_news = 0`이다. 08:00 이후 서버를 처음 열면 마감 없이 백필한 GKG로 `h_news`를 계산하고 `recovery late`로 남긴다 |

- 과거 날짜의 복구 신호는 수집을 마친 뒤의 데이터로 계산한 사후 값이다.
- 장전 작업이 오늘 행을 먼저 쓴 뒤 과거 공백을 채우면, 08:00 전일 때만 band_hold 기준을 맞추려 오늘 신호를 다시 계산한다. 08:00 이후에는 오늘 결정을 유지한다.
- 한 대상이 실패해도 다음 대상을 진행한다.
- 작업은 별도 스레드에서 실행하고 `data/jobs.lock`으로 CLI `daily`와 겹치지 않게 한다.
- 로그는 서버 콘솔과 `data/logs/jobs-YYYYMMDD.log`에 남는다.
- BigQuery 프로젝트 ID는 셸의 `GDELT_BIGQUERY_PROJECT` 또는 `backend/.env`의 `GDELT_BIGQUERY_PROJECT`로 지정한다.
- `backend/.env`에 `ALT_HEDGE_SCHEDULER=false`를 넣으면 스케줄러를 끈다.
- 서버를 시작하기 전에 `alt cli bootstrap`으로 원천 데이터를 넣어 둔다.

## API

백엔드 서버가 `app/api/hedge.py`로 대시보드용 API를 연다. 처음 접속할 때 `init_db`가 스키마를 준비하고 이전 스키마를 마이그레이션한다. 이후 요청마다 `config.yaml`의 `db_path`를 열어 읽고 닫는다. 결측 숫자는 `null`, 날짜는 `YYYY-MM-DD`(KST 거래일)다.

| 요청 | 내용 |
|---|---|
| `GET /api/hedge/overview` | `as_of`, 주요 설정(`params`), `signals_daily` 마지막 행(`latest`)과 직전 행(`previous`), `latest.date`에 보유할 월물(`contract`: `expiry`, `label`), 원천별 최신일(`freshness`: `spot`, `futures`, `fomc`, `gdelt`(UTC 시각), `signals`), 스케줄러(`scheduler`: `enabled`, `next_run`, `next_label`) |
| `GET /api/hedge/signals?start=&end=` | 거래일별 신호 `rows`(날짜 오름차순). `start`·`end`는 선택(YYYY-MM-DD, 형식이 틀리면 `400`) |
| `GET /api/hedge/fomc` | `reference_only: true`, `version`, `cap`, `half_life_days`와 성명서별 `rows`(날짜 내림차순). 기존 LM 점수와 `h_cb_peak`를 참고용으로 제공 |
| `GET /api/hedge/jobs?limit=` | `job_runs` 기록 `rows`. 거래일 내림차순, 같은 날은 spot·futures·fomc·gdelt·signals 순. `limit` 1~1000(기본 60) |
| `GET /api/hedge/backtest?price_source=` | `futures`(기본) 또는 `spot`. 전략 h의 ID는 `strategy`다. `params.strategy_version`은 신호 구성에 따라 `current`(현행), `legacy`(이전), `mixed`(혼합)을 반환한다. `daily`의 `n_base`·`n_intraday`는 기본·추가 계약이고 `n`은 종가 후 계약이다. `metrics`와 `signal_stats`에 장중 추가 체결일을 제공한다 |

신호 행(`latest`, `previous`, `rows`)은 `signals_daily` 열에 다음을 더한다.

| 필드 | 내용 |
|---|---|
| `spot_close` | 그 거래일 현물 종가 (아직 없으면 `null`) |
| `spot_close_prev` | 직전 KRX 거래일 현물 종가 (`h_base` 계산 기준) |
| `flags` | 쉼표 구분 문자열을 배열로 나눈 값 |
| `n_base`, `n_intraday` | 다음 날 이월할 계약 수와 당일 장중 추가 계약 수. 이전 버전의 저장 행은 두 값이 `null`이다 |
| `h_add` | 장중 추가 계약 수를 보유량 대비 비율로 환산한 값. 장중 계약 수가 없는 이전 버전의 저장 행은 `null`이다 |
| `binding` | 밴드·상한 적용 전 원신호 비교 결과(`h_base`, `h_news`, `tie`) |
| `gdelt` | 원본 집계 `cnt`, `nrm`, `tone`, `lvr`, `hours_present`, `status` 및 전 거래일 대비 톤 급락 `tone_drop` |

- 백테스트 기간은 `config.yaml`의 `backtest_start`~`backtest_end`이고 `periods`도 설정값 그대로다.
- `daily`의 `roll`·`proxy`는 전략(`strategy`) 행 기준이다.
- `signal_stats.h_news_gt_h_base_days`는 뉴스 경보가 기본 목표비율보다 높았던 날의 수다. 실제 장중 추가 체결일은 `intraday_trade_days`에서 확인한다.
- 백테스트 결과는 신호 행 수·마지막 날짜와 DB·WAL 파일 수정 시각이 같으면 서버 메모리에 보관한 결과를 다시 쓴다.

## 데이터 위치

| 경로 | 내용 |
|---|---|
| `data/alt_hedge.db` | SQLite 단일 파일 (`config.yaml`의 `db_path`) |
| `data/raw/` | FOMC HTML 원본 캐시 |
| `data/lm/` | LM Master Dictionary CSV |
| `data/logs/` | 일별 작업·launchd·cron 로그 |
| `data/jobs.lock` | 일별 작업 잠금 파일 |

- `data/`는 로컬 전용이며 커밋하지 않는다.

## 데이터 한계

| 항목 | 한계 |
|---|---|
| NH 선물 월물 | 만기 지난 월물은 0건을 돌려주므로 과거 월물 일봉이 없다 |
| 연결선물 `CONT` | 실제 값은 2022-01-03 ~ 2025-12-11 구간뿐이다 (이후는 거래량 0 채움 봉이라 저장하지 않음) |
| 2026년 근월물 | 2025-12-12 이후 근월물 구간은 NH 모의 환경에서 받을 수 없어 공백이다 |
| 현물 가격 | FinanceDataReader 원시 가격이며 수정주가가 아니다 |
| LM 사전 | SRAF 2020 Master Dictionary는 학술 연구용 무료이며 상업적 이용에는 별도 라이선스가 필요하다 |
| GDELT | GKG 시간봉 원천 공백, 마지막 배치 지연, 조회당 스캔 상한으로 장전 입력이 비는 날이 있다 |

## signals_daily flags

| flag | 의미 | 처리 |
|---|---|---|
| `spot_missing` | 직전 거래일 종가 없음 | 기본 리밸런싱 보류, 장중 추가 0 |
| `mkt_warmup` | EWMA·목표변동성 미확정 | 기본 계약 유지, 장중 추가 0 |
| `gdelt_missing` | GDELT 구간 미수집 | `h_news = 0` |
| `gdelt_zero` | 구간 기사 0건 | 계산은 그대로 진행 |
| `gdelt_na` | 상태 정상이나 `h_news`를 계산할 수 없음 (백분위 이력 부족 등) | `h_news = 0` |
| `cb_score_missing` | 반영 대상 성명서에 `lm_version` 점수 없음 | h_cb = 0 |
| `band_hold` | 마지막 적용 `h_base`와 차이가 `rebalance_band` 미만 | 기본 계약 유지. 당일 추가 수량은 별도로 계산 |
