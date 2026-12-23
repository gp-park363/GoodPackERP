#!/usr/bin/env bash
# 백업 기록을 운영 DB(backup_log)에 남긴다 → 시스템 현황 › 백업 (12/23)
#   ./backup-record.sh 종류 이름 바이트 [받아 둔 곳] [성공 true/false] [메모]
#   종류: backup(서버 백업, backup.sh가 부름) / copy(서버 밖 복사, 개발 PC의 backup-pull.sh가 ssh로 부름)
set -euo pipefail
cd "$(dirname "$0")"
. ./lib.sh
kind=$1; name=$2; bytes=${3:-0}; place=${4:-}; ok=${5:-true}; note=${6:-}
case "$kind" in backup|copy) ;; *) echo "종류는 backup 또는 copy"; exit 2;; esac
case "$ok" in true|false) ;; *) echo "성공 여부는 true 또는 false"; exit 2;; esac
[[ "$bytes" =~ ^[0-9]+$ ]] || { echo "바이트는 숫자"; exit 2; }
# 값은 psql 변수로 넘겨 따옴표 문제를 막는다 (:'이름' = 글자 값)
dc exec -T postgres psql -q -v ON_ERROR_STOP=1 -U goodpack -d goodpack \
  -v kind="$kind" -v name="$name" -v bytes="$bytes" -v place="$place" -v ok="$ok" -v note="$note" <<'SQL'
INSERT INTO backup_log (kind, name, bytes, place, ok, note)
VALUES (:'kind', :'name', :'bytes'::bigint, NULLIF(:'place', ''), :'ok'::boolean, NULLIF(:'note', ''));
SQL
