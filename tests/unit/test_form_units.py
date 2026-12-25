"""장·폭·고 칸 한 줄 묶기 (12/25)."""

from app.web.erp.masters.engine import Field, FieldRow, form_units


def test_box_dims_one_row() -> None:
    fs = [
        Field("name", "품목명"),
        Field("length", "장(박스 규격 mm)", "decimal"),
        Field("width", "폭(박스 규격 mm)", "decimal"),
        Field("height", "고(박스 규격 mm)", "decimal"),
        Field("note", "비고"),
    ]
    units = form_units(fs)
    assert [u.label for u in units] == ["품목명", "박스 규격 장×폭×고 (mm)", "비고"]
    row = units[1]
    assert isinstance(row, FieldRow)
    assert row.names == ("length", "width", "height")
    assert row.words == ("장", "폭", "고")


def test_prefixed_pairs_and_help() -> None:
    fs = [
        Field("paper_length", "원지 규격 장(mm)", "int", help="결 방향"),
        Field("paper_width", "원지 규격 폭(mm)", "int"),
        Field("board_length", "원단 규격 장(mm)", "int"),
        Field("board_width", "원단 규격 폭(mm)", "int", required=True),
    ]
    a, b = form_units(fs)
    assert a.label == "원지 규격 장×폭 (mm)" and a.help == "결 방향"
    assert b.label == "원단 규격 장×폭 (mm)" and b.required


def test_not_joined_when_label_or_order_differs() -> None:
    # 높이(mm)는 '규격'이 아니라서 장·폭만 묶는다. 떨어져 있거나 숫자가 아니면 그대로
    fs = [
        Field("length", "규격 장(mm)", "int"),
        Field("width", "규격 폭(mm)", "int"),
        Field("height", "높이(mm)", "int"),
        Field("sheet_length", "시트 장(mm)", "int"),
        Field("x", "다른 칸"),
        Field("sheet_width", "시트 폭(mm)", "int"),
        Field("blank_length", "칼사이즈 장(mm)", "text"),
        Field("blank_width", "칼사이즈 폭(mm)", "text"),
    ]
    units = form_units(fs)
    assert isinstance(units[0], FieldRow) and units[0].names == ("length", "width")
    assert [u.name for u in units[1:]] == [
        "height",
        "sheet_length",
        "x",
        "sheet_width",
        "blank_length",
        "blank_width",
    ]


def test_excel_accepts_old_labels() -> None:
    """결속단위 → 포장단위 (12/25): 예전 양식의 칸 이름도 받는다."""
    import io

    from openpyxl import Workbook

    from app.web.erp.masters.excel import read_rows
    from app.web.erp.masters.specs import SPECS

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["품목명 *", "결속단위(EA/속)", "파레트 적재수(속)"])
    ws.append(["시험", 50, 40])
    buf = io.BytesIO()
    wb.save(buf)
    _, rows = read_rows(SPECS["items-F"], buf.getvalue())
    assert rows[0].raw == {"name": "시험", "bundle_qty": 50, "pallet_bundles": 40}
