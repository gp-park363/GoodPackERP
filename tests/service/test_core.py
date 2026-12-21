import io
import threading
import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core import audit, files, notify, numbering, setting, units
from app.core.auth.service import create_user
from app.core.config import get_settings
from app.core.context import Actor, acting_as
from app.core.db import SessionLocal

pytestmark = pytest.mark.db


# ---------------------------------------------------------------- 채번


def test_next_number_increments_per_key(db: Session) -> None:
    d = date(2026, 11, 26)
    assert numbering.next_number(db, "sales_order", date=d) == "SO-20261126-001"
    assert numbering.next_number(db, "sales_order", date=d) == "SO-20261126-002"
    assert numbering.next_number(db, "sales_order", date=date(2026, 11, 27)) == "SO-20261127-001"
    so = "SO-20261126-001"
    assert numbering.next_number(db, "job", order_no=so) == f"{so}-J01"
    assert numbering.next_number(db, "job", order_no=so) == f"{so}-J02"


def test_format_override_from_db(db: Session) -> None:
    """형식이 바뀌어도(미결 28) 재배포 없이 DB 값으로 바뀐다."""
    numbering.set_format(db, "sales_order", "SO{date:%y%m%d}{seq:04d}", "{date:%y%m%d}", "가정")
    db.flush()
    assert numbering.next_number(db, "sales_order", date=date(2026, 12, 1)) == "SO2612010001"


def test_given_seq_does_not_consume_sequence(db: Session) -> None:
    """리비전 올리기: 일련은 기존 값을 그대로 쓴다."""
    code = numbering.next_number(db, "item.F", customer="00105", structure="CB", seq=23, rev=1)
    assert code == "F001050002301"
    assert numbering.next_number(db, "item.F", customer="00105", structure="CB", rev=0) == (
        "F001050000100"
    )


def test_concurrent_sequence_is_serialized() -> None:
    """동시에 채번해도 번호가 겹치지 않는다 (행 잠금)."""
    scope = f"test-{uuid.uuid4().hex[:8]}"
    results: list[int] = []
    first_done = threading.Event()

    def worker(wait: bool) -> None:
        with SessionLocal.begin() as s:
            results.append(numbering.next_value(s, scope, "k"))
            if wait:
                first_done.set()
                threading.Event().wait(0.3)  # 잠금을 잡은 채로 잠시 대기

    t1 = threading.Thread(target=worker, args=(True,))
    t1.start()
    first_done.wait()
    t2 = threading.Thread(target=worker, args=(False,))
    t2.start()
    t1.join()
    t2.join()
    try:
        assert sorted(results) == [1, 2]
    finally:
        with SessionLocal.begin() as s:
            s.execute(
                delete(numbering.NumberSequence).where(numbering.NumberSequence.scope == scope)
            )


# ---------------------------------------------------------------- 운영 규칙값


def test_setting_default_override_reset(db: Session) -> None:
    d = setting.PREP_BUFFER_DAYS
    assert setting.get(db, d) == Decimal("0.5")
    setting.set_value(db, d, Decimal("1.5"), note="12/18 결정")
    db.flush()
    assert setting.get(db, d) == Decimal("1.5")
    assert any(changed for sd, _, changed in setting.all_values(db) if sd is d)
    setting.reset(db, d)
    db.flush()
    assert setting.get(db, d) == Decimal("0.5")


# ---------------------------------------------------------------- 감사·단위


def test_audit_records_actor_and_diff(db: Session) -> None:
    with acting_as(Actor(user_id=7, partner_id=3, is_proxy=True, ip="10.0.0.1")):
        log = audit.record(
            db,
            "update",
            "purchase_order",
            1,
            before={"qty": "100", "memo": "a"},
            after={"qty": "90", "memo": "a"},
        )
        db.flush()
    assert (log.actor_user_id, log.actor_partner_id, log.is_proxy) == (7, 3, True)
    assert log.before == {"qty": "100"} and log.after == {"qty": "90"}


def test_audit_columns_filled_from_actor(db: Session) -> None:
    user = create_user(db, "audit-test", "감사", "password-123")
    with acting_as(Actor(user_id=user.id)):
        u = units.Unit(code="TST", name="테스트")
        db.add(u)
        db.flush()
    assert u.created_by == user.id and u.updated_by == user.id


