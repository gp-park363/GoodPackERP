#!/usr/bin/env bash
# 최신 main으로 다시 빌드하고 기동한다. 마이그레이션(migrate)이 끝나야 웹·워커가 뜬다.
#   ./deploy.sh            git pull 후 배포
#   ./deploy.sh --no-pull  지금 코드 그대로 배포
# 운영(STACK=prod)은 caddy까지, 테스트 서버(STACK=test)는 앱만 띄운다.
set -euo pipefail
cd "$(dirname "$0")"
[ -f .env ] || { echo "deploy/.env가 없어요 (.env.prod.example / .env.test.example 참고)"; exit 1; }
. ./lib.sh

if [ "${1:-}" != "--no-pull" ]; then
  git -C .. pull --ff-only
fi
echo "배포 ($STACK): $(git -C .. log -1 --format='%h %s')"

docker network inspect goodpack-edge >/dev/null 2>&1 || docker network create goodpack-edge >/dev/null
if [ "$STACK" = prod ]; then
  dc build
  dc up -d --wait --remove-orphans
else
  dc build erp-web
  dc up -d --wait --remove-orphans erp-web portal-web worker
fi
dc ps
docker image prune -f >/dev/null
