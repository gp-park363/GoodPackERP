#!/usr/bin/env bash
# 최신 main으로 다시 빌드하고 기동한다. 마이그레이션(migrate)이 끝나야 웹·워커가 뜬다.
#   ./deploy.sh            git pull 후 배포
#   ./deploy.sh --no-pull  지금 코드 그대로 배포
set -euo pipefail
cd "$(dirname "$0")"
[ -f .env ] || { echo "deploy/.env가 없어요 (.env.prod.example 참고)"; exit 1; }

if [ "${1:-}" != "--no-pull" ]; then
  git -C .. pull --ff-only
fi
echo "배포: $(git -C .. log -1 --format='%h %s')"

dc() { docker compose -f compose.prod.yaml "$@"; }
dc build
dc up -d --wait --remove-orphans
dc ps
docker image prune -f >/dev/null
