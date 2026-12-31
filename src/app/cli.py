"""개발·운영 명령.

uv run goodpackerp erp | portal | worker
uv run goodpackerp create-user <아이디> <이름> --role sysadmin [--partner-id N]
uv run goodpackerp seed-demo   # 설계서 예시 기준정보 (고객 00105 …) + 견적·디자인·발주서
uv run goodpackerp seed-demo --master   # 기준정보만 (견적·발주서·생산·외주·발주 없음)
uv run goodpackerp reset-demo --master --yes   # 개발 DB를 비우고 데모 다시 (계정·역할은 남김)
uv run goodpackerp seed-base   # 기준정보 넣기 + 확정 단가 적용 (배포 때 자동, 두 번 해도 같음)
uv run goodpackerp reset-base --yes   # 모두 비우고 기준정보만 넣기 (계정·권한·설정은 남김)
uv run goodpackerp reset-sales --yes   # 영업부터 진행된 데이터만 비우기 (기준정보·계정은 남김)
uv run goodpackerp reset-sales --products --yes   # + 완제품·구성품·디자인·판 구성·목형까지
uv run goodpackerp recalc-plates   # 모든 판의 시트·칼사이즈 면적, 사용률, 총 조, 배부 비율 다시
"""

import argparse
import getpass
import sys
from typing import Any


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
    import app.core.models  # noqa: F401  모든 테이블 등록 (app_user → partner FK 해석)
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


def _seed(db: Any, master: bool) -> list[str]:
    from app.domain.costing.demo import seed_costing_demo
    from app.domain.masterdata.catalog_demo import seed_catalog_demo
    from app.domain.masterdata.demo import seed_demo
    from app.domain.mes.demo import seed_mes_demo
    from app.domain.production.demo import seed_production_demo
    from app.domain.production.plan_demo import seed_equipment_demo, seed_planning_demo
    from app.domain.progress.demo import seed_progress_demo
    from app.domain.progress.recent_demo import seed_recent_demo
    from app.domain.sales.demo import seed_product_demo, seed_sales_demo

    log = seed_demo(db)
    if master:  # 기준정보만: 품목 확정·판 구성 확정·디자인 버전·인쇄기
        log += seed_product_demo(db) + seed_equipment_demo(db)
        return log + seed_catalog_demo(db)  # 고객 3곳·생산 유형·판 구성 모양 (12/17)
    log += seed_sales_demo(db)  # 기준정보가 이미 있어도 견적·발주서가 없으면 넣는다
    log += seed_production_demo(db)  # 발주서 확정 → Job·발주 (M3)
    log += seed_planning_demo(db)  # 인쇄기·작업지시·인쇄 계획 (M4)
    log += seed_mes_demo(db)  # 외주 발주 (M5)
    log += seed_costing_demo(db)  # 두 번째 발주서 끝까지 → 출하·정산 (M6)
    log += seed_catalog_demo(db)  # 고객 3곳·생산 유형·판 구성 모양 (12/17), 데모 흐름 뒤에
    log += seed_progress_demo(db)  # 식품·전자 견적·발주서 단계별 3건씩 (12/18, 진행 현황)
    log += seed_recent_demo(db)  # 발주서 비고·게시판·생산 뒤 리비전 (12/26)
    return log


def _seed_demo(master: bool) -> None:
    import app.core.models  # noqa: F401  모든 테이블 등록 (FK 해석)
    from app.core.config import get_settings
    from app.core.db import SessionLocal

    if get_settings().env not in ("dev", "demo", "staging"):
        sys.exit("개발·시연·테스트 서버에서만 쓸 수 있어요 (GP_ENV).")
    with SessionLocal.begin() as db:  # 작업자 = system
        log = _seed(db, master)
    print("\n".join(log) if log else "이미 데모 데이터가 있어요 (고객 00105, 견적, Job).")


