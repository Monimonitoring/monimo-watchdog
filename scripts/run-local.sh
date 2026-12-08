#!/usr/bin/env bash
# 로컬에서 Watchdog 한 주기를 1분마다 부른다 (#33). 운영에서 EventBridge 가 Lambda 를 깨우는 일을 대신한다
#
#   ./scripts/run-local.sh          1분마다. Ctrl+C 로 멈춘다
#   ./scripts/run-local.sh --once   한 주기만
#
# 값은 .env 에서 읽는다 (ENV_FILE 로 바꿀 수 있다). Lambda 밖이라 Slack 머리말에 [TEST] 가 붙고 핑은 TEST_PING_URL 로 간다 (#29)
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
ENV_FILE=${ENV_FILE:-$ROOT/.env}
PYTHON=${PYTHON:-$ROOT/.venv/bin/python}
INTERVAL_SEC=60

case "${1:-}" in
  ""|--once) ;;
  *) echo "✗ 모르는 인자 $1 (쓸 수 있는 것 : 없음 · --once)"; exit 1 ;;
esac
[ -f "$ENV_FILE" ] || { echo "✗ $ENV_FILE 이 없다. cp .env.example .env 뒤 값을 채운다"; exit 1; }
[ -x "$PYTHON" ] || PYTHON=python3

set -a
. "$ENV_FILE"
set +a
# 이 값이 남아 있으면 운영으로 보고 [TEST] 없이 운영 핑 주소로 보낸다
unset AWS_LAMBDA_FUNCTION_NAME

cycle() {
  PYTHONPATH="$ROOT/src" "$PYTHON" -c '
from datetime import datetime
import state
from handler import Config, run
r = run(Config.from_env(), store=state.from_env())
result, self_check, sent = r["result"], r["self_check"], r["sent"]
print(f"{datetime.now():%H:%M:%S} result={result} self_check={self_check} sent={sent}", flush=True)
'
}

if [ "${1:-}" = --once ]; then
  cycle
  exit 0
fi

stop() {
  echo
  echo "멈췄다."
  # 핑이 끊기면 Healthchecks 가 몇 분 뒤 테스트 체크 DOWN 을 Slack 으로 보낸다
  [ -n "${TEST_PING_URL:-}" ] && echo "테스트 체크로 핑하고 있었다. Healthchecks 에서 그 체크를 Pause 하지 않으면 몇 분 뒤 DOWN 이 간다"
  exit 0
}
trap stop INT TERM

while true; do
  started=$(date +%s)
  cycle || echo "$(date +%H:%M:%S) 주기가 실패했다 (위 로그). 다음 주기는 그대로 돈다"
  left=$((INTERVAL_SEC - ($(date +%s) - started)))
  [ "$left" -gt 0 ] && sleep "$left"
done
