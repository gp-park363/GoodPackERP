"""ERP 왼쪽 메뉴 (개발 계획 6.4: 부서별 묶음). 모듈이 생기면 여기에 줄만 더한다."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, unquote

from fastapi import Request

from app.core.auth.service import AuthInfo
from app.domain.masterdata import rules as md_rules

Perm = str | tuple[str, ...] | None  # 여러 개면 하나라도 있으면 보인다


@dataclass(frozen=True)
class NavItem:
    label: str
    href: str
    perm: Perm = None
    exact: bool = False
    part: str | None = None  # 하위 메뉴 묶음 (예: 디자인 메뉴의 디자인·목형·출력)
    # 탭에는 안 보이지만 그 대메뉴 화면으로 남는다 (12/17): 링크·지표로 열어도 대메뉴 유지
    hidden: bool = False


@dataclass(frozen=True)
class NavGroup:
    label: str
    icon: str
    items: tuple[NavItem, ...] = ()
    perm: Perm = None
    href: str | None = None  # 하위 메뉴 없이 바로 가는 메뉴


@dataclass(frozen=True)
class NavSection:
    label: str
    groups: tuple[NavGroup, ...] = field(default_factory=tuple)


MASTER = "masterdata.view"
FLOOR = "production.floor.view"
SHEET, SUB = "purchase.sheet.view", "purchase.sub.view"  # 자재구매 구분 조회 (12/16)
ACC = "purchase.acc.view"  # 구매 부속품 (12/24): 발주 영업, 입고 생산관리

NAV: tuple[NavSection, ...] = (
    NavSection(
        "작업 영역",
        (
            # 12/18: 진행 현황을 첫 탭으로 (로그인 첫 화면).
            # 12/21: 통합 현황(샘플 값)은 뺌. 실제 집계로 만드는 경영 현황이 대신한다
            NavGroup(
                "대시보드",
                "home",
                items=(
                    NavItem("진행 현황", "/progress"),
                    NavItem("기준정보 현황", "/status"),
                ),
            ),
            NavGroup("확인할 일", "check", href="/todo"),
            # 게시판 (12/25): 모든 부서 공통 소통 채널. 변경 요청·문의·공유, 승인 요청도 여기서
            NavGroup("게시판", "chat", href="/board"),
        ),
    ),
    NavSection(
        "업무",
        (
            NavGroup(
                "기준",  # 12/29 기준정보 → 기준
                "database",
                perm=MASTER,
                items=(
                    # 묶음 (12/17): 거래처·공정·금형 대장. 묶음 없는 메뉴는 단독 탭
                    # 단가 (12/26): 기준정보에 없음. 영업 › 단가 관리, 부자재는 관리 › 부자재
                    # 설비 대장(자재구매)·목형 대장(목형)도 여기에. 같은 화면
                    # 품목 대장 (12/17, 이름 12/21): 분류별 하위 메뉴 (주소의 category로 구분)
                    # 12/21 전체 숨김: 탭에는 없고, 지표·현황·검색 링크로 열면 품목 대장
                    NavItem("품목 전체", "/masterdata/items", part="품목 대장", hidden=True),
                    *(
                        NavItem(label, f"/masterdata/items?category={c}", part="품목 대장")
                        for c, label in md_rules.CATEGORIES.items()
                    ),
                    # 판 대장 (12/24): 판 사양·판 공정·앉은 제품·목형. 영업이 정하고 목형실이 확정
                    NavItem("판", "/masterdata/layouts", part="판 대장"),
                    NavItem("고객", "/masterdata/customers", part="거래처 대장"),
                    NavItem("협력사", "/masterdata/partners", part="거래처 대장"),
                    NavItem("공정", "/masterdata/processes", part="공정 대장"),
                    NavItem("세부 공정", "/masterdata/process-details", part="공정 대장"),
                    NavItem("공정 소모 자재", "/masterdata/process-materials", part="공정 대장"),
                    NavItem("설비", "/masterdata/equipment", part="설비 대장"),
                    NavItem("수리 내역", "/equipment/logs", part="설비 대장"),
                    NavItem("목형 대장", "/masterdata/assets", part="금형 대장"),
                    NavItem("박·수지판 대장", "/masterdata/plate-assets", part="금형 대장"),
                    NavItem("창고", "/masterdata/warehouses", part="창고 대장"),
                    NavItem("위치", "/masterdata/locations", part="창고 대장"),
                    NavItem("파렛트", "/masterdata/pallets", part="창고 대장"),
                    NavItem("엑셀 일괄 등록", "/masterdata/import"),
                    NavItem("기준 전체", "/masterdata", exact=True),
                ),
            ),
            NavGroup(
                "영업",
                "file",
                perm="sales.view",
                items=(
                    # 묶음 (12/30): 견적 관리 + 발주 일곱 묶음 (아래)
                    # 박·형압판·수지판 발주와 단가, 외주처 단가는 영업
                    NavItem("견적", "/sales/quotes", part="견적 관리"),
                    NavItem("견적품", "/sales/quote-items", part="견적 관리"),
                    # 디자인 의뢰 (12/28): 견적 없이 제품을 골라 의뢰 (디자인 화면에서는 뺌)
                    NavItem(
                        "디자인 의뢰",
                        "/sales/requests/new",
                        perm="sales.request.edit",
                        part="견적 관리",
                    ),
                    # 칼선 의뢰 (12/29 흐름 개편): 고객 정보로 목형실에 칼선을 의뢰 (견적과 따로)
                    NavItem(
                        "칼선 의뢰",
                        "/sales/requests/die/new",
                        perm="sales.request.edit",
                        part="견적 관리",
                    ),
                    # 발주 (12/30 다시): 발주서 관리 · 디자인 관리 · 목형 관리 · 원지·원단·부속품
                    # 관리 · 생산 관리 · 단가 관리 · 박·수지 관리. 현황 = 발주서 확정 때 만든 일,
                    # 원지·원단·박·수지판은 현황과 발주를 한 화면에서
                    NavItem("발주서", "/sales/orders", part="발주서 관리"),
                    NavItem("변경 비용", "/sales/change-costs", part="발주서 관리"),
                    NavItem("디자인 의뢰 현황", "/sales/order-status/design", part="디자인 관리"),
                    NavItem("목형 의뢰 현황", "/sales/order-status/die", part="목형 관리"),
                    NavItem(
                        "원지·원단",
                        "/sales/sheet-orders",
                        perm="purchase.sheet.order",
                        part="원지·원단·부속품 관리",
                    ),
                    NavItem(
                        "부속품",
                        "/purchase/accessories",
                        perm="purchase.acc.order",
                        part="원지·원단·부속품 관리",
                    ),
                    NavItem("생산 오더 현황", "/sales/order-status/production", part="생산 관리"),
                    NavItem(
                        "외주 발주 현황",
                        "/outsource/orders",
                        perm="outsource.order",
                        part="생산 관리",
                    ),
                    # 단가 관리 (12/26): 부자재·설비를 뺀 모든 단가. 등록·수정은 영업
                    NavItem(
                        "원지·원단 표준 단가",
                        "/masterdata/sheet-prices",
                        perm="data.price",
                        part="단가 관리",
                    ),
                    NavItem(
                        "부속품 구매 단가",
                        "/masterdata/accessory-prices",
                        perm="data.price",
                        part="단가 관리",
                    ),
                    NavItem(
                        "사내 공정 단가",
                        "/masterdata/process-rates",
                        perm="data.price",
                        part="단가 관리",
                    ),
                    NavItem(
                        "외주 공정 단가",
                        "/masterdata/outsource-rates",
                        perm="data.price",
                        part="단가 관리",
                    ),
                    NavItem(
                        "목형 단가", "/masterdata/die-rates", perm="data.price", part="단가 관리"
                    ),
                    NavItem(
                        "박·수지판 단가",
                        "/masterdata/plate-tool-rates",
                        perm="data.price",
                        part="단가 관리",
                    ),
                    NavItem(
                        "준비비 기준 단가",
                        "/masterdata/prep-rates",
                        perm="data.price",
                        part="단가 관리",
                    ),
                    NavItem(
                        "박·수지판 대장",
                        "/masterdata/plate-assets",
                        perm=MASTER,
                        part="박·수지 관리",
                    ),
                    NavItem(
                        "박·수지판 발주 현황",
                        "/sales/tooling",
                        perm="production.plate.resin",
                        part="박·수지 관리",
                    ),
                ),
            ),
            # 디자인·목형·출력 (12/29): 한 대메뉴(12/14)였던 것을 실마다 나눔
            NavGroup(
                "디자인",
                "pen",
                perm="design.view",
                items=(
                    # 디자인 (12/25): 작업(의뢰 받기→접수→작업→확정) · 대장 · 파일
                    NavItem("디자인 작업", "/sales/designs"),
                    NavItem("디자인 대장", "/design/register"),
                    NavItem("디자인 파일", "/design/files"),
                    # 박·수지판 대장은 영업이 관리, 디자인은 조회
                    NavItem("박·수지판 대장", "/masterdata/plate-assets"),
                    # 디자인·목형·출력 한눈에: 탭이 아니라 제목 줄 버튼 (ui.AS_ACTION)
                    NavItem("디자인 전체", "/design", exact=True),
                ),
            ),
            NavGroup(
                "목형",
                "ruler",
                perm="design.view",
                items=(
                    # 12/29: 칼선 작업(의뢰→접수→작업→칼선 확정) · 칼선 대장,
                    # 목형 작업(목형 제작: 의뢰→발주→입고) · 목형 대장 · 목형 파일
                    NavItem("칼선 작업", "/design/dielines/work"),
                    NavItem("칼선 대장", "/design/dielines", exact=True),
                    NavItem("목형 작업", "/design/dies"),
                    NavItem("목형 대장", "/masterdata/assets", perm=MASTER),
                    NavItem("목형 파일", "/design/die-files"),
                ),
            ),
            NavGroup(
                "출력",
                "printer",
                perm="design.view",
                items=(
                    # 출력 (12/25): 출력 작업(12/16 출력실) 먼저, 교정지·CIP 따로
                    NavItem("출력 작업", "/production/plates"),
                    # 판형별 판 사용 개수 (12/31): 출력 실적을 기간별로
                    NavItem("판 사용 개수", "/production/plates/usage"),
                    NavItem("교정지", "/design/proofs"),
                    NavItem("CIP", "/design/cip"),
                ),
            ),
            # 부서별 대메뉴 (12/16): 생산관리·생산현장·출하·관리(예전 자재구매)·경리(예전 재무)
            NavGroup(
                "생산",  # 12/29 생산관리 → 생산
                "calendar",
                items=(
                    # 12/23 순서: 진행 현황 · Job · 작업(계획·지시) · 현황(현황판·목록) · 외주 발주
                    # · 원지·원단 · 변경 승인 · 생산 확정. 사내 공정 단가는 기준정보에서
                    # 진행 현황 (12/23): Job을 공정 순서대로 + 박스 규격·인쇄·공정 비고
                    # 생산 오더 (12/31, 4-2): 영업이 확정한 발주서 → 생산관리 [확인] → Job
                    NavItem("생산 오더", "/production/orders", perm="production.job.view"),
                    NavItem("진행 현황", "/production/progress", perm="production.job.view"),
                    NavItem("Job", "/production/jobs", perm="production.job.view"),
                    NavItem("계획", "/production/plan", perm="production.job.view", part="작업"),
                    NavItem(
                        "지시", "/production/work-orders", perm="production.job.view", part="작업"
                    ),
                    NavItem("현황판", "/production/board", perm="production.job.view", part="현황"),
                    NavItem(
                        "목록", "/production/plan/list", perm="production.job.view", part="현황"
                    ),
                    # 외주 발주는 영업이 보내고 생산관리는 사급 출고·외주 변경 (12/24)
                    NavItem("외주", "/outsource/orders", perm="outsource.edit"),
                    # 목형·구매 부속품 입고 = 생산관리 (12/24)
                    NavItem("목형 입고", "/production/dies", perm="production.die.receive"),
                    NavItem(
                        "부속품 입고",
                        "/purchase/accessories/receiving",
                        perm="purchase.acc.receive",
                    ),
                    # 원지·원단은 생산관리가 발주·입고·재고 관리 (12/23, 자재구매에서 옮김)
                    NavItem(
                        "발주", "/purchase/sheets", perm=("purchase.view", SHEET), part="원지·원단"
                    ),
                    NavItem(
                        "입고",
                        "/purchase/sheets/receiving",
                        perm=("purchase.view", SHEET),
                        part="원지·원단",
                    ),
                    NavItem(
                        "재고",
                        "/purchase/sheets/stock",
                        perm=("purchase.view", SHEET),
                        part="원지·원단",
                    ),
                    # 변경 승인은 게시판 변경 요청 글에서 (12/25)
                    # 생산 확정 실행 기록 (/sales/release)은 메뉴에서 뺐다: 생산 오더 [확인] (12/31)
                ),
            ),
            NavGroup(
                "공장",  # 12/29 생산현장 → 공장
                "factory",
                items=(
                    NavItem("실적 입력", "/mes", perm=FLOOR),
                    # 공정 팀장 (12/16): 확정된 작업계획에 기계·순서
                    NavItem(
                        "기계 배정",
                        "/production/assign",
                        perm=(FLOOR, "production.equipment.assign"),
                    ),
                    NavItem("재공 현황", "/mes/wip", perm=FLOOR),
                    NavItem("사내 반입", "/mes/moves", perm=(FLOOR, "mes.move.receive")),
                ),
            ),
            NavGroup(
                "출하",
                "truck",
                items=(
                    # 묶음 (12/17): 출하 관리 · 재고 관리
                    NavItem("출하 대기", "/shipping", perm="shipping.view", part="출하 관리"),
                    NavItem("출하", "/shipping/shipments", perm="shipping.view", part="출하 관리"),
                    NavItem("재고 조회", "/inventory", perm="shipping.view", part="재고 관리"),
                    NavItem("재고 이동", "/stock", perm="shipping.view", part="재고 관리"),
                    # 파렛트 (12/23 출하로 옮김): 포장 사용은 실적에서, 입고·출고·조정은 여기서
                    NavItem(
                        "파렛트 재고",
                        "/production/pallets",
                        perm=("shipping.view", "production.pallet.edit"),
                        part="재고 관리",
                    ),
                ),
            ),
            NavGroup(
                "관리",  # 12/23 자재구매 → 관리 (부자재·설비, 관리부). 구매 부속품은 12/24 영업
                "cart",
                perm=("purchase.view", SUB),
                # 부자재·부속품 (12/16). 원지·원단은 12/23 생산관리로 옮김. 전체는 전체 조회 권한만
                items=(
                    NavItem("발주", "/purchase/subs", perm=("purchase.view", SUB), part="부자재"),
                    NavItem(
                        "입고",
                        "/purchase/subs/receiving",
                        perm=("purchase.view", SUB),
                        part="부자재",
                    ),
                    NavItem(
                        "재고·소요",
                        "/purchase/subs/stock",
                        perm=("purchase.view", SUB),
                        part="부자재",
                    ),
                    NavItem(
                        "단가", "/masterdata/material-prices", perm="data.price", part="부자재"
                    ),
                    # 12/17 전체 메뉴 숨김: 탭에는 없고, 지표·알림·발주서 링크로 열면 관리
                    NavItem(
                        "발주", "/purchase/orders", perm="purchase.view", part="전체", hidden=True
                    ),
                    NavItem(
                        "입고",
                        "/purchase/receiving",
                        perm="purchase.view",
                        part="전체",
                        hidden=True,
                    ),
                    # 설비 (12/17, 생산관리에서 옮김): 관리는 관리부 역할. 설비 대장은 기준정보에도
                    NavItem("설비 대장", "/masterdata/equipment", perm=MASTER, part="설비"),
                    NavItem("수리 내역", "/equipment/logs", perm=MASTER, part="설비"),
                ),
            ),
            # 경리 (12/16 재무 → 12/23 경리): 원가 조회 = Job 원가·손익, 매입 정산·월 마감은 따로
            NavGroup(
                "경리",
                "chart",
                items=(
                    NavItem("Job 원가", "/costing/jobs", perm="costing.view"),
                    NavItem(
                        "매입·외주 정산",
                        "/costing/settlements",
                        perm=("costing.settle.view", "costing.settle"),
                    ),
                    NavItem(
                        "월 마감", "/costing/close", perm=("costing.close.view", "costing.close")
                    ),
                    NavItem("손익 리포트", "/costing/pnl", perm="costing.view"),
                ),
            ),
        ),
    ),
    NavSection(
        "시스템",
        (
            NavGroup(
                "시스템",  # 12/29 시스템 관리 → 시스템 ('관리'는 부서 메뉴, 12/23)
                "settings",
                items=(
                    NavItem("문서 조회", "/admin/docs", perm="admin.docs"),
                    NavItem("기록 조회", "/admin/audit", perm="admin.audit"),
                    NavItem("시스템 현황", "/admin/system", perm="admin.system"),
                    NavItem("오류 기록", "/admin/errors", perm="admin.system"),
                    NavItem("사용자", "/admin/users", perm=("admin.users", "admin.portal_users")),
                    NavItem(
                        "접속 현황", "/admin/sessions", perm=("admin.users", "admin.portal_users")
                    ),
                    NavItem("역할·권한", "/admin/roles", perm="admin.users"),
                    NavItem("운영 설정", "/admin/settings", perm="admin.settings"),
                    NavItem("공지", "/admin/announcements", perm="admin.settings"),
                    NavItem("화면 견본", "/demo", perm="admin.settings"),
                ),
            ),
        ),
    ),
)


def allowed(auth: AuthInfo | None, perm: Perm) -> bool:
    if perm is None:
        return True
    return bool(auth and auth.can_any(*((perm,) if isinstance(perm, str) else perm)))


def _can(request: Request, perm: Perm) -> bool:
    return allowed(getattr(request.state, "auth", None), perm)


def _score(item: NavItem, path: str, query: Mapping[str, str] | None = None) -> int:
    """맞으면 주소 길이(길수록 우선), 안 맞으면 -1. exact 메뉴는 하위 주소에 가장 낮은 순위로 맞는다
    (메뉴에 없는 기준정보 화면 → '기준 전체').

    주소에 ?가 있는 메뉴(품목 대장 › 완제품 = /masterdata/items?category=F, 12/17)는 그 값이
    지금 주소에도 있을 때만 맞고, ? 없는 같은 주소 메뉴보다 앞선다
    (새 품목 /masterdata/items/new?category=F 도)."""
    if "?" in item.href:
        base, qs = item.href.split("?", 1)
        want = dict(parse_qsl(qs))
        if (path == base or path.startswith(base + "/")) and all(
            (query or {}).get(k) == v for k, v in want.items()
        ):
            return len(item.href)
        return -1
    if path == item.href:
        return len(item.href)
    if path.startswith(item.href + "/"):
        return 0 if item.exact else len(item.href)
    return -1


def visible_nav(request: Request) -> list[tuple[NavSection, list[NavGroup]]]:
    out = []
    for section in NAV:
        groups = [
            NavGroup(
                g.label,
                g.icon,
                tuple(i for i in g.items if _can(request, i.perm)),
                g.perm,
                g.href,
            )
            for g in section.groups
            if _can(request, g.perm)
        ]
        # 하위 메뉴가 모두 권한 밖이면 묶음도 숨긴다 (묶음 권한 없이 메뉴별 권한만 둔 경우)
        groups = [g for g in groups if g.href or g.items]
        if groups:
            out.append((section, groups))
    return out


MENU_COOKIE = "gp-menu"  # 마지막으로 누른 대메뉴 (같은 화면이 두 메뉴에 있을 때, ui-v2.js가 둔다)


def active_item(request: Request) -> tuple[NavGroup, NavItem | None] | None:
    """현재 주소에 맞는 메뉴 (가장 긴 주소가 이긴다). 같은 화면이 여러 메뉴에 있으면
    (설비: 기준정보·생산관리) 마지막으로 누른 대메뉴 → 볼 수 있는 메뉴 → 앞 메뉴 순 (12/17)."""
    path = request.url.path
    found: list[tuple[int, NavGroup, NavItem]] = []
    for section in NAV:
        for g in section.groups:
            if g.href and (path == g.href):
                return g, None
            for i in g.items:
                score = _score(i, path, request.query_params)
                if score >= 0:
                    found.append((score, g, i))
    if not found:
        return None
    top = max(s for s, _, _ in found)
    ties = [(g, i) for s, g, i in found if s == top]
    if len(ties) > 1:
        last = unquote(request.cookies.get(MENU_COOKIE) or "")
        seen = {g.label for _, groups in visible_nav(request) for g in groups}
        ties.sort(key=lambda t: (t[0].label != last, t[0].label not in seen))
    return ties[0]


def breadcrumbs(request: Request, page_title: str | None) -> list[tuple[str, str | None]]:
    """홈 › 묶음 › 메뉴 › (상세 화면이면) 화면 제목."""
    crumbs: list[tuple[str, str | None]] = [("좋은상자 ERP", "/")]
    found = active_item(request)
    if found is None:
        if page_title and request.url.path != "/":
            crumbs.append((page_title, None))
        return crumbs
    group, item = found
    if item is None:
        crumbs.append((group.label, None))
        return crumbs
    crumbs.append((group.label, None))
    crumbs.append((item.label, item.href))
    if request.url.path != item.href and page_title and page_title != item.label:
        crumbs.append((page_title, None))
    return crumbs
