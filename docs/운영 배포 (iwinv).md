# 운영 배포 (iwinv 클라우드)

iwinv 서버 1대에 전체를 Docker Compose로 올린다 (개발 계획 3.1, 9.3). 파일은 `deploy/`에 있다.

```
인터넷 ──443──▶ caddy ──▶ erp-web    (ERP_DOMAIN, 회사 IP만)
                      └─▶ portal-web (PORTAL_DOMAIN, 공개)
                worker ─┐
                        ├─▶ postgres (서버 밖에 안 열림)
                files 볼륨 (업로드 파일)
```

| 파일 | 하는 일 |
| --- | --- |
| `deploy/compose.prod.yaml` | 운영 구성: postgres, migrate, erp-web, portal-web, worker, caddy |
| `deploy/Caddyfile` | HTTPS 자동 발급·갱신, ERP 접근 IP 제한, 보안 헤더, 업로드 200MB |
| `deploy/.env.prod.example` | 서버의 `deploy/.env` 틀 (도메인, 허용 IP, 비밀값, 백업) |
| `deploy/deploy.sh` | `git pull` → 빌드 → 마이그레이션 → 기동 |
| `deploy/backup.sh` | DB 덤프 + 업로드 파일 묶음, 오래된 백업 정리 |

앱은 `GP_ENV=prod`에서 개발용 값(기본 비밀키, 32자 미만 비밀키, http 쿠키, debug)이면 **뜨지 않는다**.

## 1. 먼저 정할 것

| 항목 | 내용 | 관련 |
| --- | --- | --- |
| 도메인 2개 | 예: `erp.회사도메인`, `portal.회사도메인` | T2 |
| ERP 허용 IP | 회사 공인 IP (고정 IP인지 통신사 확인). 외근·재택이 있으면 VPN 출구 IP | 개발 계획 3.1 |
| 서버 사양 | 시작 권장: 2 vCPU · 4GB RAM · SSD 50GB 이상, Ubuntu 24.04 LTS. PDF 출력·동시 사용자가 늘면 4 vCPU · 8GB | 9.3 성능 |
| 파일 저장 | 지금은 서버 디스크(`files` 볼륨). 디자인 파일이 크면 블록 스토리지 추가 | T4 |
| 백업 보관처 | 서버 안 + 서버 밖 1곳 (iwinv 오브젝트 스토리지 또는 사내 NAS) | 9.3 백업 |

## 2. 서버 준비 (처음 1번)

1. iwinv 콘솔에서 서버 생성 (Ubuntu 24.04), SSH 키 등록.
2. **iwinv 방화벽**: 인바운드 `22`(관리자 IP만), `80`, `443`(TCP), `443`(UDP, HTTP/3)만 연다. 5432·8000 등은 열지 않는다.
3. DNS: 두 도메인의 A 레코드를 서버 공인 IP로. (인증서 발급 전에 연결돼 있어야 한다)
4. 서버에서:

```bash
sudo timedatectl set-timezone Asia/Seoul
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER   # 다시 로그인
sudo mkdir -p /srv/goodpack /srv/goodpack-backup && sudo chown $USER /srv/goodpack /srv/goodpack-backup
git clone <저장소 주소> /srv/goodpack   # 비공개 저장소면 배포 키(읽기 전용) 등록
cd /srv/goodpack/deploy
cp .env.prod.example .env && chmod 600 .env
openssl rand -hex 32   # → GP_SECRET_KEY
openssl rand -hex 24   # → POSTGRES_PASSWORD
vi .env                # 도메인, ERP_ALLOW_IPS, ACME_EMAIL, 비밀값
```

> `.env`의 비밀값은 서버에만 둔다. 잃어버리면: `GP_SECRET_KEY`는 바꾸면 모두 다시 로그인하면 되지만,
> `POSTGRES_PASSWORD`는 DB를 만들 때 정해지므로 바꾸려면 DB 안에서도 바꿔야 한다. 안전한 곳(비밀번호 관리자)에 함께 보관.

## 3. 첫 배포

```bash
cd /srv/goodpack/deploy
./deploy.sh --no-pull
docker compose -f compose.prod.yaml exec erp-web goodpackerp create-user admin 관리자 --role sysadmin
```

