# 운영 배포 (iwinv 클라우드)

iwinv 서버 1대에 전체를 Docker Compose로 올린다 (개발 계획 3.1, 9.3). 파일은 `deploy/`에 있다.

```
인터넷 ──8443──▶ caddy ──▶ erp-web    (https://서버IP:8443, PC·모바일)
       ──443───▶       └─▶ portal-web (https://서버IP, 공개)
                worker ─┐
                        ├─▶ postgres (서버 밖에 안 열림)
                files 볼륨 (업로드 파일)
```

| 파일 | 하는 일 |
| --- | --- |
| `deploy/compose.prod.yaml` | 운영 구성: postgres, migrate, erp-web, portal-web, worker, caddy |
| `deploy/Caddyfile` | HTTPS 자동 발급·갱신, (선택) ERP 접근 IP 제한, 보안 헤더, 업로드 200MB |
| `deploy/.env.prod.example` | 서버의 `deploy/.env` 틀 (접속 주소, 허용 IP, 비밀값, 백업) |
| `deploy/deploy.sh` | `git pull` → 빌드 → 마이그레이션 → 기동 |
| `deploy/backup.sh` | DB 덤프 + 업로드 파일 묶음, 오래된 백업 정리 (운영만). 끝나면 시스템 현황에 기록 |
| `deploy/backup-record.sh` | 백업 기록을 운영 DB에 남김 (`backup.sh`·`backup-pull.sh`가 부름) |
| `deploy/backup-pull.sh` | **개발 PC에서** 운영 백업을 받아 옴 (서버 밖 백업, 5장) |
| `deploy/.env.test.example` | 테스트 서버의 `deploy/.env` 틀 (9장) |
| `deploy/test-refresh.sh` | 테스트 서버 데이터를 운영 최신 백업으로 바꾸기 (9장) |

앱은 `GP_ENV=prod`에서 개발용 값(기본 비밀키, 32자 미만 비밀키, http 쿠키, debug)이면 **뜨지 않는다**.

## 1. 먼저 정할 것

| 항목 | 내용 | 관련 |
| --- | --- | --- |
| 접속 주소 | 서버 고정 IP 하나. 포털 `https://IP`, ERP `https://IP:8443`. 도메인은 필요할 때 (아래) | T2 |
| ERP 외부 접속 | **허용** (모바일 사용, 12/16). 개발 계획 3.1의 "사내망/VPN만"을 바꾼 것. 아래 "ERP를 밖에 열 때" | 개발 계획 3.1 |
| 서버 사양 | 시작 권장: 2 vCPU · 4GB RAM · SSD 50GB 이상, Ubuntu 24.04 LTS. PDF 출력·동시 사용자가 늘면 4 vCPU · 8GB | 9.3 성능 |
| 파일 저장 | 지금은 서버 디스크(`files` 볼륨). 디자인 파일이 크면 블록 스토리지 추가 | T4 |
| 백업 보관처 | 서버 안 + 서버 밖 1곳. **12/23 결정: 서버 밖은 일단 개발 PC**, 손실 허용은 최대 하루치 | 9.3 백업 |

### ERP를 밖에 열 때

ERP는 단가·원가·고객 정보가 있어 포털보다 민감하다. 외부에 열면서 다음을 둔다.

- 로그인 실패 잠금: ERP도 5번 틀리면 15분 잠김 (운영 설정 `auth.erp_login_max_failures`·`auth.erp_login_lock_minutes`).
  잠긴 계정은 관리 → 사용자에서 바로 풀 수 있다.
- 세션: 8시간 쓰지 않으면, 또는 12시간이 지나면 다시 로그인 (`auth.erp_idle_minutes`·`auth.session_max_hours`).
- 계정마다 추측하기 어려운 비밀번호, 퇴사자 계정은 바로 사용 중지.
- 첫 로그인 때 비밀번호 변경 (12/21, ERP·포털): 관리 → 사용자에서 계정을 등록하거나 비밀번호를 바꿔 주면, 본인이 새 비밀번호로 바꿔야 업무 화면이 열린다.
  아직 안 바꾼 사람은 사용자 상세에 "비밀번호 변경 전"으로 보인다.
  - 이 기능을 처음 배포할 때 이미 있던 계정은 한 번도 로그인하지 않은 것만 적용된다. 쓰고 있는 계정도 바꾸게 하려면 관리 → 사용자에서 비밀번호를 새로 정해 준다.
  - 서버에서 `create-user` 명령으로 만든 계정에는 적용되지 않는다. 만든 뒤 내 정보에서 바꾼다.
