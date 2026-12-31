#!/usr/bin/env bash
# 테스트 서버의 데이터를 운영 최신 백업(DB + 업로드 파일)으로 바꾼다. 테스트 서버 checkout에서만:
#   /srv/goodpack-test/deploy/test-refresh.sh          # 확인 후 진행
#   /srv/goodpack-test/deploy/test-refresh.sh --yes
# 데모 데이터로 채우려면 대신: dc exec erp-web goodpackerp reset-demo --yes (기준정보 + 데모 고객 2곳 견적·발주서, 12/31)
set -euo pipefail
cd "$(dirname "$0")"
. ./lib.sh
if [ "$STACK" != test ] || [ "$(env_get GP_ENV)" != staging ]; then
  echo "테스트 서버(.env STACK=test, GP_ENV=staging)에서만 쓸 수 있어요."; exit 1
fi
src=$(env_get PROD_BACKUP_DIR); src=${src:-/srv/goodpack-backup}
db=$(ls -1t "$src"/db_*.dump 2>/dev/null | head -1 || true)
files=$(ls -1t "$src"/files_*.tar.gz 2>/dev/null | head -1 || true)
[ -n "$db" ] && [ -n "$files" ] || { echo "$src 에 운영 백업이 없어요. 운영에서 ./backup.sh 를 먼저."; exit 1; }

echo "테스트 서버 데이터를 지우고 이 백업으로 바꿔요:"
echo "  $db"; echo "  $files"
if [ "${1:-}" != "--yes" ]; then
  read -r -p "계속할까요? (yes) " ans; [ "$ans" = yes ] || { echo "그만둠"; exit 1; }
fi

dc up -d --wait postgres
dc stop erp-web portal-web worker
dc exec -T postgres dropdb -U goodpack --if-exists goodpack
dc exec -T postgres createdb -U goodpack goodpack
dc exec -T postgres pg_restore -U goodpack -d goodpack --no-owner < "$db"
dc run --rm --no-deps -T --entrypoint sh worker -c 'rm -rf /app/var/files/* && tar -xzf - -C /app/var' < "$files"
# 백업보다 테스트 코드가 새 버전이면 마이그레이션이 이어서 적용된다
dc up -d --wait --remove-orphans erp-web portal-web worker
echo "완료: 운영 $(basename "$db" .dump | sed 's/^db_//') 시점 데이터. 로그인 계정·비밀번호도 그때 운영과 같아요."
