#!/bin/bash
# alt_hedge 일별 작업 래퍼 (launchd·cron 공용).
# 사용: run_job.sh prepare|morning|all [daily 추가 옵션...]
# 예:   run_job.sh prepare --retry-failed
set -euo pipefail

PHASE="${1:?phase 필요: prepare|morning|all}"
shift

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"

# launchd·cron은 PATH가 짧으므로 uv 설치 위치를 더한다.
export PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"
export PYTHONPATH="${BACKEND_DIR}${PYTHONPATH:+:${PYTHONPATH}}"
export TZ="${TZ:-Asia/Seoul}"

cd "${BACKEND_DIR}"
exec uv run --with-requirements alt_hedge/requirements.txt \
  python -m alt_hedge.cli daily --phase "${PHASE}" "$@"
