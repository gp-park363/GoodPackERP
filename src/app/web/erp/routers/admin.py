"""시스템 관리: 운영 설정, 번호 형식(조회), 사용자·역할·권한 관리 (설계 v1.4 개정안 3.13)."""

from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select

from app.core import clock, numbering, setting
from app.core.auth import admin as svc
from app.core.auth.models import AppUser
from app.core.auth.permissions import ADMIN_PORTAL_USERS, ADMIN_SETTINGS, ADMIN_USERS
from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import BusinessError, ConflictError, NotFoundError
from app.domain.masterdata.models import Partner
from app.web.erp import setting_form
from app.web.erp.routers.masters import flash_redirect
from app.web.erp.templating import templates
from app.web.shared.auth import require
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/admin")


# 역할 묶음 (12/18 역할 체계): 업무 · 리더 · 조회 · 시스템 · 포털
ROLE_GROUPS = ("업무", "리더", "조회", "시스템", "포털")
SYSTEM_ROLES = ("sysadmin", "masterdata_admin", "portal_admin")
# 업무 역할을 고르면 미리 체크하는 조회 역할 (저장 전에 뺄 수 있다)
DEFAULT_VIEWS: dict[str, tuple[str, ...]] = {
    "sales": ("view_design", "view_production"),
    "design": ("view_sales", "view_production"),
    "design_die": ("view_sales", "view_production"),
    "design_output": ("view_sales", "view_production"),
    "planning": ("view_sales", "view_design", "view_management"),
    "floor": ("view_production",),
    "shipping": ("view_production",),
    "management": ("view_production",),
    "finance": ("view_sales", "view_production", "view_management"),
}


def role_group(role: Any) -> str:
    if role.scope == "portal":
        return "포털"
    if role.code in SYSTEM_ROLES:
        return "시스템"
    if role.code.startswith("view_"):
        return "조회"
    if role.code.endswith("_lead"):
        return "리더"
    return "업무"


def grouped_roles(roles: list[Any]) -> list[tuple[str, list[Any]]]:
    out = [(g, [r for r in roles if role_group(r) == g]) for g in ROLE_GROUPS]
    return [(g, rs) for g, rs in out if rs]


@router.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request,
    db: DB,
    _auth: AuthInfo = Depends(require(ADMIN_SETTINGS)),
) -> Response:
    return render(
        templates,
        request,
        "admin/settings.html",
        {
            "page_title": "운영 설정",
            "groups": setting_form.grouped(db),
            "show": setting_form.show,
            "formats": numbering.current_formats(db),
            "field_labels": numbering.field_labels,
            "spec_labels": numbering.SPEC_LABELS,
        },
    )


def _setting(key: str) -> setting.SettingDef[Any]:
    if key not in setting.REGISTRY:
        raise NotFoundError("없는 설정이에요.")
    return setting.REGISTRY[key]


@router.get("/settings/{key}", response_class=HTMLResponse)
def setting_page(
    request: Request,
    key: str,
    db: DB,
    _auth: AuthInfo = Depends(require(ADMIN_SETTINGS)),
) -> Response:
    d = _setting(key)
    value = setting.get(db, d)
    logs = setting.history(db, d)
    actors = {h.actor_user_id for h in logs if h.actor_user_id}
    names = db.scalars(select(AppUser).where(AppUser.id.in_(actors)))
    return render(
        templates,
        request,
        "admin/setting_detail.html",
        {
            "page_title": d.label,
            "d": d,
            "h": setting_form.hint(d),
            "kind": setting_form.kind(d),
            "value": value,
            "token": setting_form.token(d, value),
            "changed": db.get(setting.SettingRow, key) is not None,
            "picked": setting_form.split(value) if isinstance(value, str) else [],
            "show": setting_form.show,
            "history": logs,
            "names": {u.id: u.name for u in names},
        },
    )


@router.post("/settings/{key}")
async def change_setting(
    request: Request,
    key: str,
    db: DB,
    _auth: AuthInfo = Depends(require(ADMIN_SETTINGS)),
) -> Response:
    d = _setting(key)
    form = await request.form()
    note = str(form.get("note") or "")
    if form.get("token") != setting_form.token(d, setting.get(db, d)):
        raise ConflictError("그 사이 다른 사람이 이 설정을 바꿨어요.", "새로 고쳐 확인해 주세요.")
    if form.get("action") == "reset":
        setting.change(db, d, d.default, note, to_default=True)
    else:
        setting.change(db, d, setting_form.parse(d, form), note)
    return flash_redirect(f"/admin/settings/{key}", "saved")


