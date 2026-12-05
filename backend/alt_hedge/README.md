# alt_hedge (7~8주차 삼성전자 대체지표 결합 동적 헤지)

기존 `backend/strategies/` 분봉 전략 프레임워크와 독립된 일별 동적 헤지 패키지다.
설계 기준 문서는 [docs/strategies/week07_samsung_dynamic_hedge.md](../../docs/strategies/week07_samsung_dynamic_hedge.md)다.
주문 실행은 범위에서 제외한다 (NH 주문 API를 호출하지 않는다).

## 패키지 구성

| 모듈 | 역할 | 실행 |
|---|---|---|
| `collect/market.py` | 삼성전자 현물 일봉 (FinanceDataReader) → `market_daily` | `python -m alt_hedge.collect.market` |
| `collect/futures.py` | 삼성전자 주식선물 월물·연결선물 일봉 (NH 조회) → `futures_daily` | `python -m alt_hedge.collect.futures` |
| `collect/nh.py` | NH선물 조회 API 클라이언트 (`backend/.env`의 키 사용) | - |
| `collect/fomc.py` | FOMC 성명서 수집·LM 채점 → `fomc_docs`, `fomc_lm_scores` | `python -m alt_hedge.collect.fomc` |
| `collect/lm_dict.py` | LM Master Dictionary 버전별 적재 → `lm_versions`, `lm_words` | `python -m alt_hedge.collect.lm_dict` |
| `collect/gdelt.py` | GDELT GKG 수집·일 지표 → `gdelt_gkg_hourly` | `python -m alt_hedge.collect.gdelt` |
| `signals.py` | h_mkt, h_gdelt, h_cb, h_alt, h 계산식 | - |
| `pipeline.py` | 거래일별 신호 계산 → `signals_daily` | `python -m alt_hedge.pipeline run --start --end` |
| `backtest` | 신호 기반 백테스트 | `python -m alt_hedge.backtest run [--start] [--end] [--price-source futures\|spot] [--out DIR]` |
| `jobs.py` | 거래일 T 일별 작업 단계 실행 → `job_runs` | `python -m alt_hedge.cli daily` |
| `cli.py` | 운영 명령 (bootstrap, backfill, coverage, status, daily) | `python -m alt_hedge.cli` |
| `deploy/` | PowerShell·셸 실행 래퍼, launchd·cron 예시 | 아래 "자동 실행 설치" |

## 설치와 테스트

모든 명령은 `backend/`에서 실행한다.

```bash
cd backend
PYTHONPATH=. uv run --with-requirements alt_hedge/requirements.txt pytest alt_hedge/tests -q
```

- 단위 테스트는 외부 API를 호출하지 않는다.
- 아래 명령의 `alt <명령>`은 `PYTHONPATH=. uv run --with-requirements alt_hedge/requirements.txt python -m alt_hedge.<명령>`을 줄여 쓴 것이다.
- 선물 수집은 환경변수 또는 `backend/.env`의 `NH_APP_KEY`, `NH_APP_SECRET`, `TRADING_ENV`를 쓴다. 별도 작업 폴더에서 기존 설정을 재사용하려면 로컬 YAML의 `nh_env_file`에 파일 경로를 지정한다.

## Git 스냅샷으로 시작

