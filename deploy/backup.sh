#!/usr/bin/env bash
# DB 전체 덤프 + 업로드 파일 묶음을 BACKUP_DIR에 남기고 BACKUP_KEEP_DAYS일 지난 것은 지운다.
# cron (매일 03:10):  10 3 * * * /srv/goodpack/deploy/backup.sh >> /var/log/goodpack-backup.log 2>&1
# 복구: docs/운영 배포 (iwinv).md "복구"
set -euo pipefail
cd "$(dirname "$0")"
set -a; . ./.env; set +a
dir=${BACKUP_DIR:-/srv/goodpack-backup}
keep=${BACKUP_KEEP_DAYS:-14}
stamp=$(date +%Y%m%d_%H%M)
mkdir -p "$dir"

dc() { docker compose -f compose.prod.yaml "$@"; }
dc exec -T postgres pg_dump -U goodpack -d goodpack -Fc > "$dir/db_$stamp.dump.part"
mv "$dir/db_$stamp.dump.part" "$dir/db_$stamp.dump"
dc run --rm --no-deps -T --entrypoint tar worker -C /app/var -czf - files > "$dir/files_$stamp.tar.gz.part"
mv "$dir/files_$stamp.tar.gz.part" "$dir/files_$stamp.tar.gz"

find "$dir" -maxdepth 1 \( -name 'db_*.dump' -o -name 'files_*.tar.gz' -o -name '*.part' \) -mtime +"$keep" -delete
echo "$(date '+%F %T') 백업 완료: $(du -sh "$dir/db_$stamp.dump" "$dir/files_$stamp.tar.gz" | awk '{print $1}' | paste -sd' ')"