- 비밀번호는 본인이 오른쪽 위 이름 → 내 정보(포털은 상단 내 정보)에서 바꾼다. 바꾸면 다른 기기의 로그인은 끊긴다. 현재 비밀번호를 여러 번 틀리면 로그인 실패와 똑같이 잠긴다.
- 다시 좁히고 싶으면 `.env`의 `ERP_ALLOW_IPS`에 회사 IP를 넣고 `up -d caddy` (모바일은 막힌다).
- 더 필요하면 (10장): 2단계 인증(OTP), 요청 수 제한, 접속 기록 감시.

### 도메인 없이 IP로 (HTTPS)

Let's Encrypt가 2026-01-15부터 IP 주소 인증서를 정식 발급한다. Caddy가 자동으로 받고 갱신하므로
브라우저 경고 없이 `https://IP`로 쓸 수 있다.

- IP 인증서는 유효 기간이 약 6일(160시간)이다. Caddy가 미리 갱신하므로 손댈 것은 없지만,
  **80·443 포트가 막히면 며칠 안에 인증서가 끝난다.** 방화벽에서 80을 닫지 않는다.
- 서버 IP가 바뀌면 `.env`의 주소와 회사·협력사에 알린 주소를 모두 바꿔야 한다. iwinv 공인 IP를 고정으로 받는다.
- 도메인으로 바꾸려면: 도메인 구입(.kr·.com 연 1~2만 원) → DNS A 레코드를 서버 IP로 →
  `.env`에 `ERP_SITE`·`PORTAL_SITE`를 넣고 `docker compose -f compose.prod.yaml up -d`.
  협력사에 주소를 알리기 전에 정하는 것이 좋다 (나중에 바꾸면 다시 알려야 한다).
- 단축 URL(링크 줄이기 서비스)은 접속 안내용으로만 쓴다. 단축 URL은 원래 주소로 넘겨 줄 뿐이라
  HTTPS·로그인과는 상관없고, 서비스가 없어지거나 가로채이면 협력사가 엉뚱한 곳으로 갈 수 있어
  포털 주소는 IP나 회사 도메인 그대로 알리는 것을 권한다.

## 2. 서버 준비 (처음 1번)

1. iwinv 콘솔에서 서버 생성 (Ubuntu 24.04), SSH 키 등록.
2. 공인 IP를 고정으로 받는다.
3. **iwinv 방화벽**: 인바운드 `22`(관리자 IP만), `80`·`443`(TCP, 전체), `443`(UDP, HTTP/3),
   `8443`(TCP·UDP, 전체 — ERP 모바일 사용), `9443`·`9444`(TCP, 테스트 서버를 쓸 때)만 연다. 5432·8000 등은 열지 않는다.
   **아웃바운드도 열어야 한다** — iwinv 방화벽은 기본이 인·아웃바운드 모두 차단이라, 안 열면 DNS부터 안 된다
   (`curl: (6) Could not resolve host`). 목적지는 전체, 포트만:
   `53`(UDP·TCP, DNS), `80`·`443`(TCP, Docker·apt·git·인증서 발급·바로채널), `123`(UDP, 시간 동기화),
   `22`(TCP, 저장소를 SSH 주소로 받을 때만). 추가 후 **적용**. 확인: `getent hosts get.docker.com`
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
vi .env                # SERVER_HOST(서버 공인 IP), 비밀값
```

> `.env`의 비밀값은 서버에만 둔다. 잃어버리면: `GP_SECRET_KEY`는 바꾸면 모두 다시 로그인하면 되지만,
> `POSTGRES_PASSWORD`는 DB를 만들 때 정해지므로 바꾸려면 DB 안에서도 바꿔야 한다. 안전한 곳(비밀번호 관리자)에 함께 보관.

## 3. 첫 배포

```bash
cd /srv/goodpack/deploy
./deploy.sh --no-pull
docker compose -f compose.prod.yaml exec erp-web goodpackerp create-user admin 관리자 --role sysadmin
```

- 처음 몇십 초는 인증서를 받는 중이다 (`logs caddy`에서 `certificate obtained` 확인).
- `https://IP:8443` ERP 로그인을 PC와 휴대폰(데이터 통신) 양쪽에서 확인.
- `https://IP` 포털 로그인 화면 확인.
- 운영에는 **데모 데이터를 넣지 않는다** (`seed-demo`, `reset-demo`는 운영에서 막혀 있다). 기준정보는 엑셀 일괄 등록으로 이관.
- 운영 설정 `company.*`(회사 정보)를 관리 › 운영 설정 화면에서 입력.

## 4. 업데이트

로컬에서 고친 코드는 GitHub를 거쳐 서버로 간다. 서버에서는 코드를 고치지 않는다.