# ================================================================ 역할


@router.get("/roles", response_class=HTMLResponse)
def roles_page(
    request: Request, db: DB, _auth: AuthInfo = Depends(require(ADMIN_USERS))
) -> Response:
    return render(
        templates,
        request,
        "admin/roles.html",
        {
            "page_title": "역할·권한",
            "roles": svc.list_roles(db),
            "scopes": svc.SCOPES,
            "groups": svc.grouped("erp") + svc.grouped("portal"),
            "role_group": role_group,
        },
    )


@router.post("/roles/new")
def create_role(
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    _auth: AuthInfo = Depends(require(ADMIN_USERS)),
) -> Response:
    role = svc.create_role(
        db,
        data.get("code", ""),
        data.get("name", ""),
        data.get("scope") or "erp",
        data.get("description"),
        copy_from=data.get("copy_from") or None,
    )
    return flash_redirect(f"/admin/roles/{role.code}", "created")


@router.get("/roles/{code}", response_class=HTMLResponse)
def role_detail(
    request: Request, code: str, db: DB, _auth: AuthInfo = Depends(require(ADMIN_USERS))
) -> Response:
    role = svc.get_role(db, code)
    rows, patterns, unknown = svc.grant_table(db, role)
    return render(
        templates,
        request,
        "admin/role_detail.html",
        {
            "page_title": role.name,
            "role": role,
            "rows": rows,
            "patterns": patterns,
            "unknown": unknown,
            "members": svc.role_members(db, code),
            "history": svc.role_history(db, code),
            "scopes": svc.SCOPES,
        },
    )


@router.post("/roles/{code}")
def update_role(
    code: str,
    db: DB,
    name: str = Form(""),
    description: str | None = Form(None),
    _auth: AuthInfo = Depends(require(ADMIN_USERS)),
) -> Response:
    svc.update_role(db, svc.get_role(db, code), name, description)
    return flash_redirect(f"/admin/roles/{code}", "saved")


@router.post("/roles/{code}/permissions")
async def set_role_permissions(
    request: Request,
    code: str,
    db: DB,
    _auth: AuthInfo = Depends(require(ADMIN_USERS)),
) -> Response:
    form = await request.form()
    codes = [str(v) for v in form.getlist("perm")]
    svc.set_role_permissions(db, svc.get_role(db, code), codes, str(form.get("patterns") or ""))
    return flash_redirect(f"/admin/roles/{code}", "saved")


@router.post("/roles/{code}/{action}")
def role_action(
    code: str, action: str, db: DB, _auth: AuthInfo = Depends(require(ADMIN_USERS))
) -> Response:
    role = svc.get_role(db, code)
    match action:
        case "activate" | "deactivate":
            svc.set_role_active(db, role, action == "activate")
        case _:
            raise NotFoundError("없는 동작이에요.")
    return flash_redirect(f"/admin/roles/{code}", f"{action}d")


@router.get("/permissions/{code}", response_class=HTMLResponse)
def permission_holders(
    request: Request, code: str, db: DB, _auth: AuthInfo = Depends(require(ADMIN_USERS))
) -> Response:
    role_rows, users = svc.holders(db, code)
    perm = svc.load_registry()[code]
    return render(
        templates,
        request,
        "admin/permission.html",
        {"page_title": perm.label, "perm": perm, "role_rows": role_rows, "users": users},
    )


# ================================================================ 사용자
# 포털관리자 (admin.portal_users, 12/18): 포털(협력사) 계정만 보고 만들고 고친다.

USER_ADMIN_DEP = Depends(require(ADMIN_USERS, ADMIN_PORTAL_USERS))


def portal_only(auth: AuthInfo) -> bool:
    return not auth.can(ADMIN_USERS)


def _check_kind(auth: AuthInfo, kind: str) -> None:
    if portal_only(auth) and kind != "partner":
        raise ForbiddenError("포털관리자는 포털(협력사) 계정만 관리해요.")


def _user(db: Any, auth: AuthInfo, user_id: int) -> Any:
    user = svc.get_user(db, user_id)
    _check_kind(auth, user.kind)
    return user


def _partners(db: Any) -> list[Partner]:
    return list(
        db.scalars(select(Partner).where(Partner.is_active.is_(True)).order_by(Partner.code))
    )


