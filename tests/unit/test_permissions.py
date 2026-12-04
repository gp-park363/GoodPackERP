import pytest

from app.core.auth.permissions import has, matches


@pytest.mark.parametrize(
    ("granted", "code", "ok"),
    [
        ("*", "sales.order.confirm", True),
        ("sales.*", "sales.order.confirm", True),
        ("sales.order.view", "sales.order.view", True),
        ("sales.order.view", "sales.order.confirm", False),
        ("sales.*", "salesx.order", False),
        ("portal.*", "admin.settings", False),
        ("masterdata.*.view", "masterdata.item.view", True),
        ("masterdata.*.view", "masterdata.item.edit", False),
        ("*.view", "sales.order.view", True),
    ],
)
def test_matches(granted: str, code: str, ok: bool) -> None:
    assert matches(granted, code) is ok


def test_has_any() -> None:
    assert has(frozenset({"data.price", "sales.*"}), "sales.quote.create")
    assert not has(frozenset(), "data.cost")