```
로컬 커밋 → git push → (GitHub CI 통과 확인) → 테스트 서버 ./deploy.sh → 확인 → 운영 ./deploy.sh
```

```bash
# 1) 로컬
make check && git commit ... && git push   # check는 CI처럼 빈 DB에서 테스트한다
# 2) 테스트 서버에서 먼저 확인 → https://IP:9443
cd /srv/goodpack-test/deploy && ./deploy.sh
# 3) 운영
cd /srv/goodpack/deploy
./backup.sh          # 마이그레이션(DB 구조 변경)이 있으면
./deploy.sh
```

`deploy.sh`는 `main`을 받아 이미지를 다시 만들고, `migrate`가 성공해야 웹·워커가 새로 뜬다. 마이그레이션이 실패하면 이전 컨테이너가 계속 돈다 (`docker compose -f compose.prod.yaml logs migrate`로 확인). DB·업로드 파일은 그대로다.

| 바뀐 것 | 추가로 할 일 |
| --- | --- |
| 화면·기능 코드만 | 위 순서 그대로 |
| DB 구조 (`migrations/`) | 운영 배포 전에 **`./backup.sh`** |
| `deploy/Caddyfile` | 운영 폴더에서 `./deploy.sh`를 해야 반영 (테스트 서버 주소 9443·9444도 운영 caddy가 받는다) |
| 새 `.env` 값이 필요한 변경 | 두 폴더의 `.env`에 넣고 `./deploy.sh` |
| `.env`만 바꿀 때 | `docker compose -f compose.prod.yaml up -d` (`restart`로는 새 값이 안 들어간다) |

서버에서 `deploy/Caddyfile` 등을 직접 고쳤다면 먼저 `git -C .. checkout deploy/` 로 되돌린다 (안 그러면 pull이 멈춘다).
테스트 폴더를 특정 커밋에 고정해 두었다면 `git -C .. checkout main` 후 `./deploy.sh`.

### 되돌리기

```bash
cd /srv/goodpack
git log --oneline -5                 # 되돌아갈 커밋
git checkout <커밋>
cd deploy && ./deploy.sh --no-pull
git -C .. checkout main              # 고친 버전을 받을 때 다시 main으로
```

마이그레이션까지 적용된 뒤라면 코드만 되돌려서는 DB 구조와 안 맞을 수 있다. 배포 전에 만든 백업으로 복구한다 (6장).

## 5. 백업

```bash
crontab -e
10 3 * * * /srv/goodpack/deploy/backup.sh >> /srv/goodpack-backup/backup.log 2>&1
```

- 매일 03:10 `db_YYYYMMDD_HHMM.dump`(pg_dump 사용자 지정 형식) + `files_….tar.gz`, `BACKUP_KEEP_DAYS`(기본 14일) 지나면 지운다.
- 끝나면(실패해도) 운영 DB `backup_log`에 남겨 **시스템 관리 › 시스템 현황**에 보인다. 26시간 넘게 없으면 주의, 시스템 관리자에게 알림.
- 데이터 손실 허용은 **최대 하루치**(12/23 결정)라 WAL 보관(시점 복구)은 하지 않는다.

### 서버 밖 백업: 개발 PC로 받아 오기 (12/23 결정)

같은 서버에만 있으면 서버가 망가질 때 백업도 같이 잃는다. 개발 PC가 매일 서버에서 최신 백업 한 쌍을 받아 온다.

```bash
# 개발 PC (한 번)
ssh-copy-id 계정@서버IP                       # 비밀번호 없이 ssh
cat > ~/GoodPackERP/deploy/.backup-pull.env <<'X'
BACKUP_SSH=계정@서버IP
BACKUP_LOCAL_DIR=$HOME/goodpack-backup
BACKUP_PLACE="개발 PC"
X
~/GoodPackERP/deploy/backup-pull.sh            # 한 번 돌려 보기 → 시스템 현황 › 백업에 '서버 밖 복사'
```