`backend/`에서 `alt cli bootstrap`을 실행한다. [시세·FOMC·LM SQLite](snapshots/alt_hedge_core_2026-12-05.sqlite)와 [GKG SQLite](snapshots/gdelt_gkg_2021-12_2026-11.sqlite)에서 2026-11-30까지 필요한 원천 데이터만 가져온다. 기존 행은 유지하며 신호·작업 이력·주문 행은 복사하지 않는다.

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
uv run --with-requirements alt_hedge/requirements.txt python -m alt_hedge.collect.gdelt metrics --source gkg --start 2026-11-24 --end 2026-11-30
uv run --with-requirements alt_hedge/requirements.txt python -m alt_hedge.cli coverage --gdelt-source gkg --start 2023-01-02 --end 2026-11-30 --summary-only
uv run --with-requirements alt_hedge/requirements.txt python -m alt_hedge.pipeline run --gdelt-source gkg --start 2023-01-02 --end 2026-11-30
uv run --with-requirements alt_hedge/requirements.txt python -m alt_hedge.backtest run
```

표본 기간에는 적재와 `metrics`만 실행한다. 전체 기간의 자료 가용성을 확인한 뒤 신호 계산과 백테스트를 실행한다. GKG는 `gdelt_gkg_hourly`에 저장되고 사용한 신호에 `gdelt_gkg` 플래그가 남는다. 거래일 구간에서 한 시간이라도 `norm`이 없으면 `gdelt_missing`을 기록한다. `norm`이 있는 시간대의 삼성전자 기사 0건은 `zero`로 처리한다.

## 장전 GKG 조회 설정

[Google Cloud ADC 설정](https://docs.cloud.google.com/bigquery/docs/authentication/getting-started)에 따라 운영 명령을 실행할 계정에서 `gcloud auth application-default login`으로 로그인한다. 그 계정은 조회 프로젝트에서 BigQuery 쿼리 작업을 생성할 권한이 필요하다. 프로젝트 ID는 실행 환경의 `GDELT_BIGQUERY_PROJECT` 또는 `gdelt_bigquery_project` 설정으로 지정한다.

`alt cli bootstrap`으로 원천 데이터를 넣는다. 스냅샷 종료 후 빠진 거래일은 `alt cli backfill --sources spot,fomc`와 `alt cli backfill --sources gdelt`에 각각 `--start`와 `--end`를 지정해 보충한다. 장전 신호는 직전 거래일 종가를 기준으로 계산한다. 선물 시세 확인은 NH 인증이 필요한 `prepare` 단계에서 실행한다.

```powershell
$env:PYTHONPATH = "."
$env:GDELT_BIGQUERY_PROJECT = "gdelt-hedge-test"
uv run --with-requirements alt_hedge/requirements.txt python -m alt_hedge.cli daily --phase morning
```

장전 작업은 백필에 사용한 SQL에 조회 범위를 바인딩한다. 쿼리당 기본 스캔 상한은 1 GiB이며, 미완료 또는 일시 오류는 15분 간격으로 최대 3회 시도한다. 장전에는 모든 시간봉의 `norm`과 마지막 시간봉의 15분 배치 4개를 확인한다. 08:00 KST 전에 받아 적재한 결과의 수집 시각, BigQuery 작업 ID, 시간봉 수를 `job_runs`에 남긴다. DOC 2.0 호환 수집이 필요한 경우 별도 설정에서 `gdelt_history_source: doc`을 지정한다.

## 일별 운영

| 시각 (KST) | 명령 | 단계 |
|---|---|---|
| 직전 거래일 18:00 | `alt cli daily --phase prepare --retry-failed` | spot, futures, fomc |
| 당일 07:00 | `alt cli daily --phase prepare --retry-failed` | 전날 실패한 단계 재시도 |
| 당일 07:00 | `alt cli daily --phase morning` | spot(미완료 시), fomc 재확인, gdelt, signals |

| 단계 | 하는 일 | 실패 시 |
|---|---|---|
| spot | 직전 거래일까지 현물 일봉 수집, T-1 종가 확인 | signals에 `spot_missing`, 신호 없음 |
| futures | 직전 거래일 월물·연결선물 일봉 수집 | 신호에 영향 없음 |
| fomc | 새 성명서 수집·`lm_version` 채점 | 이전 성명서로 h_cb 계산 |
| gdelt | `[E(T-1), E(T))`의 GKG를 조회하고 마지막 시간봉의 배치 4개를 확인, 08:00 KST 마감 | signals에 `gdelt_missing`, h_gdelt = 0 |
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

## 자동 실행 설치

설계 §5에 따라 OS 스케줄러가 명령을 실행한다.

Windows 작업 스케줄러에서 Google Cloud ADC를 발급한 같은 Windows 계정으로 장전 작업을 설정한다. 트리거는 월~금 07:00 KST로 지정한다. 명령은 아래 예시처럼 실제 경로와 프로젝트 ID를 지정한다. Python 환경에는 `alt_hedge/requirements.txt` 의존성이 설치되어 있어야 한다.

```powershell
powershell.exe -NoProfile -File "<저장소>\backend\alt_hedge\deploy\run_job.ps1" -Phase morning -Python "<가상환경>\Scripts\python.exe" -Project "<BigQuery 프로젝트 ID>"
```

선물 일봉도 갱신할 경우 별도 `-Phase prepare` 작업을 평일 18:00 KST에 설정한다. 휴장일은 거래일 캘린더로 처리한다. Windows에서 놓친 장전 작업을 장중에 자동으로 시작하는 옵션은 끈다.

| 파일 | 용도 |
|---|---|
| `deploy/run_job.sh` | `backend/`로 이동해 `uv run ... python -m alt_hedge.cli daily --phase <phase>` 실행 |
| `deploy/com.team07.althedge.prepare.plist` | 평일 18:00·07:00 prepare (`--retry-failed`) |
| `deploy/com.team07.althedge.morning.plist` | 평일 07:00 morning |
| `deploy/crontab.example` | 같은 일정의 crontab |

- launchd와 cron은 시스템 시간대로 동작하므로 시스템 시간대가 `Asia/Seoul`이어야 한다.
- 시간대가 다르면 plist·crontab의 시각을 KST로 환산하거나 `CRON_TZ=Asia/Seoul`을 지원하는 cron을 쓴다.
- 공휴일에는 작업이 실행되지만 `skipped`로 기록된다.
- launchd는 잠자기 중 놓친 실행을 깨어난 뒤 한 번 실행한다.
- 07:00의 prepare와 morning은 파일 잠금으로 차례로 실행되며, morning이 먼저 실행되면 spot을 직접 받는다.

macOS launchd 설치 (`REPO`는 저장소 절대 경로):

```bash
REPO="$(git rev-parse --show-toplevel)"
mkdir -p "$REPO/backend/alt_hedge/data/logs"
for job in prepare morning; do
  sed "s#__REPO_DIR__#$REPO#g" "$REPO/backend/alt_hedge/deploy/com.team07.althedge.$job.plist" \
    > ~/Library/LaunchAgents/com.team07.althedge.$job.plist
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.team07.althedge.$job.plist
done
launchctl print gui/$(id -u)/com.team07.althedge.morning | head -20
```

macOS launchd 제거:

```bash
for job in prepare morning; do
  launchctl bootout gui/$(id -u)/com.team07.althedge.$job
  rm ~/Library/LaunchAgents/com.team07.althedge.$job.plist
done
```

cron 설치는 `deploy/crontab.example`의 `__REPO_DIR__`를 바꿔 `crontab -e`에 붙여 넣는다.
cron 제거는 `crontab -e`에서 해당 세 줄을 지운다.

## 데이터 위치

| 경로 | 내용 |
|---|---|
| `data/alt_hedge.db` | SQLite 단일 파일 (`config.yaml`의 `db_path`) |
| `data/raw/` | FOMC HTML·GDELT JSON 원본 캐시 |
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
| `spot_missing` | 직전 거래일 종가 없음 | h, N_target NULL, 리밸런싱 없음 |
| `mkt_warmup` | EWMA·목표변동성 미확정 | h_mkt 없이 h = h_alt |
| `gdelt_missing` | GDELT 구간 미수집 | h_gdelt = 0 |
| `gdelt_zero` | 구간 기사 0건 | 계산은 그대로 진행 |
| `gdelt_na` | 상태 정상이나 h_gdelt NaN (백분위 이력 부족 등) | h_gdelt = 0 |
| `cb_score_missing` | 반영 대상 성명서에 `lm_version` 점수 없음 | h_cb = 0 |
| `band_hold` | 직전 적용 h와 차이가 `rebalance_band` 미만 | 직전 N_target 유지 |