def _reset_demo(master: bool, yes: bool) -> None:
    """개발 DB를 비우고 데모를 다시 넣는다. 계정은 남기고, 협력사 포털 계정은 이름이 같은
    협력사에 다시 잇는다 (없으면 그 계정은 사용 중지)."""
    from sqlalchemy import text

    import app.core.models  # noqa: F401
    from app.core import numbering
    from app.core.config import get_settings
    from app.core.db import SessionLocal
    from app.domain.reset import relink_portal, wipe_all

    if get_settings().env not in ("dev", "demo", "staging"):
        sys.exit("개발·시연·테스트 서버에서만 쓸 수 있어요 (GP_ENV).")
    if not yes:
        sys.exit("데이터를 모두 지워요. 맞으면 --yes 를 붙여 주세요.")
    with SessionLocal.begin() as db:
        # 사람이 직접 넣은 고객(작업자 있음)은 남긴다: 데모 고객 00105는 시스템이 넣는다
        cols = (
            "code, name, biz_no, phone, address, legacy_code, tax_type, tax_issue, "
            "payment_terms, closing_day, is_active, note"
        )
        # 그 고객의 담당·납품 주소·계좌·관리 담당도 같이 남긴다 (12/21)
        parts = {
            "customer_contact": "name, duty, phone, email, note",
            "customer_address": "kind, address, contact_name, phone, forklift, max_truck_ton, "
            "lunch_start, lunch_end, receive_start, receive_end, note",
            "customer_account": "bank, account_no, holder, note",
            "customer_manager": "user_id",
        }
        for t, part_cols in parts.items():
            db.execute(
                text(
                    f"CREATE TEMP TABLE keep_{t} ON COMMIT DROP AS SELECT x.id AS old_id, "
                    f"c.code AS customer_code, x.{part_cols.replace(', ', ', x.')}, "
                    f"x.created_by, x.created_at FROM {t} x "
                    "JOIN customer c ON c.id = x.customer_id "
                    "WHERE c.created_by IS NOT NULL"
                )
            )
        db.execute(
            text(
                f"CREATE TEMP TABLE keep_customer ON COMMIT DROP AS SELECT {cols}, created_by, "
                "created_at FROM customer WHERE created_by IS NOT NULL"
            )
        )
        cleared, links = wipe_all(db)
        log = _seed(db, master)
        db.flush()
        kept = (
            db.execute(
                text(
                    f"INSERT INTO customer ({cols}, created_by, created_at) "
                    f"SELECT {cols}, created_by, created_at FROM keep_customer "
                    "WHERE code NOT IN (SELECT code FROM customer) RETURNING code"
                )
            )
            .scalars()
            .all()
        )
        for t, part_cols in parts.items():
            db.execute(
                text(
                    f"INSERT INTO {t} (customer_id, {part_cols}, created_by, created_at) "
                    f"SELECT c.id, k.{part_cols.replace(', ', ', k.')}, "
                    f"k.created_by, k.created_at FROM keep_{t} k "
                    "JOIN customer c ON c.code = k.customer_code "
                    "WHERE k.customer_code = ANY(:codes) ORDER BY k.old_id"
                ),
                {"codes": list(kept)},
            )
        for code in kept:
            log.append(f"직접 등록한 고객 {code} 남김")
            if code.isdigit():
                numbering.ensure_at_least(db, "customer", int(code))
        log += relink_portal(db, links)
    print(f"비운 테이블 {cleared}개")
    print("\n".join(log))


def _seed_base() -> None:
    """기준정보 넣기 (12/31): 협력사·원지·원단·단가. 운영에서도 쓴다. 있는 것은 그대로 둔다.
    원지·원단 표준 단가·사내 공정 단가는 확정본이 바뀌었으면 바꾼다 (배포 때 migrate가 실행)."""
    import app.core.models  # noqa: F401  모든 테이블 등록 (FK 해석)
    from app.core.db import SessionLocal
    from app.domain.masterdata.base_seed import apply_prices, seed_base

    with SessionLocal.begin() as db:
        log = seed_base(db)
        log += apply_prices(db)
    print("\n".join(log) if log else "기준정보가 이미 모두 있어요.")


def _reset_base(yes: bool) -> None:
    """모두 비우고 기준정보만 넣는다 (12/31). 고객·데모는 없다. 계정·권한·운영 설정은 남긴다."""
    import app.core.models  # noqa: F401  모든 테이블 등록 (FK 해석)
    from app.core.config import get_settings
    from app.core.db import SessionLocal
    from app.domain.masterdata.base_seed import apply_prices, seed_base
    from app.domain.reset import relink_portal, wipe_all

    if get_settings().env not in ("dev", "demo", "staging"):
        sys.exit("개발·시연·테스트 서버에서만 쓸 수 있어요 (GP_ENV).")
    if not yes:
        sys.exit("직접 등록한 고객까지 데이터를 모두 지워요. 맞으면 --yes 를 붙여 주세요.")
    with SessionLocal.begin() as db:
        cleared, links = wipe_all(db)
        log = seed_base(db)
        log += apply_prices(db)
        log += relink_portal(db, links)
    print(f"비운 테이블 {cleared}개")
    print("\n".join(log))