- 매일 돌린다. WSL이면 Windows **작업 스케줄러**에 PC를 켜 두는 시간(예: 09:30)으로 `wsl.exe -e bash -lc "~/GoodPackERP/deploy/backup-pull.sh >> ~/goodpack-backup/pull.log 2>&1"`.
- 받은 크기가 서버와 같은지 확인하고, 이미 받은 날짜는 건너뛴다. 개발 PC에는 30일치(`BACKUP_LOCAL_KEEP_DAYS`)를 둔다.
- 72시간 넘게 받지 않으면 시스템 현황이 주의로 바뀌고 시스템 관리자에게 알림이 간다 (주말에 PC를 끄는 것을 감안, 운영 설정 `system.copy_hours`).
- 개발 PC 디스크도 고장 날 수 있다. 나중에 사내 NAS나 오브젝트 스토리지가 생기면 그쪽으로 옮긴다.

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
| 빌드 중 `apt-get ... exit code: 100` | 컨테이너 안 DNS 실패. iwinv 아웃바운드 **UDP** 53(TCP만 열면 안 됨)과 **적용** 확인. 확인: `docker run --rm python:3.15-slim getent hosts deb.debian.org` |
| 공인 IP로 https 응답 없음 (http는 308) | Caddy `default_sni`가 없을 때. IP 접속은 SNI가 없어 컨테이너 안에서 인증서를 못 찾는다. `.env`의 `SERVER_HOST` 확인 |
| 인증서 문제 | `logs caddy` — 80·443이 열려 있는지, (도메인이면) DNS가 서버를 가리키는지 |
| ERP 403 | `ERP_ALLOW_IPS`를 넣었다면 지금 접속 IP가 그 안에 있는지. 고친 뒤 `up -d caddy` |

로그는 서비스마다 20MB × 5개까지만 남는다. 처리하지 못한 오류는 **시스템 관리 › 오류 기록**에도 남고(입력 값 없이), 사용자 화면에는 오류 번호(E123)가 나온다. 사용자가 번호를 알려 주면 오류 기록에서 찾고, 같은 시각의 `logs erp-web`에서 자세한 내용을 본다.

### 자동 작업 감시 (12/23)

| 주소 | 쓰는 곳 | 실패 조건 |
| --- | --- | --- |
| `/healthz` | 컨테이너 상태 검사 | 웹·DB가 응답하지 않음 |
| `/healthz/jobs` | **서버 밖 감시** (UptimeRobot 등, 5분마다) | 워커 멈춤, 자동 작업 늦음·실패, 생산 확정 빠짐, 백업 없음, 디스크 부족 → **503** |

- 로그인 없이 열리므로 항목 이름만 돌려준다 (`{"status": "warn", "warn": ["worker"]}`).
- 서버 밖 감시는 `https://IP:8443/healthz/jobs`를 키워드 없이 상태 코드로 본다. 알림 받는 곳은 시스템 관리자(12/23 결정).
- ERP 안에서도 주의로 바뀌면 시스템 관리자에게 알림이 간다. 워커가 멈추면 워커는 알릴 수 없으므로 웹이 5분마다(누가 ERP를 쓰고 있을 때) 점검한다.

## 8. DB와 웹을 나눌지

**지금은 한 서버로 충분하다.** 사용자가 사내 수십 명 + 협력사 정도이고, DB는 이미 서버 밖에 열리지 않는다.
서버를 나누면 비용·관리 대상·네트워크 설정(사설망, DB 접속 제한)이 늘어나는 데 비해 얻는 것이 작다.
한 서버의 진짜 위험은 "서버가 망가지면 DB도 같이 잃는다"인데, 이것은 서버 분리보다
**서버 밖 백업**(5장)으로 막는 것이 싸고 확실하다.

나누는 시점:
- 응답이 느려지고 원인이 CPU·메모리 경합일 때 (`docker stats`로 확인) → 먼저 서버 사양을 올린다
- 웹을 2대 이상으로 늘려야 할 때 (이때는 업로드 파일도 공용 저장소로 옮겨야 한다, T4)
- 보안 점검·고객사 요구로 DB를 인터넷 연결 서버와 분리해야 할 때

나눌 때는 `postgres` 서비스만 다른 서버(또는 관리형 DB)로 옮기고 `GP_DATABASE_URL`만 바꾸면 된다.
앱 코드는 바꿀 것이 없다.

## 9. 테스트 서버

운영 서버 옆에 **데이터·로그인이 따로인 테스트 서버**를 둔다. 직원 입력 연습, 새 기능을 운영 전에 먼저 확인하는 데 쓴다.

```
https://IP:8443 운영 ERP     https://IP     운영 포털     /srv/goodpack       (STACK=prod, caddy 포함)
https://IP:9443 테스트 ERP   https://IP:9444 테스트 포털   /srv/goodpack-test  (STACK=test, 앱만)
```

- 같은 서버, 같은 `compose.prod.yaml`. 폴더(checkout)와 `.env`가 다르고, DB·업로드 파일 볼륨이 따로다.
  운영 caddy가 9443·9444를 테스트 앱으로 넘겨 준다 (공용 망 `goodpack-edge`).
