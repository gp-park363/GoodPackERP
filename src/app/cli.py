"""개발·운영 명령.

uv run goodpackerp erp | portal | worker
uv run goodpackerp create-user <아이디> <이름> --role sysadmin [--partner-id N]
uv run goodpackerp seed-demo   # 설계서 예시 기준정보 (고객 00105 …) + 견적·디자인·수주
"""

import argparse
import getpass
import sys


def _serve(target: str) -> None:
    import uvicorn

    from app.core.config import get_settings

    port = {"erp": 8100, "portal": 8200}[target]
    uvicorn.run(f"app.web.{target}.main:app", host=get_settings().bind_host, port=port, reload=True)


def _worker() -> None:
    from app.worker import app as worker_app

    with worker_app.open():
        worker_app.run_worker()


def _create_user(args: argparse.Namespace) -> None:
    from app.core.auth.service import create_user
    from app.core.db import SessionLocal
    from app.core.errors import BusinessError

    password = args.password or getpass.getpass("비밀번호: ")
    if not args.password and password != getpass.getpass("비밀번호 확인: "):
        sys.exit("비밀번호가 서로 달라요.")
    try:
        with SessionLocal.begin() as db:
            if args.partner:
                from sqlalchemy import select

                import app.core.models  # noqa: F401
                from app.domain.masterdata.models import Partner

                p = db.scalar(select(Partner).where(Partner.code == args.partner))
                if p is None:
                    sys.exit(f"협력사 {args.partner}이(가) 없어요.")
                args.partner_id = p.id
            user = create_user(
                db,
                args.login,
                args.name,
                password,
                kind="partner" if args.partner_id else "internal",
                partner_id=args.partner_id,
                roles=args.role,
            )
            print(f"만들었어요: {user.login} (id={user.id}, 역할={', '.join(args.role) or '없음'})")
    except BusinessError as e:
        sys.exit(e.display())


def _seed_demo() -> None:
    import app.core.models  # noqa: F401  모든 테이블 등록 (FK 해석)
    from app.core.db import SessionLocal
    from app.domain.costing.demo import seed_costing_demo
    from app.domain.masterdata.demo import seed_demo
    from app.domain.mes.demo import seed_mes_demo
    from app.domain.production.demo import seed_production_demo
    from app.domain.production.plan_demo import seed_planning_demo
    from app.domain.sales.demo import seed_sales_demo

    with SessionLocal.begin() as db:  # 작업자 = system
        log = seed_demo(db)
        log += seed_sales_demo(db)  # 기준정보가 이미 있어도 견적·수주가 없으면 넣는다
        log += seed_production_demo(db)  # 수주 확정 → Job·발주 (M3)
        log += seed_planning_demo(db)  # 인쇄기·작업지시·인쇄 계획 (M4)
        log += seed_mes_demo(db)  # 외주 발주 (M5)
        log += seed_costing_demo(db)  # 두 번째 수주 끝까지 → 출하·정산 (M6)
    print("\n".join(log) if log else "이미 데모 데이터가 있어요 (고객 00105, 견적, Job).")


def main() -> None:
    parser = argparse.ArgumentParser(prog="goodpackerp")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("erp", help="내부 ERP 개발 서버 (8100)")
    sub.add_parser("portal", help="협력사 포털 개발 서버 (8200)")
    sub.add_parser("worker", help="작업 큐 워커")
    cu = sub.add_parser("create-user", help="사용자 만들기")
    cu.add_argument("login")
    cu.add_argument("name")
    cu.add_argument("--role", action="append", default=[], help="역할 코드 (여러 번 가능)")
    cu.add_argument("--partner-id", type=int, help="협력사 사용자면 협력사 ID")
    cu.add_argument("--partner", help="협력사 사용자면 협력사 코드 (예: V0004)")
    cu.add_argument("--password", help="생략하면 입력을 받는다 (스크립트용)")

    sub.add_parser("seed-demo", help="설계서 예시 기준정보·견적·수주·Job·발주·인쇄 계획 넣기")

    args = parser.parse_args()
    cmd = args.cmd or "erp"  # 인자 없이 실행하면 내부 ERP
    match cmd:
        case "erp" | "portal":
            _serve(cmd)
        case "worker":
            _worker()
        case "create-user":
            _create_user(args)
        case "seed-demo":
            _seed_demo()
