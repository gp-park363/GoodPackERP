"""화면 구성 v2 (2026-12-14 확정). 기존 화면(classic)은 12/20에 지웠다.

- 메뉴 데이터(nav.NAV)를 그대로 쓰고, 묶음 나누기·버튼으로 올릴 메뉴만 여기서 정한다.
- 목록의 상세는 오른쪽 패널(X-GP-Frame: panel), 신규는 팝업(X-GP-Frame: modal)으로 연다.
  같은 상세·신규 템플릿을 공통 틀(layout.html)만 바꿔 감싼다. 주소·서버 처리는 그대로다.
"""

from dataclasses import dataclass

from fastapi import Request

from app.web.erp import nav

FRAME_HEADER = "X-GP-Frame"
FRAMES = {"panel": "frame_panel.html", "modal": "frame_modal.html"}


def frame(request: Request) -> str:
    """layout.html이 감쌀 틀: 전체 화면 / 오른쪽 패널 / 팝업."""
    return FRAMES.get(request.headers.get(FRAME_HEADER, ""), "layout_v2.html")


# ------------------------------------------------------------ v2 메뉴: 대메뉴 → 하위 탭


@dataclass(frozen=True)
class Menu:
    label: str
    icon: str
    href: str  # 대메뉴를 누르면 가는 곳 (첫 탭)
    tabs: tuple[nav.NavItem, ...] = ()
    actions: tuple[nav.NavItem, ...] = ()  # 탭 대신 제목 줄 오른쪽 버튼으로 보일 메뉴
    hidden: tuple[nav.NavItem, ...] = ()  # 탭에 안 보이는 메뉴 (NavItem.hidden, 12/17)


# 하위 메뉴가 많은 묶음 나누기: 원래 묶음 이름 → (새 이름, 아이콘, 넣을 메뉴 주소들).
# 12/16 대메뉴를 부서별로 나눠 지금은 나눌 묶음이 없다 (출하·원가 → 출하 / 재무).
SPLIT: dict[str, tuple[tuple[str, str, tuple[str, ...]], ...]] = {}
# 탭이 아니라 버튼으로 올릴 메뉴 (주소)
AS_ACTION = {"/masterdata", "/masterdata/import", "/design"}


def _menus_of(g: nav.NavGroup) -> list[Menu]:
    if g.href:
        return [Menu(g.label, g.icon, g.href)]
    parts = SPLIT.get(g.label) or ((g.label, g.icon, tuple(i.href for i in g.items)),)
    out = []
    for label, icon, hrefs in parts:
        items = [i for i in g.items if i.href in hrefs]
        hidden = tuple(i for i in items if i.hidden)
        tabs = tuple(i for i in items if i.href not in AS_ACTION and not i.hidden)
        actions = tuple(i for i in items if i.href in AS_ACTION and not i.hidden)
        if tabs or actions:
            out.append(Menu(label, icon, (tabs or actions)[0].href, tabs, actions, hidden))
    return out


def menus(request: Request) -> list[tuple[str, list[Menu]]]:
    """권한 안의 v2 대메뉴 (구역 이름, 대메뉴들)."""
    out = []
    for section, groups in nav.visible_nav(request):
        ms = [m for g in groups for m in _menus_of(g)]
        if ms:
            out.append((section.label, ms))
    return out


def current_menu(request: Request) -> tuple[Menu, nav.NavItem | None] | None:
    """현재 주소의 대메뉴와 탭(또는 버튼 메뉴)."""
    found = nav.active_item(request)
    if found is None:
        return None
    group, item = found
    # 같은 화면이 두 대메뉴에 같은 모양으로 있으면(외주 단가: 기준정보·영업) 메뉴 항목만으로는
    # 구별이 안 된다: active_item이 고른 대메뉴 이름부터 찾는다 (12/17)
    ms = [m for _, row in menus(request) for m in row]
    for m in sorted(ms, key=lambda m: m.label != group.label):
        if item is None and m.href == group.href:
            return m, None
        if item is not None and item in (*m.tabs, *m.actions, *m.hidden):
            return m, item
    return None


# ------------------------------------------------------------ 휴대폰 아래쪽 메뉴 (12/21)


@dataclass(frozen=True)
class BottomLink:
    label: str
    icon: str
    href: str
    active: bool


# 이름, 아이콘, 메뉴 주소들 (볼 수 있는 첫 주소로 간다). 권한은 nav.NAV의 그 메뉴를 따른다.
# 마지막 칸 '전체'(왼쪽 메뉴 열기)는 layout_v2.html에 있다.
BOTTOM: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("진행 현황", "home", ("/progress",)),
    ("실적 입력", "factory", ("/mes",)),
    ("재공·반입", "truck", ("/mes/wip", "/mes/moves")),
    ("확인할 일", "check", ("/todo",)),
)


# 휴대폰에서 쓰는 화면 (4단계): 조회·현장 입력·승인.
# 여기 없는 화면은 「PC에서 작업하세요」를 안내한다.
# 버튼·입력 숨김은 static/css/v2-mobile.css가 하고, 막는 것은 서버 권한이다.
PHONE_PAGES = (
    "/progress",
    "/status",
    "/todo",
    "/notifications",
    "/search",
    "/me",
    "/mes",
    "/sales/orders",
    "/sales/changes",
    "/production/jobs",
    "/production/progress",
    "/production/work-orders",
    "/production/changes",
    "/production/plates",
    "/outsource/orders",
    "/shipping",
    "/inventory",
    "/stock",
)


def phone_page(request: Request) -> bool:
    path = request.url.path
    if path.endswith("/new"):
        return False
    return path == "/" or any(path == p or path.startswith(p + "/") for p in PHONE_PAGES)


def bottom_links(request: Request) -> list[BottomLink]:
    groups = [g for _, gs in nav.visible_nav(request) for g in gs]
    seen = {g.href for g in groups if g.href} | {i.href for g in groups for i in g.items}
    found = nav.active_item(request)
    here = (found[1].href if found[1] else found[0].href) if found else None
    out = []
    for label, icon, hrefs in BOTTOM:
        ok = [h for h in hrefs if h in seen]
        if ok:
            out.append(BottomLink(label, icon, ok[0], here in hrefs))
    return out