- 테스트 서버 화면은 **주황 테두리 + "테스트 서버" 표시**가 나온다. 로그인 쿠키 이름도 달라서 운영·테스트를 같은 브라우저에서 함께 써도 서로 로그아웃되지 않는다.
- 운영 ERP 로그인 화면에 "테스트 서버로 →", 테스트 ERP에는 "운영 서버로 →" 링크 (`GP_OTHER_SERVER_URL`).
  협력사 포털에는 링크를 두지 않는다 (협력사에게 테스트 주소를 알리지 않으려고).
- 테스트 서버는 **파일을 올릴 수 없다** (디자인·판배열·사진·첨부, "운영 서버에서 해 주세요" 안내). 기준정보 **엑셀 일괄 등록만 예외**(연습용).
  운영과 같은 디스크를 쓰므로 테스트 파일이 쌓이지 않게. `test-refresh.sh`로 가져온 운영 파일은 내려받아 볼 수 있다.
- 테스트 서버는 **바로채널 알림을 보내지 않는다** (`GP_BAROCHANNEL_URL`에 값이 있으면 앱이 뜨지 않는다).
- 바로채널 바로가기(링크 로그인)는 알림과 따로다. `GP_BAROCHANNEL_WEB_URL`(바로채널 화면 주소)과 `GP_BAROCHANNEL_SSO_SECRET`(바로채널 `BARO_ERP_SSO_SECRET`과 같은 키)이 둘 다 있으면 ERP 사용자 메뉴·포털 위쪽에 「바로채널」이 보인다. 본인 계정으로 들어가기만 하므로 테스트 서버에서도 켤 수 있다. 서버 시각이 60초 넘게 어긋나면 거절되니 NTP를 켜 둔다 (`plan/old/sso_integration_guide.md`).
- 서버 자원: 테스트 서버는 웹 프로세스 1개씩이라 메모리 약 1GB를 더 쓴다. 4GB 서버에서 함께 돌릴 수 있지만
  느려지면 테스트 서버를 꺼 둔다 (`docker compose -f compose.prod.yaml stop`, 테스트 폴더에서).

### 처음 만들기

```bash
# 1) iwinv 방화벽 인바운드 9443·9444(TCP) 열기 → 적용
# 2) 운영: 새 코드 받기 + 링크 주소
cd /srv/goodpack/deploy
echo 'GP_OTHER_SERVER_URL=https://49.247.210.186:9443' >> .env
./deploy.sh                       # 공용 망을 만들고 caddy가 9443·9444도 받는다
# 3) 테스트 서버 폴더
git clone <저장소 주소> /srv/goodpack-test
cd /srv/goodpack-test/deploy
cp .env.test.example .env && chmod 600 .env
vi .env                           # IP 세 곳, GP_SECRET_KEY·POSTGRES_PASSWORD (운영과 다른 값)
./deploy.sh --no-pull
# 4) 데이터: 둘 중 하나
./test-refresh.sh                 # 운영 최신 백업으로 (계정·비밀번호도 운영과 같음)
docker compose -f compose.prod.yaml exec erp-web goodpackerp reset-demo --yes   # 데모 데이터
```

### 쓰는 법

| 하고 싶은 것 | 명령 (테스트 폴더 `deploy/`에서) |
| --- | --- |
| 운영 데이터로 다시 맞추기 | `./backup.sh`(운영 폴더) 후 `./test-refresh.sh` — 테스트에서 입력한 것은 지워진다 |
| 데모 데이터로 | `docker compose -f compose.prod.yaml exec erp-web goodpackerp reset-demo --yes` |
| 새 버전을 운영 전에 확인 | `./deploy.sh` (main 받기) → 확인 → 운영 폴더에서 `./deploy.sh` |
| 특정 버전으로 | `git -C .. checkout <커밋>` 후 `./deploy.sh --no-pull` |
| 끄기 / 켜기 | `docker compose -f compose.prod.yaml stop` / `./deploy.sh --no-pull` (꺼져 있으면 9443은 "꺼져 있어요") |

`backup.sh`는 테스트 폴더에서는 돌지 않는다 (테스트 데이터는 백업하지 않는다). `test-refresh.sh`는 운영 폴더에서는 돌지 않는다.

## 10. 아직 남은 것

- 요청 수 제한 (포털·ERP): Caddy 기본판에는 없다. 지금은 앱의 로그인 실패 잠금만. 필요하면 rate-limit 모듈을 넣은 Caddy 이미지로 (T3).
- ERP 2단계 인증(OTP 앱): ERP를 외부에 열었으므로 관리자·원가 권한 계정부터 검토.
- 서버 밖 감시 등록: `/healthz/jobs`를 UptimeRobot 등에 (7장).
- 바로채널 연동 값 (D4 결정 후 `.env`).