- `https://ERP_DOMAIN` (회사에서) 로그인 확인, 허용 IP 밖에서는 403인지 확인.
- `https://PORTAL_DOMAIN` 로그인 화면 확인.
- 운영에는 **데모 데이터를 넣지 않는다** (`seed-demo`, `reset-demo`는 운영에서 막혀 있다). 기준정보는 엑셀 일괄 등록으로 이관.
- 운영 설정 `company.*`(회사 정보)를 관리 화면에서 확인.

## 4. 업데이트

```bash
cd /srv/goodpack/deploy && ./deploy.sh
```

`main`을 받아 이미지를 다시 만들고, `migrate`가 성공해야 웹·워커가 새로 뜬다. 마이그레이션이 실패하면 이전 컨테이너가 계속 돈다 (`docker compose -f compose.prod.yaml logs migrate`로 확인).
**큰 마이그레이션 전에는 `./backup.sh`를 먼저 돌린다.**

## 5. 백업

```bash
crontab -e
10 3 * * * /srv/goodpack/deploy/backup.sh >> /srv/goodpack-backup/backup.log 2>&1
```

- 매일 03:10 `db_YYYYMMDD_HHMM.dump`(pg_dump 사용자 지정 형식) + `files_….tar.gz`, `BACKUP_KEEP_DAYS`(기본 14일) 지나면 지운다.
- **서버 밖 복사**: 같은 서버만으로는 서버 장애에 대비할 수 없다. `rclone`으로 iwinv 오브젝트 스토리지(S3 호환)나 사내 NAS로 매일 복사한다 (보관처 결정 후 추가).
- 개발 계획 9.3의 "WAL 보관(시점 복구)"은 아직 없다. 하루치 손실을 감당할 수 없으면 11~12주차에 추가 (pgBackRest 등).

## 6. 복구

```bash
cd /srv/goodpack/deploy
dc() { docker compose -f compose.prod.yaml "$@"; }
dc stop erp-web portal-web worker
# DB
dc exec -T postgres dropdb -U goodpack goodpack
dc exec -T postgres createdb -U goodpack goodpack
dc exec -T postgres pg_restore -U goodpack -d goodpack --no-owner < /srv/goodpack-backup/db_YYYYMMDD_HHMM.dump
# 파일
dc run --rm --no-deps -T --entrypoint sh worker -c 'rm -rf /app/var/files/* && tar -xzf - -C /app/var' < /srv/goodpack-backup/files_YYYYMMDD_HHMM.tar.gz
dc up -d --wait
```

복구 리허설을 Go-Live 전에 1번 해 본다 (9.3). 다른 서버에 올려 보는 것이 가장 확실하다.

## 7. 확인·문제 해결

| 하고 싶은 것 | 명령 (`deploy/`에서) |
| --- | --- |
| 상태 | `docker compose -f compose.prod.yaml ps` |
| 로그 | `docker compose -f compose.prod.yaml logs -f --tail=100 erp-web` |
| DB 접속 | `docker compose -f compose.prod.yaml exec postgres psql -U goodpack` |
| 재시작 | `docker compose -f compose.prod.yaml restart erp-web portal-web worker` |
| 인증서 문제 | `logs caddy` — DNS가 서버를 가리키는지, 80·443이 열려 있는지 |
| ERP 403 | 지금 회사 공인 IP가 `ERP_ALLOW_IPS`에 있는지. 고친 뒤 `up -d caddy` |

로그는 서비스마다 20MB × 5개까지만 남는다.

## 8. 아직 남은 것

- 포털 요청 수 제한: Caddy 기본판에는 없다. 지금은 앱의 로그인 실패 잠금만. 필요하면 rate-limit 모듈을 넣은 Caddy 이미지로 (T3).
- 서버 밖 백업 복사, WAL 보관 (5장).
- 오류 알림: 지금은 `docker logs`뿐. 헬스 체크(`/healthz`) 외부 감시(예: UptimeRobot)부터 붙인다.
- 바로채널 연동 값 (D4 결정 후 `.env`).
