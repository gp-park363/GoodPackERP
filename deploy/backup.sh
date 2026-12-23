#!/usr/bin/env bash
# DB 전체 덤프 + 업로드 파일 묶음을 BACKUP_DIR에 남기고 BACKUP_KEEP_DAYS일 지난 것은 지운다.
# cron (매일 03:10):  10 3 * * * /srv/goodpack/deploy/backup.sh >> /var/log/goodpack-backup.log 2>&1
# 복구: docs/운영 배포 (iwinv).md "복구"
# 끝나면 시스템 현황 › 백업에 남긴다 (backup_log, 12/23). 실패해도 실패로 남긴다.
# 서버 밖 복사는 개발 PC에서 deploy/backup-pull.sh가 받아 가며 남긴다.
set -euo pipefail
cd "$(dirname "$0")"
. ./lib.sh
if [ "$STACK" != prod ]; then
  echo "테스트 서버는 백업하지 않아요. 데이터는 ./test-refresh.sh 로 운영 백업에서 다시 채워요."; exit 1
fi
dir=$(env_get BACKUP_DIR); dir=${dir:-/srv/goodpack-backup}
keep=$(env_get BACKUP_KEEP_DAYS); keep=${keep:-14}
stamp=$(date +%Y%m%d_%H%M)
mkdir -p "$dir"
trap './backup-record.sh backup "db_$stamp" 0 "" false "백업 실패 (서버 로그 /var/log/goodpack-backup.log)" || true' ERR

dc exec -T postgres pg_dump -U goodpack -d goodpack -Fc > "$dir/db_$stamp.dump.part"
mv "$dir/db_$stamp.dump.part" "$dir/db_$stamp.dump"
dc run --rm --no-deps -T --entrypoint tar worker -C /app/var -czf - files > "$dir/files_$stamp.tar.gz.part"
mv "$dir/files_$stamp.tar.gz.part" "$dir/files_$stamp.tar.gz"

find "$dir" -maxdepth 1 \( -name 'db_*.dump' -o -name 'files_*.tar.gz' -o -name '*.part' \) -mtime +"$keep" -delete
bytes=$(( $(stat -c %s "$dir/db_$stamp.dump") + $(stat -c %s "$dir/files_$stamp.tar.gz") ))
trap - ERR
./backup-record.sh backup "db_$stamp" "$bytes" || echo "백업 기록을 DB에 남기지 못했어요 (백업 파일은 있음)"
echo "$(date '+%F %T') 백업 완료: $(du -sh "$dir/db_$stamp.dump" "$dir/files_$stamp.tar.gz" | awk '{print $1}' | paste -sd' ')"
