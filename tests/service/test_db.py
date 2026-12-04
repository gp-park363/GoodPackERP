import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.web.erp.main import app as erp_app

pytestmark = pytest.mark.db


def test_db_connects(db: Session) -> None:
    assert db.execute(text("SELECT 1")).scalar_one() == 1


def test_healthz() -> None:
    r = TestClient(erp_app).get("/healthz")
    assert r.json() == {"status": "ok", "db": "ok"}