def _reset_sales(yes: bool, products: bool = False) -> None:
    """영업부터 진행된 데이터만 비운다 (12/22). 기준정보·판 구성·금형 대장·계정은 남긴다."""
    import app.core.models  # noqa: F401  모든 테이블 등록 (FK 해석)
    from app.core.config import get_settings
    from app.core.db import SessionLocal
    from app.domain.reset import clear_products, clear_sales_data

    if get_settings().env not in ("dev", "demo", "staging"):
        sys.exit("개발·시연·테스트 서버에서만 쓸 수 있어요 (GP_ENV).")
    if not yes:
        sys.exit(
            "견적·디자인·발주서·생산·발주·재고·출하·정산 데이터를 지워요. 맞으면 --yes 를 붙여요."
        )
    with SessionLocal.begin() as db:
        log = clear_products(db) if products else clear_sales_data(db)
    print("\n".join(log))


def _recalc_plates() -> None:
    """모든 판의 면적·사용률·총 조·배부 비율을 다시 계산한다 (12/28). 앞서 품목 화면에서 고친
    판 사양이나 같은 판 구성품 넣기·빼기가 반영되지 않았던 판을 바로잡는다. 여러 번 해도 같다."""
    from sqlalchemy import select

    import app.core.models  # noqa: F401  모든 테이블 등록 (item → unit 같은 FK 해석)
    from app.core.db import SessionLocal
    from app.domain.masterdata import service as md
    from app.domain.masterdata.models import Layout

    def snap(lay: Any) -> tuple[Any, ...]:
        lines = sorted(
            (ln.item_id, ln.up, ln.allocation_ratio, ln.compare_ratio) for ln in lay.lines
        )
        return (lay.sheet_area, lay.effective_area, lay.utilization, lay.total_up, lines)

    changed: list[str] = []
    total = 0
    with SessionLocal.begin() as db:
        for lay in db.scalars(select(Layout).order_by(Layout.id)):
            total += 1
            before = snap(lay)
            md.recalc_layout(db, lay)
            if snap(lay) != before:
                changed.append(lay.code)
    print(f"판 {total}개 중 {len(changed)}개를 다시 계산했어요.")
    if changed:
        print(", ".join(changed))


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

    sd = sub.add_parser(
        "seed-demo", help="설계서 예시 기준정보·견적·발주서·Job·발주·인쇄 계획 넣기"
    )
    sd.add_argument("--master", action="store_true", help="기준정보만 (견적·발주서·생산 없음)")
    rd = sub.add_parser("reset-demo", help="개발 DB를 비우고 데모 다시 넣기 (계정·역할은 남김)")
    rd.add_argument("--master", action="store_true", help="기준정보만 (견적·발주서·생산 없음)")
    rd.add_argument("--yes", action="store_true", help="지우는 것에 동의")
    sub.add_parser(
        "seed-base", help="기준정보 넣기 (있는 것은 그대로) + 확정 단가가 바뀌었으면 적용"
    )
    rb = sub.add_parser(
        "reset-base", help="모두 비우고 기준정보만 넣기 (계정·권한·운영 설정은 남김)"
    )
    rb.add_argument("--yes", action="store_true", help="지우는 것에 동의")
    rs = sub.add_parser(
        "reset-sales",
        help="영업부터 진행된 데이터만 비우기 (기준정보·판 구성·금형 대장·계정은 남김)",
    )
    rs.add_argument(
        "--products", action="store_true", help="완제품·구성품·디자인·판 구성·목형까지 비우기"
    )
    rs.add_argument("--yes", action="store_true", help="지우는 것에 동의")
    sub.add_parser("recalc-plates", help="모든 판의 면적·사용률·총 조·배부 비율 다시 계산")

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
            _seed_demo(args.master)
        case "reset-demo":
            _reset_demo(args.master, args.yes)
        case "seed-base":
            _seed_base()
        case "reset-base":
            _reset_base(args.yes)
        case "reset-sales":
            _reset_sales(args.yes, args.products)
        case "recalc-plates":
            _recalc_plates()