@router.get("/users", response_class=HTMLResponse)
def users_page(
    request: Request,
    db: DB,
    q: str | None = None,
    kind: str | None = None,
    active: str | None = None,
    dept: str | None = None,
    auth: AuthInfo = USER_ADMIN_DEP,
) -> Response:
    kinds = _kinds(auth)
    if kind not in kinds:
        kind = next(iter(kinds)) if len(kinds) == 1 else None
    if dept not in svc.DEPARTMENTS:
        dept = None
    users = svc.list_users(db, q, kind, active, dept)
    roles = [r for r, _, _ in svc.list_roles(db)]
    return render(
        templates,
        request,
        "admin/users.html",
        {
            "page_title": "사용자",
            "users": users,
            "q": q or "",
            "kind": kind or "",
            "active": active or "",
            "kinds": kinds,
            "dept": dept or "",
            "departments": svc.DEPARTMENTS,
            "role_names": {r.code: r.name for r in roles},
            "role_groups_of": {r.code: role_group(r) for r in roles},
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


def _kinds(auth: AuthInfo) -> dict[str, str]:
    if portal_only(auth):
        return {"partner": svc.USER_KINDS["partner"]}
    return svc.USER_KINDS


def _new_user_page(
    request: Request,
    db: Any,
    auth: AuthInfo,
    values: dict[str, Any] | None = None,
    roles_checked: list[str] | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    roles = [r for r, _, _ in svc.list_roles(db) if r.is_active]
    if portal_only(auth):
        roles = [r for r in roles if r.scope == "portal"]
    return render(
        templates,
        request,
        "admin/user_new.html",
        {
            "page_title": "사용자 등록",
            "values": values or {"kind": "partner" if portal_only(auth) else "internal"},
            "roles_checked": roles_checked or [],
            "roles": roles,
            "role_groups": grouped_roles(roles),
            "default_views": DEFAULT_VIEWS,
            "partners": _partners(db),
            "kinds": _kinds(auth),
            "departments": svc.DEPARTMENTS,
            "error": error,
        },
        status_code=status_code,
    )


@router.get("/users/new", response_class=HTMLResponse)
def new_user(request: Request, db: DB, auth: AuthInfo = USER_ADMIN_DEP) -> Response:
    return _new_user_page(request, db, auth)


@router.post("/users/new")
async def create_user(request: Request, db: DB, auth: AuthInfo = USER_ADMIN_DEP) -> Response:
    form = await request.form()
    values = {k: str(v) for k, v in form.items() if k != "role"}
    roles = [str(v) for v in form.getlist("role")]
    _check_kind(auth, values.get("kind") or "internal")
    partner_id = None
    if values.get("kind") == "partner" and values.get("partner_id"):
        try:
            partner_id = int(values["partner_id"])
        except ValueError:
            partner_id = None
    try:
        user = svc.add_user(
            db,
            values.get("login", ""),
            values.get("name", ""),
            values.get("password", ""),
            kind=values.get("kind") or "internal",
            partner_id=partner_id,
            roles=roles,
            email=values.get("email"),
            phone=values.get("phone"),
            employee_no=values.get("employee_no"),
            barochannel_use=bool(values.get("barochannel_use")),
            department=values.get("department"),
        )
    except BusinessError as e:
        values.pop("password", None)
        return _new_user_page(request, db, auth, values, roles, e.display(), status_code=422)
    return flash_redirect(f"/admin/users/{user.id}", "created")


@router.get("/users/{user_id}", response_class=HTMLResponse)
def user_detail(
    request: Request, user_id: int, db: DB, auth: AuthInfo = USER_ADMIN_DEP
) -> Response:
    user = _user(db, auth, user_id)
    scope = svc.KIND_SCOPE[user.kind]
    all_roles = [r for r, _, _ in svc.list_roles(db)]
    user_roles = svc.user_role_codes(user)
    return render(
        templates,
        request,
        "admin/user_detail.html",
        {
            "page_title": user.name,
            "user": user,
            "partner": db.get(Partner, user.partner_id) if user.partner_id else None,
            "kinds": svc.USER_KINDS,
            "roles": [r for r in all_roles if r.scope == scope],
            "role_groups": grouped_roles([r for r in all_roles if r.scope == scope]),
            "default_views": DEFAULT_VIEWS,
            "user_roles": user_roles,
            # 머리말에 부서와 리더 역할을 보여 준다 (12/23)
            "lead_roles": [
                r for r in all_roles if r.code in user_roles and role_group(r) == "리더"
            ],
            "departments": svc.DEPARTMENTS,
            "effective": svc.effective_permissions(db, user),
            "history": svc.user_history(db, user.id),
            "is_me": user.id == auth.user_id,
            # 접속·잠금 (12/23 묶음 4)
            "live": [r for r in svc.live_sessions(db) if r.user.id == user.id],
            "locked": bool(user.locked_until and user.locked_until > clock.now()),
            "me_session": auth.session_id,
        },
    )


@router.post("/users/{user_id}")
def update_user(
    user_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = USER_ADMIN_DEP,
) -> Response:
    user = _user(db, auth, user_id)
    # 바로채널 사용 여부는 협력사 계정 화면에만 있다 (체크 안 하면 값이 오지 않음)
    baro = bool(data.get("barochannel_use")) if user.kind == "partner" else None
    svc.update_user(db, user, data, barochannel_use=baro)
    return flash_redirect(f"/admin/users/{user_id}", "saved")


@router.post("/users/{user_id}/roles")
async def set_user_roles(
    request: Request, user_id: int, db: DB, auth: AuthInfo = USER_ADMIN_DEP
) -> Response:
    form = await request.form()
    svc.set_user_roles(db, _user(db, auth, user_id), [str(v) for v in form.getlist("role")])
    return flash_redirect(f"/admin/users/{user_id}", "saved")


@router.post("/users/{user_id}/password")
def reset_password(
    user_id: int,
    db: DB,
    password: str = Form(""),
    auth: AuthInfo = USER_ADMIN_DEP,
) -> Response:
    svc.reset_password(db, _user(db, auth, user_id), password)
    return flash_redirect(f"/admin/users/{user_id}", "password_reset")


@router.post("/users/{user_id}/{action}")
def user_action(
    user_id: int, action: str, db: DB, back: str = Form(""), auth: AuthInfo = USER_ADMIN_DEP
) -> Response:
    user = _user(db, auth, user_id)
    to = "/admin/sessions" if back == "sessions" else f"/admin/users/{user_id}"
    if action in ("activate", "deactivate"):
        svc.set_user_active(db, user, action == "activate")
        return flash_redirect(to, f"{action}d")
    if action == "unlock":  # 로그인 실패 잠금 풀기 (12/23 묶음 4)
        svc.unlock(db, user)
        return flash_redirect(to, "account_unlocked")
    if action == "logout":  # 그 사람의 모든 화면 로그아웃
        svc.logout_everywhere(db, user, auth.session_id)
        return flash_redirect(to, "logged_out")
    raise NotFoundError("없는 동작이에요.")


# ================================================================ 접속 현황 (12/23 묶음 4)

SESSION_APPS = {"erp": "ERP", "portal": "포털"}


@router.get("/sessions", response_class=HTMLResponse)
def sessions_page(
    request: Request, db: DB, app: str = "", q: str = "", auth: AuthInfo = USER_ADMIN_DEP
) -> Response:
    """지금 접속한 사람·기기·IP·마지막 사용, 로그아웃시키기, 잠금 풀기. ERP와 포털 따로."""
    only_portal = portal_only(auth)
    app = "portal" if only_portal else (app if app in SESSION_APPS else "")
    rows = svc.live_sessions(db, app or None, q=q.strip())
    counts = {k: sum(1 for r in svc.live_sessions(db, k)) for k in SESSION_APPS}
    partners = {
        p.id: p
        for p in db.scalars(
            select(Partner).where(
                Partner.id.in_({r.user.partner_id for r in rows if r.user.partner_id})
            )
        )
    }
    return render(
        templates,
        request,
        "admin/sessions.html",
        {
            "page_title": "접속 현황",
            "rows": rows,
            "app": app,
            "q": q,
            "apps": SESSION_APPS,
            "counts": counts,
            "people": len({r.user.id for r in rows}),
            "partners": partners,
            "locked": svc.locked_users(db, "partner" if only_portal else None),
            "only_portal": only_portal,
            "me": auth.session_id,
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


@router.post("/sessions/{session_id}/logout")
def logout_session(session_id: int, db: DB, auth: AuthInfo = USER_ADMIN_DEP) -> Response:
    sess = svc.get_session(db, session_id)
    _user(db, auth, sess.user_id)  # 포털관리자는 포털 계정만
    svc.force_logout(db, sess, auth.session_id)
    return flash_redirect("/admin/sessions", "logged_out")
