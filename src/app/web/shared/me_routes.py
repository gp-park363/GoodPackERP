"""내 정보: 본인 연락처 수정·비밀번호 변경 (내부 ERP·포털 공용, 12/21).

권한 없이 로그인만 하면 쓴다. 대상은 언제나 로그인한 본인이고(주소에 사용자 ID가 없다),
본인이 바꿀 수 있는 값은 연락처와 비밀번호뿐이다. 이름·사원번호·역할은 관리 → 사용자에서 바꾼다.
"""

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from jinja2_fragments.fastapi import Jinja2Blocks
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.auth import admin as svc
from app.core.auth.models import Role, UserRole
from app.core.auth.service import (
    MIN_PASSWORD_LENGTH,
    AppName,
    AuthInfo,
    change_own_password,
)
from app.core.errors import BusinessError
from app.domain.masterdata.models import Partner
from app.web.shared.auth import current_auth
from app.web.shared.auth_routes import Landing, home_landing
from app.web.shared.deps import DB
from app.web.shared.templating import render


def make_me_router(
    app: AppName, templates: Jinja2Blocks, landing: Landing = home_landing
) -> APIRouter:
    router = APIRouter()

    def page(
        request: Request,
        db: Session,
        auth: AuthInfo,
        *,
        contact: dict[str, str] | None = None,
        contact_error: str | None = None,
        password_error: str | None = None,
    ) -> Response:
        user = svc.get_user(db, auth.user_id)
        roles = db.scalars(
            select(Role.name)
            .join(UserRole, UserRole.role_code == Role.code)
            .where(UserRole.user_id == user.id, Role.is_active.is_(True))
            .order_by(Role.sort_order)
        ).all()
        return render(
            templates,
            request,
            "me.html",
            {
                "page_title": "비밀번호 바꾸기" if user.must_change_password else "내 정보",
                "nav": "me",
                "user": user,
                "partner": db.get(Partner, user.partner_id) if user.partner_id else None,
                "roles": roles,
                "contact": contact or {"phone": user.phone or "", "email": user.email or ""},
                "contact_error": contact_error,
                "password_error": password_error,
                "min_length": MIN_PASSWORD_LENGTH,
            },
            status_code=422 if contact_error or password_error else 200,
        )

    @router.get("/me")
    def me(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
        return page(request, db, auth)

    @router.post("/me")
    def save_contact(
        request: Request,
        db: DB,
        phone: str = Form(""),
        email: str = Form(""),
        auth: AuthInfo = Depends(current_auth),
    ) -> Response:
        if auth.must_change_password:
            return RedirectResponse("/me", status_code=303)
        values = {"phone": phone.strip(), "email": email.strip()}
        if values["email"] and "@" not in values["email"]:
            return page(
                request, db, auth, contact=values, contact_error="이메일 주소를 확인해 주세요."
            )
        svc.update_user(db, svc.get_user(db, auth.user_id), dict(values))
        return RedirectResponse("/me?msg=saved", status_code=303)

    @router.get("/me/password")
    def password_page() -> Response:
        """오류가 난 폼 주소에서 새로고침한 경우."""
        return RedirectResponse("/me", status_code=303)

    @router.post("/me/password")
    def change_password(
        request: Request,
        db: DB,
        current: str = Form(""),
        password: str = Form(""),
        confirm: str = Form(""),
        auth: AuthInfo = Depends(current_auth),
    ) -> Response:
        user = svc.get_user(db, auth.user_id)
        first = user.must_change_password  # 첫 로그인: 바꾸면 앱의 첫 화면으로
        try:
            change_own_password(
                db, user, current, password, confirm, app=app, session_id=auth.session_id
            )
        except BusinessError as e:
            db.commit()  # 실패 횟수·잠금·감사 로그는 남긴다
            return page(request, db, auth, password_error=e.display())
        to = landing(request, db, user.id) if first else "/me"
        return RedirectResponse(f"{to}?msg=password_changed", status_code=303)

    return router
