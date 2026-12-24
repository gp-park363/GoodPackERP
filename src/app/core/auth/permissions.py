"""권한 코드 등록부.

권한 단위: 메뉴 + 동작(view/create/confirm/cancel …) + 데이터 열(단가·원가 보기) (개발 계획 5장).
- 권한 코드는 코드에서 정의한다 (화면·서비스가 이 코드로 검사한다). 모듈을 만들 때 여기에 추가한다.
- 어느 역할에 어떤 권한을 줄지는 DB(role_permission)에 둔다. 역할 목록(T6)과 상세 권한(M6)이
  바뀌어도 코드 변경 없이 조정한다.
- 부여 값은 패턴을 쓸 수 있다: "*"(전체), "sales.*"(영업 전체), "*.view"(모든 조회),
  "masterdata.*.view"(기준정보 조회 전체), "sales.order.view"(하나).
"""

from dataclasses import dataclass
from fnmatch import fnmatchcase


@dataclass(frozen=True)
class Permission:
    code: str
    label: str
    group: str


REGISTRY: dict[str, Permission] = {}


def define(code: str, label: str, group: str) -> str:
    if code in REGISTRY:
        raise ValueError(f"중복 권한 코드: {code}")
    REGISTRY[code] = Permission(code, label, group)
    return code


def matches(granted: str, code: str) -> bool:
    return granted == code or fnmatchcase(code, granted)


def has(granted: frozenset[str] | set[str], code: str) -> bool:
    return any(matches(g, code) for g in granted)


# ---------------------------------------------------------------- 공통 권한
# 모듈 권한은 각 모듈을 만들 때 정의한다.
# 예: MASTERDATA_ITEM_VIEW = define("masterdata.item.view", "품목 조회", "기준정보")

ADMIN_USERS = define("admin.users", "사용자·역할 관리", "시스템")
# 포털관리자 (12/18): 포털(협력사) 계정만 생성·변경. 내부 계정·역할 정의는 admin.users
ADMIN_PORTAL_USERS = define(
    "admin.portal_users", "포털 계정 관리 (협력사 계정 생성·변경)", "시스템"
)
ADMIN_SETTINGS = define("admin.settings", "운영 설정·번호 형식·공지 관리", "시스템")
# 12/21 문서·기록 조회. 전 부서 문서가 보이므로 "*.view"(모든 조회) 패턴에 걸리지 않게
# 코드 끝에 .view를 붙이지 않는다
ADMIN_DOCS = define("admin.docs", "문서 조회: 모든 문서의 상태·멈춘 이유·담당·이력", "시스템")
ADMIN_AUDIT = define("admin.audit", "기록 조회: 누가 무엇을 바꿨나, 파일 내려받기", "시스템")
# 12/24 묶음 5: 문서별 되돌리기 (상태 직접 고르기는 없다). 시스템 관리자만
ADMIN_REVERT = define(
    "admin.docs.revert", "문서 되돌리기 (관리자 처리, 사유·요청한 사람 필수)", "시스템"
)
ADMIN_SYSTEM = define(
    "admin.system", "시스템 현황: 자동 작업·오류 기록·백업·접속, 주의 알림 받기", "시스템"
)
DATA_PRICE = define("data.price", "단가 보기", "데이터 열")  # 미팅 자료 F: 단가·원가 보기 제한
DATA_COST = define("data.cost", "원가 보기", "데이터 열")
# 12/24: 고객 계좌는 영업·경리·관리만 (리더 포함, 조회 역할은 빼고)
DATA_ACCOUNT = define("data.account", "고객 계좌 보기", "데이터 열")
