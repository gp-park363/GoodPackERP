"""화면 구성 (v2 확정 2026-12-14, 기본값). 되돌리기는 설정값 하나: ui.shell = "classic".

- 회사 기본값: 운영 설정 `ui.shell` (관리 → 운영 설정, 재배포 없이 바뀐다).
- 개인 미리보기: 쿠키 `gp-ui` 가 있으면 회사 기본값보다 우선한다 (사용자 메뉴에서 켜고 끔).
- v2 화면은 메뉴 데이터(nav.NAV)를 그대로 쓰고, 묶음 나누기·버튼으로 올릴 메뉴만 여기서 정한다.
  classic 화면은 이 파일의 영향을 받지 않는다.
- v2에서 목록의 상세는 오른쪽 패널(X-GP-Frame: panel), 신규는 팝업(X-GP-Frame: modal)으로 연다.
  같은 상세·신규 템플릿을 공통 틀(layout.html)만 바꿔 감싼다. 주소·서버 처리는 그대로다.
"""

from dataclasses import dataclass
from typing import Literal

from fastapi import Request

from app.core import setting
from app.core.db import SessionLocal
from app.web.erp import nav

Shell = Literal["classic", "v2"]

UI_SHELL: setting.SettingDef[Shell] = setting.define(
    "ui.shell",
    Shell,
    "v2",
    "화면 구성: v2(대메뉴·하위 탭·신규 팝업·상세 오른쪽 패널, 확정) / classic(기존, 되돌림용)",
    "화면 구성 개편 확정 2026-12-14 (되돌리기: classic)",
)
PREVIEW_COOKIE = "gp-ui"
SHELLS: tuple[Shell, ...] = ("classic", "v2")
FRAME_HEADER = "X-GP-Frame"
FRAMES = {"panel": "frame_panel.html", "modal": "frame_modal.html"}


def company_shell() -> Shell:
    with SessionLocal() as db:
        return setting.get(db, UI_SHELL)


def shell(request: Request) -> Shell:
    """이 요청에 보일 화면 구성. 요청마다 한 번만 읽는다."""
    cached = getattr(request.state, "ui_shell", None)
    if cached is not None:
        return cached
    cookie = request.cookies.get(PREVIEW_COOKIE)
    value: Shell = "v2" if cookie == "v2" else "classic" if cookie == "classic" else company_shell()
    request.state.ui_shell = value
    return value


def frame(request: Request) -> str:
    """layout.html이 감쌀 틀: classic / v2 전체 화면 / v2 오른쪽 패널 / v2 팝업."""
    if shell(request) != "v2":
        return "layout_classic.html"
    return FRAMES.get(request.headers.get(FRAME_HEADER, ""), "layout_v2.html")


# ------------------------------------------------------------ v2 메뉴: 대메뉴 → 하위 탭


@dataclass(frozen=True)
class Menu:
    label: str
    icon: str
    href: str  # 대메뉴를 누르면 가는 곳 (첫 탭)
    tabs: tuple[nav.NavItem, ...] = ()
    actions: tuple[nav.NavItem, ...] = ()  # 탭 대신 제목 줄 오른쪽 버튼으로 보일 메뉴


# 하위 메뉴가 많은 묶음 나누기: 원래 묶음 이름 → (새 이름, 아이콘, 넣을 메뉴 주소들)
SPLIT: dict[str, tuple[tuple[str, str, tuple[str, ...]], ...]] = {
    "디자인부": (
        (
            "디자인실",
            "pen",
            ("/sales/requests", "/sales/designs", "/sales/design-reviews", "/design/print"),
        ),
        (
            "목형실",
            "ruler",
            ("/masterdata/layouts", "/design/blanks", "/design/dies", "/masterdata/assets"),
        ),
        ("출력실", "printer", ("/design/output",)),
    ),
    "출하·원가": (
        ("출하", "truck", ("/shipping", "/shipping/shipments", "/inventory")),
        (
            "원가",
            "chart",
            ("/costing/jobs", "/costing/settlements", "/costing/close", "/costing/pnl"),
        ),
    ),
}
# 탭이 아니라 버튼으로 올릴 메뉴 (주소)
AS_ACTION = {"/masterdata", "/masterdata/import"}


def _menus_of(g: nav.NavGroup) -> list[Menu]:
    if g.href:
        return [Menu(g.label, g.icon, g.href)]
    parts = SPLIT.get(g.label) or ((g.label, g.icon, tuple(i.href for i in g.items)),)
    out = []
    for label, icon, hrefs in parts:
        items = [i for i in g.items if i.href in hrefs]
        tabs = tuple(i for i in items if i.href not in AS_ACTION)
        actions = tuple(i for i in items if i.href in AS_ACTION)
        if tabs or actions:
            out.append(Menu(label, icon, (tabs or actions)[0].href, tabs, actions))
    return out


def menus(request: Request) -> list[tuple[str, list[Menu]]]:
    """권한 안의 v2 대메뉴 (구역 이름, 대메뉴들). 준비 중 묶음은 뺀다."""
    out = []
    for section, groups in nav.visible_nav(request):
        ms = [m for g in groups if g.ready for m in _menus_of(g)]
        if ms:
            out.append((section.label, ms))
    return out


def current_menu(request: Request) -> tuple[Menu, nav.NavItem | None] | None:
    """현재 주소의 대메뉴와 탭(또는 버튼 메뉴)."""
    found = nav.active_item(request)
    if found is None:
        return None
    group, item = found
    for _, ms in menus(request):
        for m in ms:
            if item is None and m.href == group.href:
                return m, None
            if item is not None and item in (*m.tabs, *m.actions):
                return m, item
    return None
