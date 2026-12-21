"""바코드 (설계서 15.2·17.3·18장): Code128 SVG를 화면·인쇄 문서에 바로 넣는다.

스캐너는 키보드처럼 번호를 입력하므로, 화면은 번호 입력 칸 하나로 받는다 (작업지시·Lot·납품 라벨).
휴대폰은 스캐너가 없으므로 작업지시서에 화면 주소 QR을 같이 찍는다: 기본 카메라로 바로 연다 (12/21).
"""

import html
import io
import re

import barcode
import segno
from barcode.writer import SVGWriter
from markupsafe import Markup

_HEAD = re.compile(r"^.*?(<svg)", re.S)


def barcode_svg(code: str, height_mm: float = 10, module_width: float = 0.25) -> Markup:
    """Code128 바코드 SVG (글자 없음, 번호는 템플릿이 따로 크게 쓴다)."""
    buf = io.BytesIO()
    barcode.get("code128", str(code), writer=SVGWriter()).write(
        buf,
        {"module_height": height_mm, "module_width": module_width, "write_text": False,
         "quiet_zone": 2},
    )  # fmt: skip
    svg = _HEAD.sub(r"\1", buf.getvalue().decode("utf-8"), count=1)
    attrs = f'<svg class="barcode" role="img" aria-label="바코드 {html.escape(str(code))}" '
    return Markup(svg.replace("<svg ", attrs, 1))


def qr_svg(url: str, label: str) -> Markup:
    """주소 QR SVG. 크기는 CSS가 정한다 (viewBox). 둘레 여백 4칸은 QR 규격."""
    svg = segno.make(url, error="m", micro=False).svg_inline(border=4, omitsize=True)
    attrs = f'<svg class="qr" role="img" aria-label="{html.escape(label)}" '
    return Markup(re.sub(r"^<svg [^>]*?(viewBox=\"[^\"]+\")[^>]*>", rf"{attrs}\1>", svg, count=1))
