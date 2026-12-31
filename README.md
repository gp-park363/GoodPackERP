# 좋은상자 ERP

내부 ERP와 협력사 포털. FastAPI + PostgreSQL + HTMX(서버 렌더링), 토스 스타일 디자인.
업무 흐름과 개발 현황은 [plan/ERP 전체 프로세스와 개발 현황.md](plan/ERP%20전체%20프로세스와%20개발%20현황.md)를 먼저 본다. 기술·구조의 자세한 내용은 [plan/old/ERP 개발 계획.md](plan/old/ERP%20개발%20계획.md)에 있다.

## 준비물

- [uv](https://docs.astral.sh/uv/) 0.13 이상 (Python 3.15는 uv가 설치한다)
- Docker + Docker Compose

## 처음 설정

```bash
make setup        # 의존성 설치, .env 생성, PostgreSQL 기동, 마이그레이션
make admin        # 로그인 계정(시스템 관리자) 만들기, 비밀번호 입력
```

협력사 포털 계정: `uv run goodpackerp create-user <아이디> <이름> --role partner_admin --partner-id <협력사 ID>`

데모 (12/31 새 데모, `domain/demo.py`): `uv run goodpackerp seed-demo` = 기준정보(seed-base) + 확정 단가 +
고객 2곳(데모 식품·데모 화장품)의 견적 6건을 단계별로(작성 중·칼선 의뢰, 제출, 실주, 확정 → 발주서 등록,
발주서 확정 → 할 일, 생산 확인 → Job). 이미 있으면 건너뛴다. 다시 넣기: `uv run goodpackerp reset-demo --yes`.
아래 12/17·12/26 설명은 옛 데모(고객 00105 …)이고, 지금은 시험만 그 데이터를 쓴다.

데모 제품 구성 (12/17, `domain/masterdata/catalog_demo.py`): 고객 3곳(데모 화장품·식품·전자),
원지·원단·원지+원단·싸바리 제품, 판 구성 3가지(제품 1 + 패딩 2, 제품 2, 두 제품 각 2)를 2개 이상씩,
코팅·후가공 있음·없음을 섞었다. 목형·박·수지판은 판 구성 칸에 연결(2판이 1판 목형을 같이 씀),
형압판·수지판은 외주처에 사급 중. 설비는 인쇄기 PR000001·PR000002(관리번호 PR-01·02)와 CTP·톰슨·접착기, 설비 ID는 모두 구분 + 일련 6.

12/26 반영 (`masterdata/demo.py`·`catalog_demo.py`의 기준정보, `progress/recent_demo.py`는 전체 흐름 뒤):
골유형은 2자리 코드(FE·FB), 제품 4개에 포장단위(박스당·파렛트당)·기준 파렛트,
구성품 포장 방식(패딩 = 조립 공정 투입, 봉인 스티커 = 별도 포장), 판·제품 비고(기본 + 공정 비고)를
수주보다 먼저 적어 데모 수주로 복사, 생산 확정한 소스 단상자 수주(DEMO-PG-F2)는 수주 비고를 이 수주에서만
고침, 게시판 글 3건(수주·품목·판에 붙인 공유·문의·기타), 생산에 쓰인 칼라합지박스의 리비전 1
(`F001050002301`, 높이 125·바코드 위치, 리비전 이력 탭), 작성 중인 이어폰 케이스 견적의 준비비에 샘플비
(준비비 항목 골라 더하기). 개발 DB 다시 넣기: `uv run goodpackerp reset-demo --yes`.
기준정보만 (12/31, box_cals 단가): `uv run goodpackerp seed-base` (있는 것은 그대로),
모두 비우고 넣기: `uv run goodpackerp reset-base --yes`.

## 개발 서버

| 명령 | 내용 | 주소 |
| --- | --- | --- |
| `make erp` | 내부 ERP (자동 재시작) | http://127.0.0.1:8100 |
| `make portal` | 협력사 포털 | http://127.0.0.1:8200 |
| `make worker` | 작업 큐 워커 (procrastinate) | – |
| `make demo` | 시연 환경 전체를 컨테이너로 기동 | 8100 / 8200 |

PostgreSQL은 `localhost:5435`(사용자·비밀번호·DB 모두 `goodpack`, 테스트 DB `goodpack_test`).

## 검사·테스트

```bash
make check        # ruff, pyright, 빈 DB에서 pytest (CI와 같음, 푸시 전)
make test         # pytest만, 기존 테스트 DB로 (빠름, 개발 중)
make test-clean   # pytest만, 빈 DB를 새로 만들어서
make e2e          # Playwright E2E (make erp 실행 중일 때)
make revision m="품목 테이블 추가"   # 모델 변경 → 마이그레이션 생성
make migrate      # 개발 DB와 테스트 DB에 적용
```

- `tests/unit`: DB 없이 도는 테스트 (`calc/` 기댓값 테스트 포함)
- `tests/service`: PostgreSQL이 필요한 테스트 (`@pytest.mark.db`), 테스트마다 롤백
- `tests/integration`: 설계서 23.2 통합 시나리오 끝-끝 테스트 (`builder.py`로 시나리오별 제품·판 구성·수주를 만든다). 결과표는 `docs/통합테스트_1차_결과.md`
- `tests/e2e`: Playwright (`@pytest.mark.e2e`, 기본 실행에서 제외)

## 운영 배포

iwinv 서버 1대에 `deploy/compose.prod.yaml`(Caddy HTTPS + ERP·포털·워커·PostgreSQL)로 올린다.
서버 준비·첫 배포·업데이트(`deploy/deploy.sh`)·백업(`deploy/backup.sh`)·복구는
[docs/운영 배포 (iwinv).md](docs/운영%20배포%20(iwinv).md). `GP_ENV=prod`는 개발용 비밀키·http 쿠키·debug로는 뜨지 않는다.

## 구조 (개발 계획 3.2)

```
src/app/
  core/        설정·DB 세션·공통 컬럼, 채번, 운영 규칙값, 감사 로그, 단위, 파일, 알림
  core/auth/   사용자·역할·권한 코드·세션·로그인
  domain/      모듈별 패키지: models.py / schemas.py / service.py / rules.py
  calc/        순수 계산 함수 (DB 모름, Decimal만): loss(로스 역산), layout(판 구성 면적·배부 비율),
               job(투입 시트·판 수·예상 생산), allocation(공동원가 배부)
  web/erp/     FastAPI 앱 ① 내부 ERP
  web/portal/  FastAPI 앱 ② 협력사 포털 (내부 라우터 미등록)
  web/shared/  공통 템플릿·컴포넌트 매크로·HTMX 헬퍼
  static/      css(tokens/components/layouts), js(htmx·alpine·sortable), fonts(Pretendard)
  worker.py    작업 큐 작업 정의
migrations/    Alembic (모델은 app/core/models.py에서 모아 등록)
```

- 의존 방향: `web → domain(service) → calc / core`
- 화면은 `web/shared/templating.render()`로 렌더링한다. `HX-Request` 요청이면 지정한 block만 돌려주고, `toast="..."`를 주면 `HX-Trigger`로 토스트를 띄운다.
- 알림은 `core/notify.notify()`로 쌓으면 받는 사람 화면(ERP·포털 `/notifications`, `web/shared/notice_routes.py`)에 보인다. 바로채널은 `GP_BAROCHANNEL_URL`이 있을 때만 쌓는다.
- 라우터의 DB 세션은 `web/shared/deps.DB`를 쓴다 (응답 전에 커밋).
- 프런트 라이브러리·폰트는 저장소에 들어 있다. 버전을 올릴 때만 `scripts/fetch_static.sh`를 실행한다.

## 인증·권한 (개발 계획 5장)

- 모든 화면은 기본으로 로그인이 필요하다. 예외는 `web/shared/auth.PUBLIC_PATHS`.
- 세션은 서버(PostgreSQL `user_session`)에 두고 쿠키에는 토큰만 둔다. 내부 ERP와 포털은 쿠키·세션이 따로다.
- 상태를 바꾸는 요청은 `X-CSRF-Token` 헤더가 필요하다. `<body hx-headers>`가 HTMX 요청에 자동으로 붙인다.
- 권한 검사: 라우터 `Depends(require(권한코드))`, 템플릿 `{% if can(request, "data.price") %}`.
- 권한 코드는 `core/auth/permissions.py`에서 모듈마다 정의하고, 역할에 주는 것은 DB `role_permission`(패턴 `sales.*`, `*` 가능).
- 포털 라우터는 `Depends(partner_context)`로 받은 `PartnerContext`를 서비스 함수에 넘겨 협력사 범위를 강제한다.
- 로그인 실패 잠금은 내부 ERP와 포털 모두 적용한다 (횟수·시간은 운영 설정에서 따로). 요청 수 제한은 아직 없다 (T3).
- 내 정보 `/me` (`web/shared/me_routes.py`, 두 앱 공용): 권한 없이 로그인만 하면 본인 휴대폰·이메일·비밀번호를 바꾼다. 비밀번호를 바꾸면 지금 세션만 남긴다.
- 첫 로그인 비밀번호 변경: `app_user.must_change_password`가 켜진 계정은 `AuthMiddleware`가 `PASSWORD_CHANGE_PATHS` 밖의 요청을 `/me`로 보낸다. 관리 화면의 계정 등록·비밀번호 변경이 켜고(자기 것은 제외), 본인이 바꾸면 꺼진다. `create-user` 명령은 켜지 않는다.

## 기준정보 (M1)

- 화면: `/masterdata` (품목·판 구성은 전용 화면, 나머지는 공통 화면), 엑셀 일괄 등록 `/masterdata/import`.
- 공통 화면은 `web/erp/masters/specs.py`의 필드 정의 하나로 목록·등록·수정·엑셀 양식·검증이 같이 만들어진다. 칸을 더하거나 이름을 바꿀 때는 이 파일만 고친다.
- 규칙(코드에 필요한 칸, 필수 칸, 코드 고정 칸, BOM 자재 구분)은 `domain/masterdata/rules.py`의 표, 처리 순서·검증은 `domain/masterdata/service.py`.
- 품목: 등록 → '미완'(필수 칸 빈 칸, J4) → 확인(J45). 코드에 들어가는 칸은 고칠 수 없고 리비전(BOM·라우팅 복사)으로 올린다. 같은 고객·구조·치수가 있으면 경고(J47). 미리 매긴 코드는 형식 확인 후 그대로 쓰고 다음 일련을 올려 둔다(J26).
- 판 구성: 작성 → 생산 확인 요청 → 확정 / 반려, 확정 뒤 수정은 새 버전. 면적·사용률·배부 비율은 `calc/layout.py`로 계산.
- 엑셀 일괄 등록은 올리면 먼저 검증만 하고(저장 안 함), 오류가 하나도 없을 때만 전부 등록한다. 오류 목록은 엑셀로 내려받는다.

## 견적·디자인·수주 (M2)

- 화면: 견적 `/sales/quotes`, 디자인 `/sales/designs`, 수주 `/sales/orders`. 데모는 `uv run goodpackerp seed-demo` (기준정보가 이미 있으면 견적·디자인·수주만 넣는다).
- 견적 산출은 `calc/quote.py` (설계서 13.2, DB 없음). 서비스(`domain/sales/service.py`)가 품목·판 구성·라우팅·공정단가표·자재 단가에서 입력을 채우고 수량 구간별로 저장한다. 세트(박스 + 속지 같은 판)는 배부 비율에 속지 몫을 합친다.
- 디자인(PP01): 접수 → 작업 중 → 시안 발송 → 수정 요청 / 컨펌 완료 → 확정. 컨펌은 일시·고객 담당자·컨펌한 시안 파일로 고정한다. 컨펌 뒤 인쇄 내용을 바꾸면 새 버전(D02…)이고, 확정 수주 라인은 보류됐다가 재컨펌되면 새 버전으로 바뀐다 (7.8).
- 수주: 견적 원클릭 전환, 박스를 넣으면 BOM 종속 속지 자동 추가. 확정 검증 7가지(7.3)와 판 구성 탭(Job별 투입 시트·예상 생산·준비 작업)은 `check_order()` 하나가 만든다.
- Job·준비 작업·발주서 저장은 M3가 `ORDER_CONFIRMED_HOOKS`에 등록해 이어 받는다.

- 견적 자재비 = 시트 수 × (원지 단가 + 합지 원단 단가) × 배부 비율. 원단도 원지처럼 면적으로 나눈다 (M6에서 추가, 그전에 만든 견적 줄은 원단 단가 0으로 둔다).

## Job·구매·발주·공급사 포털 (M3)

- 수주 확정 → `domain/production/service.create_jobs` (훅): Job·Job 상세·확정 라우팅(Split 전)·준비 작업(PP02~05) → `domain/material/service.plan_materials`: 소요량(시트·판재·일반·부속·구성품) → 가용 재고 충당 → 공급사별 발주서 초안.
- 화면: Job `/production/jobs`, 발주 `/purchase/orders` (확인할 것: 발주 전·회신 기한 초과·조정/거절), 입고 `/purchase/receiving` (자재 Lot 생성). 수주 '판 구성' 탭과 '확인할 일'에도 이어진다.
- 공급사 포털 `/po`: 열람 = 수신, 수락(분할 납품 일정 확약)·조정 요청·거절·일정 변경(사유 필수)·출하 통지. 모든 조회는 로그인한 협력사 범위로 강제한다 (다른 협력사 발주는 404). 전화·메일 회신은 ERP 발주 화면에서 대리 입력하고 '대리'로 남는다.
- 편성 가능일 = 시트 자재 누적 확약이 투입 시트에 닿는 날 + 준비 여유, 예상 완료일 = + 인쇄 이후 리드타임. 예상 완료 > 납기면 수주·Job에 '납기 위험'이 뜨고 구매 담당에게 알림이 간다.
- 데모: `uv run goodpackerp seed-demo`가 수주를 확정(이미 확정된 수주는 Job만 만듦)하고 발주를 보낸다. 포털 시험 사용자는 `uv run goodpackerp create-user <로그인> <이름> --partner V0004 --role partner_reply --role partner_ship`, 포털은 `uv run goodpackerp portal` (8200).
- 보완 단계로 미룬 것: 바코드 라벨, 부자재 안전재고 보충·실사, 판배열 파일 관리(PP02 재사용 판단), 구성품 별도 Job.

## 인쇄 계획·소부·작업지시 (M4)

- 작업지시: Job 생성 때 확정 라우팅(Split 전) 줄마다 `<Job 번호>-010`… (`domain/production/planning.py`). 일정은 없고 착수 조건(11.4)을 화면에 보여 준다.
- 인쇄 계획 보드 `/production/plan`: OP01 작업지시를 인쇄기 × 일자 칸으로 끌어 놓아 편성(칸 안 위치 = 순번), '확정'은 확정 범위(기본 당일 + 다음 날)만. 판배열(PP02) 미완료·보류 Job은 편성할 수 없고, 자재 상태는 신호등(회신 대기·확약·입고·확약일 지남)과 경고로 보인다. 예정 시작은 작업 시작 시각 + 앞 순번 예상 작업 시간(전환 준비 + 투입 시트 ÷ 인쇄 속도)으로 그때그때 계산한다.
- 소부 작업 목록 `/production/plates` (태블릿): 확정된 인쇄 계획의 OP00만, 필요 시각(인쇄 시작 − 소부 리드타임)순. 재소부는 맨 위 긴급. 자재가 늦은 Job은 '자재 지연'으로 표시한다.
- 변경 처리: 인쇄 순서 변경 → 소부 목록 재정렬, 자재 확약일 변경 → 영향받는 계획 경고·생산관리 알림, 수주 후 디자인 변경 → Job 보류·편성 해제·소부한 판 폐기(재소부), 재컨펌 → 다시 준비 중.
- 작업지시서 출력 `/production/jobs/{id}/print` (브라우저 인쇄).
- 데모: seed-demo가 인쇄기 PR000001·PR000002를 넣고 데모 Job을 내일 PR000001 1번으로 편성·확정한다.

## MES·Split·외주·외주사 포털 (M5)

- 실적 입력 `/mes` (태블릿): 작업지시서 바코드 스캔(= 번호 입력) → 투입·양품·불량(사유)·설비 → 확정. 공정 순서를 건너뛰거나 재공이 외주처에 있으면 막는다. 실적과 함께 자재를 FIFO로 차감하고 Lot 사용 이력(`lot_usage`)을 남긴다: 소부 = 판재, 인쇄 = 원지(판은 '판 폐기'), 합지 = 원단, 톰슨 = 목형 사용횟수 누적 (`domain/mes/service.py`).
- Split `/mes/split/{job}` (탈지 OP06): 완료 시트 × UP = 예상 개체 수, 양품+불량이 다르면 차이 사유 필수. 품목별 개체 Lot(`<Job>-S01`)을 만들고, 뒤 공정이 있으면 개체 Lot 작업지시(`<Lot>-090`…), 없으면 바로 재고 입고(구성품 속지 등). 조립은 착수 가능 수량 = MIN(본체, 구성품 재고 ÷ 소요)로 보여 주고 구성품을 차감한다. 마지막 공정(포장)이 끝나면 완제품 Lot 입고, 수주 라인 '생산 완료'.
- 외주 발주 `/outsource/orders`: Job 생성 때 외주 공정마다 초안 (단가표 MAX(기본 + 단위 × 수량, 최소 정산)). 사급 출고(사내 → 외주처), 외주처 → 다음 외주처 직송, 외주처 → 사내 반입. 받는 쪽이 수령 확인해야 재공 위치가 바뀌고, 수량이 다르면 사유와 함께 '수량 차이 처리' 목록에 남는다. 전화로 받은 회신·실적·출고는 ERP에서 대리 입력('대리').
- 재공 현황 `/mes/wip`, 사내 반입 `/mes/moves`.
- 외주사 포털 `/os`: 열람 = 수신 → 수락(작업 일정)·조정·거절·일정 변경 → 재공 수령 확인 → 작업 실적 → 출고. '오늘 할 일'에 회신·수령·작업·출고가 모인다. 요청 완료일만 보이고 고객명은 마스킹한다(설정).
- 데모: seed-demo가 기존 Job의 외주 발주 초안을 만들고 첫 외주(코팅)를 발주한다. 외주사 포털 시험 사용자: `uv run goodpackerp create-user <로그인> <이름> --partner V0001 --role partner_reply --role partner_result --role partner_ship`.
- 보완 단계로 미룬 것: 현장 사진 첨부, 작업 파일 워터마크·다운로드 기록, 고객 직납 증빙, 외주 정산(M6), 작업자 사원증 스캔.

## 출하·원가·정산·월 마감 (M6)

- 출하 `/shipping` → 출하 지시(완제품 Lot을 먼저 만든 순으로 할당) → 적재 스캔(라벨의 Lot 번호, 스캐너가 없으면 '전부 적재') → 출하 확정 = 매출 확정 (`domain/shipping/service.py`). Lot 수량 차감, 매출 원가(Lot 단가 × 수량), 수주 라인 '출하 완료'. 거래명세서 `/shipping/shipments/{id}/invoice`, 포장·결속 라벨 `/shipping/lots/{id}/label` (EA와 속).
- 재고 조회 `/inventory`: 사내 Lot 재고(금액 = Lot 단가) + 재공(Split 전 매, 개체 Lot EA)이 사내·외주처 어디 있는지, 이동 중 표시.
- Job 원가 `/costing/jobs` (`domain/costing/service.py`): 실적·Lot 사용 이력에서 계산한다. Split 전 공동원가(자재비·판비·사내 가공비·외주비·손실) → 점유 면적 배부(`calc/allocation.allocate`) → 완제품 개당 원가 = (배부액 + Split 후 가공비 + 구성품) ÷ 완성 양품. 같은 판 속지는 배부 단가로 박스에 들어간다. 견적 대비 실제는 수주 수량 기준으로 요소별 비교.
- 입고 Lot에 발주 단가를 남긴다(`stock_lot.unit_cost`). 재고가 모자라 차감 못 한 사용분도 원가에 넣는다(현재 단가).
- 정산 `/costing/settlements`: 매입 = 그 달 입고 × 발주 단가, 외주 = 받는 쪽 확인 수량 × 단가(최소 정산). 확인 전 외주는 다음 달로.
- 월 마감 `/costing/close`: 매출 확정 → 정산 확정 → 재고 실사(메모) → 원가 확정(품목 원가 스냅샷·완제품 Lot 단가 고정) → 잠금. 잠긴 달 날짜로는 입고·실적·출하가 막힌다(`domain/costing/period.ensure_open`). 잠금 해제는 사유 필수.
- 손익 리포트 `/costing/pnl`: 출하 확정 매출 − 매출 원가, 수주별·고객별·제품군(지기구조)별.
- 데모: seed-demo가 두 번째 수주(SO-…-002)를 처음부터 포장까지 돌리고 출하 확정·정산서 작성까지 한다. 기존 데모 Job·인쇄 계획은 건드리지 않는다.
- 보완 단계로 미룬 것: 바코드 출력(라벨은 Lot 번호 표시), 반품·출하 취소 후 처리, 직납 인수 증빙(포털), 부자재 월 실사 화면, 포털 정산 조회·대사, 공급자 사업자 정보 설정, 준비 비용(디자인비) 원가 반영, 세금계산서.

## 통합 테스트 ① 반영 (9주차)

- 수주·라인 취소(확정 뒤) → Job '취소': 인쇄 편성 해제, 남은 작업지시·외주 발주 취소(보낸 발주는 외주사 알림), 소부한 판은 폐기·손실 원가, Job 지정 자재 발주는 구매 담당 알림. 혼재 Job의 일부 라인만 취소면 Job은 두고 경고 (`production/service.on_lines_cancelled`).
- 자산 사용횟수: 인쇄 → 플렉소 수지판, 후가공 → 박·형압판(세부 공정 일치), 톰슨 → 목형 (`mes._count_assets`).
- 출력소(소부 외주) 요청 완료일 = 인쇄 예정일 − `plan.plate_os_lead_days`일, 편성·이동 때 갱신하고 포털로 알림 (`mes.on_print_date`).
- 재주문: 같은 판 구성·디자인 버전으로 판배열을 끝낸 Job이 있으면 PP02 생략 (`production/service.layout_reused`). 디자인 변경 보류 땐 PP02 재작업.
- 원지·원단 차감은 Job의 첫 시트 공정 실적에서 (무지 골판지는 톰슨).

## 미결 사항을 반영하는 곳

결정 전인 값은 코드 상수로 두지 않는다. 결정되면 아래 위치만 바꾼다.

| 미결 | 내용 | 바꾸는 곳 |
| --- | --- | --- |
| 27, 28, 3 | 기준 코드·업무 번호 형식, 고객코드 자리수 | `core/numbering.py`의 `DEFAULT_FORMATS` (코드 기본값) 또는 `number_format` 테이블 (운영 중 변경) |
| 7, 8, 11, 12, 14~17, 20 | 확정 범위, 소부 리드타임, 포털 노출, 회신 기한, 준비 여유, 배부 기준, 초과 생산, 준비 비용 | `core/setting.py`의 `define(...)` 기본값 또는 `setting` 테이블 |
| T3 | 포털 로그인 잠금, 휴대폰 인증 | `setting`의 `portal.login_*` (가정값). OTP는 `app_user.phone`과 로그인 단계 추가로 붙인다 |
| T6 | 역할 목록·역할별 권한 | `role`·`role_permission` 테이블 (초기 9+5종은 마이그레이션 시드, sysadmin=`*`만 권한 부여) |
| 확정 필요 | 누적 수율 반올림 자리수 (7.5 예시는 0.951), 기본 여분 시트 | `setting`의 `calc.yield_decimals`, `production.default_spare_sheets` |
| 16 | 공동원가 배부 기준 | `setting`의 `costing.allocation_basis` → `calc/allocation.allocate()`에 넘길 가중치 선택 |
| 확정 필요 (11.3) | 출력소 납기 여유 (인쇄 예정일 − N일) | `setting`의 `plan.plate_os_lead_days` |
| 가정값 | 세션 유휴 만료(ERP 8시간·포털 1시간)·최대 12시간 | `setting`의 `auth.*` |
| 2주차 확인 | 태블릿 작업자 지정 (공용 계정 + 사원증 스캔) | `app_user.employee_no`, `floor` 역할 |
| T4 | 파일 저장 위치 | `GP_FILE_BACKEND`, `GP_FILE_ROOT`, `core/files.py`에 저장 방식 추가 |
| 기준정보 분석 4장 | 품목 분류별 필수 칸·코드 칸·코드 고정 칸 | `domain/masterdata/rules.py`의 `REQUIRED_FIELDS`·`CODE_FIELDS`·`CODE_LOCKED` |
| 27 | 완제품 일련 범위(고객별 / 고객+지기구조별) | `number_format`의 `item.F` 일련 단위 (`seq_key`) |
| 코드표 | 지종·골종류·지종배합·지기구조·분류 값 | 화면 `/masterdata/codes` (초기값은 마이그레이션 시드, 지종배합 K01은 예시) |
| 4.8 | 기준정보 역할별 권한 (작성·확인 부서) | `role_permission` (마이그레이션 시드는 제안값) |
| 2 | 판 구성에 다른 고객 품목 허용 여부 | `service.add_layout_line` (지금은 같은 고객만) |
| 20, 22 | 준비 비용·디자인비 청구 방식 | `setting`의 `sales.prep_cost_billing` (견적 줄·디자인마다 바꿀 수 있음) |
| 17 | 초과 생산 경고 기준 (수주 확정 시 사유 입력) | `setting`의 `production.overrun_warn_ratio` |
| 28 | 견적·수주 번호 (`QT-`, `SO-`), 디자인 번호 (`품목코드-Dnn`) | `number_format`의 `quote`·`sales_order`·`design` |
| 확정 필요 | 견적 목표 마진율·수량 구간·유효 기간, 컨펌 경고 기준(리드타임), 납기 위험 기준 | `setting`의 `sales.*` (가정값) |
| 6.1 | 견적 반올림 규칙 (항목별 원 단위, 단가 올림) | `calc/quote.py` (실제 견적 3~5건 검산 후 확정, 테스트 `tests/unit/test_quote_calc.py`에 추가) |
| T6 | 영업 역할별 권한 | `role_permission` (마이그레이션 시드는 제안값) |
| 14 | 공급사 회신 기한 (발주일 + N일, 마감 시각) | `setting`의 `purchase.reply_deadline_days`·`purchase.reply_cutoff_time` |
| 15 | 입고 후 인쇄까지 준비 여유 | `setting`의 `plan.prep_buffer_days` |
| 확정 필요 | 요청 입고일 = 납기 − 생산 리드타임, 인쇄 이후 리드타임 | `setting`의 `purchase.production_lead_days`·`production.after_print_lead_days` |
| 11 | 포털 단가 노출 (자기 단가만 / 안 보임) | `setting`의 `portal.price_exposure` |
| 28 | 발주·Job·준비 작업·자재 Lot 번호 | `number_format`의 `purchase_order`·`job`·`prep_task`·`lot` |
| T6 | 구매·생산·포털 역할별 권한 | `role_permission` (마이그레이션 시드는 제안값) |
| 상태 이름 | 발주 라인·Job 상태 표시 이름 | `domain/material/rules.py`, `domain/production/rules.py` |
| 7, 8 | 인쇄 계획 확정 범위, 소부 리드타임 | `setting`의 `plan.confirm_days`·`plan.plate_lead_minutes` |
| 확정 필요 | 인쇄 작업 시작 시각, 인쇄 속도 기본값, 전환 준비 시간 | `setting`의 `plan.day_start`·`plan.sheets_per_hour`·`plan.makeready_minutes`, 설비별 속도는 기준정보 인쇄기·설비 |
| 28 | 작업지시 번호 (Job 번호 + 라우팅 순번) | `number_format`의 `work_order` |
| T6 | 인쇄 계획·소부 권한 | `role_permission` (`production.plan.edit`·`production.plate.edit`, 마이그레이션 시드는 제안값) |
| 28 | 외주 발주·개체 Lot 번호 (`OS-날짜-일련`, `<Job>-S01`) | `number_format`의 `outsource_order`·`piece_lot` |
| 12 | 외주사 포털 고객명 마스킹 | `setting`의 `portal.mask_customer_name` |
| T6 | 실적·반입·외주·포털 외주 권한 | `role_permission` (`mes.*`·`outsource.*`·`portal.os.*`, 마이그레이션 시드는 제안값) |
| 상태 이름 | 외주 발주·Lot 이동 상태, 불량 사유 | `domain/mes/rules.py` |
| 16 | 공동원가 배부 기준 (점유 면적 / UP / 개체 수) | `setting`의 `costing.allocation_basis` (Job 원가 화면에 표시) |
| 19 | 1차 사내 가공비 산정 | 공정단가표의 사내 줄(외주처 비움) 표준 단가 → `costing.service.inhouse_amount` |
| 28 | 출하 번호 (`SH-날짜-일련`) | `number_format`의 `shipment` |
| T6 | 출하·원가·정산·마감 권한 | `role_permission` (`shipping.*`·`costing.*`, 마이그레이션 시드는 제안값) |
| D4 | 바로채널 연동 (선택, 기본은 시스템 안 알림) | `GP_BAROCHANNEL_URL/TOKEN`, `core/notify.py`의 `BaroChannelNotifier` |

- 형식·설정 기본값에는 근거 미결 번호(`decision`)가 붙어 있다. 확정되면 기본값과 함께 갱신한다.
- 테이블 간 연결은 내부 ID로만 하므로, 번호 형식이 바뀌면 `code` 컬럼만 다시 채번하면 된다.
- `created_by` 등 사용자 컬럼은 F4(인증)에서 `app_user` FK를 연결한다.
