#!/usr/bin/env bash
# 운영 서버의 백업을 개발 PC로 받아 온다 (12/23 결정: 서버 밖 백업은 일단 개발 로컬 PC).
# 서버가 통째로 망가져도 백업이 남게 하는 것이 목적이다. 받은 뒤 운영 DB에 'copy' 기록을 남긴다
# → 시스템 현황 › 백업 (72시간 넘게 없으면 주의, 운영 설정 system.copy_hours).
#
# 준비 (개발 PC, 한 번):
#   1) ssh 키로 서버에 비밀번호 없이 들어갈 수 있게 한다:  ssh-copy-id 계정@서버IP
#   2) deploy/.backup-pull.env 를 만든다 (git에 올리지 않음):
#        BACKUP_SSH=계정@서버IP          # 필수
#        BACKUP_REMOTE_DIR=/srv/goodpack-backup
#        BACKUP_REMOTE_DEPLOY=/srv/goodpack/deploy
#        BACKUP_LOCAL_DIR=$HOME/goodpack-backup
#        BACKUP_LOCAL_KEEP_DAYS=30
#        BACKUP_PLACE="개발 PC"          # 시스템 현황에 나오는 이름
#   3) 매일 돌린다. WSL이면 Windows 작업 스케줄러에서 PC를 켜는 시간대에:
#        wsl.exe -e bash -lc "/home/계정/GoodPackERP/deploy/backup-pull.sh >> ~/goodpack-backup/pull.log 2>&1"
#      (리눅스 PC면 crontab:  30 9 * * * /경로/deploy/backup-pull.sh >> ~/goodpack-backup/pull.log 2>&1)
#
# 서버 백업(03:10)이 끝난 뒤, 가장 최근 db_*.dump와 files_*.tar.gz 한 쌍만 받는다. 이미 받은 것은 건너뛴다.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
[ -f "$here/.backup-pull.env" ] || { echo "deploy/.backup-pull.env가 없어요 (이 파일 위 설명 참고)"; exit 1; }
get() { grep -E "^$1=" "$here/.backup-pull.env" | tail -1 | cut -d= -f2- | sed 's/^"//; s/"$//' || true; }
ssh_to=$(get BACKUP_SSH); [ -n "$ssh_to" ] || { echo "BACKUP_SSH를 넣어 주세요"; exit 1; }
rdir=$(get BACKUP_REMOTE_DIR); rdir=${rdir:-/srv/goodpack-backup}
rdeploy=$(get BACKUP_REMOTE_DEPLOY); rdeploy=${rdeploy:-/srv/goodpack/deploy}
ldir=$(get BACKUP_LOCAL_DIR); ldir=${ldir:-$HOME/goodpack-backup}; ldir=${ldir/#\$HOME/$HOME}
keep=$(get BACKUP_LOCAL_KEEP_DAYS); keep=${keep:-30}
place=$(get BACKUP_PLACE); place=${place:-개발 PC}
mkdir -p "$ldir"

db=$(ssh "$ssh_to" "ls -1t $rdir/db_*.dump 2>/dev/null | head -1")
[ -n "$db" ] || { echo "$(date '+%F %T') 서버에 백업이 없어요"; exit 1; }
stamp=$(basename "$db" .dump); stamp=${stamp#db_}
files="$rdir/files_$stamp.tar.gz"

fail() {
  ssh "$ssh_to" "cd $rdeploy && ./backup-record.sh copy db_$stamp 0 '$place' false '받아 오기 실패'" || true
  echo "$(date '+%F %T') 받아 오기 실패: $1"; exit 1
}
for f in "$db" "$files"; do
  # --partial: 끊기면 이어 받기. 받는 동안은 .part로 두었다가 끝나면 이름을 바꾼다
  name=$(basename "$f")
  [ -f "$ldir/$name" ] && continue
  rsync -t --partial "$ssh_to:$f" "$ldir/$name.part" || fail "$name"
  mv "$ldir/$name.part" "$ldir/$name"
done
# 받은 크기가 서버와 같은지 확인
for f in "$db" "$files"; do
  r=$(ssh "$ssh_to" "stat -c %s $f"); l=$(stat -c %s "$ldir/$(basename "$f")")
  [ "$r" = "$l" ] || fail "$(basename "$f") 크기 다름 ($l / $r)"
done
bytes=$(( $(stat -c %s "$ldir/db_$stamp.dump") + $(stat -c %s "$ldir/files_$stamp.tar.gz") ))
ssh "$ssh_to" "cd $rdeploy && ./backup-record.sh copy db_$stamp $bytes '$place'" \
  || echo "운영 DB에 기록을 남기지 못했어요 (파일은 받음)"
find "$ldir" -maxdepth 1 \( -name 'db_*.dump' -o -name 'files_*.tar.gz' \) -mtime +"$keep" -delete
echo "$(date '+%F %T') 받아 오기 완료: db_$stamp ($((bytes / 1024 / 1024))MB) → $ldir"