def test_seeded_units_and_conversion(db: Session) -> None:
    codes = set(db.scalars(select(units.Unit.code)))
    assert {"SHT", "REAM", "PLATE", "EA", "BDL", "M2", "KG"} <= codes
    f = units.load_factors(db)
    assert units.convert(Decimal(2), "REAM", "SHT", f) == Decimal(1000)


# ---------------------------------------------------------------- 파일


def test_file_store_and_download_log(db: Session, storage: files.LocalFileStorage) -> None:
    obj = files.store(db, io.BytesIO(b"hello"), "../../판배열.PDF", "imposition")
    assert obj.size == 5 and obj.storage_key.startswith("imposition/")
    assert ".." not in obj.storage_key and obj.storage_key.endswith(".pdf")
    with acting_as(Actor(partner_id=9)):
        _, fh = files.open_for_download(db, obj.id, purpose="작업 자료")
        with fh:
            assert fh.read() == b"hello"
        db.flush()
    log = db.scalars(select(files.FileDownloadLog).where(files.FileDownloadLog.file_id == obj.id))
    assert [x.partner_id for x in log] == [9]


def test_file_store_blocked_on_staging(
    db: Session, storage: files.LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """테스트 서버(staging)는 파일 업로드를 막는다. 저장소에도 아무것도 남지 않는다."""
    from app.core.config import Settings
    from app.core.errors import BusinessError

    staging = Settings(_env_file=None, env="staging")  # type: ignore[call-arg]
    monkeypatch.setattr(files, "get_settings", lambda: staging)
    with pytest.raises(BusinessError, match="테스트 서버"):
        files.store(db, io.BytesIO(b"x"), "디자인.ai", "design")
    assert not any(storage.root.rglob("*.ai"))
    # 엑셀 일괄 등록은 예외 (연습용)
    assert files.store(db, io.BytesIO(b"x"), "고객.xlsx", "import").category == "import"


def test_storage_rejects_path_escape(storage: files.LocalFileStorage) -> None:
    with pytest.raises(ValueError):
        storage.save("../x", io.BytesIO(b""))


# ---------------------------------------------------------------- 알림


class FakeNotifier:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[int] = []
        self.fail = fail

    def send(self, n: notify.Notification) -> None:
        if self.fail:
            raise RuntimeError("down")
        self.sent.append(n.id)


@pytest.fixture
def barochannel_on(monkeypatch: pytest.MonkeyPatch) -> None:
    on = get_settings().model_copy(update={"barochannel_url": "http://baro"})
    monkeypatch.setattr(notify, "get_settings", lambda: on)


def test_notify_is_in_app_only_by_default(db: Session) -> None:
    rows = notify.notify(db, "x", "t", user_ids=[1], partner_ids=[5])
    assert [(r.channel, r.status) for r in rows] == [("in_app", "sent")] * 2


@pytest.mark.usefixtures("barochannel_on")
def test_notify_creates_in_app_and_barochannel(db: Session) -> None:
    rows = notify.notify(
        db, "po.reply_overdue", "회신이 늦어요", link="/po/1", user_ids=[1, 1], partner_ids=[5]
    )
    db.flush()
    assert sorted((r.channel, r.status) for r in rows) == [
        ("barochannel", "pending"),
        ("in_app", "sent"),
        ("in_app", "sent"),
    ]
    fake = FakeNotifier()
    assert notify.deliver_pending(db, {"barochannel": fake}) >= 1
    baro = next(r for r in rows if r.channel == "barochannel")
    assert baro.status == "sent" and baro.id in fake.sent


@pytest.mark.usefixtures("barochannel_on")
def test_barochannel_not_configured_is_skipped(db: Session) -> None:
    rows = notify.notify(db, "x", "t", user_ids=[1])
    db.flush()
    notifier = notify.BaroChannelNotifier(None, None, "http://erp")
    notify.deliver_pending(db, {"barochannel": notifier})
    baro = next(r for r in rows if r.channel == "barochannel")
    assert baro.status == "skipped"


@pytest.mark.usefixtures("barochannel_on")
def test_failed_delivery_retries_then_fails(db: Session) -> None:
    rows = notify.notify(db, "x", "t", user_ids=[1])
    db.flush()
    baro = next(r for r in rows if r.channel == "barochannel")
    for _ in range(3):
        notify.deliver_pending(db, {"barochannel": FakeNotifier(fail=True)})
    assert baro.status == "failed" and baro.attempts == 3
