from datetime import date

import pytest

from app.core.numbering import DEFAULT_FORMATS, NumberFormat, NumberingError, render, validate


def test_all_default_formats_are_valid() -> None:
    for fmt in DEFAULT_FORMATS.values():
        validate(fmt)


@pytest.mark.parametrize(
    ("scope", "ctx", "expected"),
    [  # 설계서 예시값
        ("sales_order", {"date": date(2026, 11, 26), "seq": 1}, "SO-20261126-001"),
        ("job", {"order_no": "SO-20261126-001", "seq": 1}, "SO-20261126-001-J01"),
        ("piece_lot", {"job_no": "SO-20261126-001-J01", "seq": 1}, "SO-20261126-001-J01-S01"),
        (
            "work_order",
            {"parent_no": "SO-20261126-001-J01", "routing_seq": 10},
            "SO-20261126-001-J01-010",
        ),
        (
            "prep_task",
            {"job_no": "SO-20261126-001-J01", "task_code": "PP02"},
            "SO-20261126-001-J01-PP02",
        ),
        ("item.P", {"paper": "MNL", "gsm": 350, "length": 788, "width": 1091}, "PMNL35007881091"),
        ("item.S", {"flute": "EF", "mix": "K01", "length": 788, "width": 1091}, "SEFK0107881091"),
        ("item.R", {"category": "GL", "seq": 1}, "RGL0001"),
        ("item.I", {"customer": "0105", "seq": 51, "rev": 0}, "I0105005100"),
        ("item.F", {"customer": "0105", "structure": "CB", "seq": 23, "rev": 0}, "F0105CB002300"),
        ("asset", {"kind": "MD", "customer": "0105", "seq": 12}, "MD01050012"),
        ("layout", {"customer": "0105", "seq": 12, "ver": 1}, "L0105001201"),
        ("design", {"item_code": "F0105CB002300", "ver": 2}, "F0105CB002300-D02"),
        ("partner", {"seq": 7}, "V0007"),
    ],
)
def test_design_examples(scope: str, ctx: dict[str, object], expected: str) -> None:
    assert render(DEFAULT_FORMATS[scope], **ctx) == expected


def test_seq_overflow_is_rejected() -> None:
    with pytest.raises(NumberingError, match="자리수"):
        render(DEFAULT_FORMATS["sales_order"], date=date(2026, 1, 1), seq=1000)


def test_fixed_width_text_field_is_checked() -> None:
    with pytest.raises(NumberingError, match="3자리"):
        render(DEFAULT_FORMATS["item.P"], paper="MN", gsm=350, length=788, width=1091)


def test_missing_field() -> None:
    with pytest.raises(NumberingError, match="customer"):
        render(DEFAULT_FORMATS["item.F"], structure="CB", seq=1, rev=0)


@pytest.mark.parametrize(
    ("pattern", "seq_key"),
    [("X-{seq:03d}", ""), ("X-{a.b}", "k"), ("X-{a!r}", "k"), ("X-{seq}", "{seq}")],
)
def test_invalid_formats(pattern: str, seq_key: str) -> None:
    with pytest.raises(NumberingError):
        validate(NumberFormat(pattern, seq_key))


@pytest.mark.parametrize(
    ("scope", "code", "expected"),
    [
        (
            "item.F",
            "F0105CB002300",
            {"customer": "0105", "structure": "CB", "seq": "0023", "rev": "00"},
        ),
        ("item.I", "I0105005100", {"customer": "0105", "seq": "0051", "rev": "00"}),
        (
            "item.P",
            "PMNL35007881091",
            {"paper": "MNL", "gsm": "350", "length": "0788", "width": "1091"},
        ),
        ("sales_order", "SO-20261126-001", {"date": "20261126", "seq": "001"}),
        ("layout", "L0105001201", {"customer": "0105", "seq": "0012", "ver": "01"}),
    ],
)
def test_parse_roundtrip(scope: str, code: str, expected: dict[str, str]) -> None:
    from app.core.numbering import parse

    assert parse(DEFAULT_FORMATS[scope], code) == expected


def test_parse_mismatch() -> None:
    from app.core.numbering import parse

    with pytest.raises(NumberingError):
        parse(DEFAULT_FORMATS["item.F"], "F0105CB0023")
