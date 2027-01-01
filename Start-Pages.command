#!/bin/zsh
set -eu
cd "${0:A:h}"
set -a
source .env
source infra/pages/activate.zsh
set +a
[[ "$INAZINA_PG_DSN" == *"inazina_mac.juelencgvcznegbwkgng:"*"@aws-1-ap-northeast-2.pooler.supabase.com:"* ]] || { echo '먼저 Connect-Supabase.command를 실행하세요.'; exit 1; }
export INAZINA_PUBLISH_DOCUMENTS=0 PYTHONUNBUFFERED=1
for port in 4312 4313 14310 14311 14312; do
  if lsof -nP -iTCP:$port -sTCP:LISTEN >/dev/null; then
    echo "$port 포트가 사용 중입니다. start_all.command와 동시에 실행하지 마세요."
    exit 1
  fi
done
mkdir -p logs
umask 077
typeset -a services
services=()
cleanup() {
  for pid in $services; do kill -TERM "$pid" 2>/dev/null || true; done
}
trap cleanup EXIT
trap 'exit 0' INT TERM HUP
if [[ ! -f apps/api/dist/index.js ]] || [[ -n "$(find apps/api/src -newer apps/api/dist/index.js -print -quit)" ]]; then
  npm run build -w @inazina/api
fi
if [[ ! -f apps/id/dist/index.html ]] || [[ -n "$(find apps/id/src -newer apps/id/dist/index.html -print -quit)" ]]; then
  npm run build -w @inazina/id
fi
echo 'Mac API와 Supabase 연결 중…'
node apps/api/dist/index.js >logs/pages-api.log 2>&1 &
services+=($!)
node infra/pages/gateway.mjs >logs/pages-gateway.log 2>&1 &
services+=($!)
for n in {1..300}; do
  for pid in $services; do kill -0 "$pid" 2>/dev/null || { echo '시작 실패. logs/pages-*.log 확인'; exit 1; }; done
  if curl -fsS --max-time 3 http://127.0.0.1:4312/api/health 2>/dev/null | grep -q '"python":"connected"'; then
    echo '웹 API 연결 완료. Discord 봇을 시작합니다.'
    .venv/bin/python run.py >logs/pages-bot.log 2>&1 &
    services+=($!)
    echo 'https://winterliy.github.io/INAZINA/naru/'
    echo 'https://winterliy.github.io/INAZINA/console/'
    echo '이 창을 유지하세요. 종료는 Ctrl+C'
    wait
    exit 0
  fi
  sleep 1
done
echo '시작 시간 초과. logs/pages-api.log 확인'
exit 1
