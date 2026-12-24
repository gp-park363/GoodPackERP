"""바로채널 링크 서명 (12/22, plan/old/sso_integration_guide.md 3절)."""

import hashlib
import hmac
from urllib.parse import parse_qs, urlsplit

import pytest

from app.core.barochannel_sso import safe_next, sso_link


def test_link_signs_raw_values() -> None:
    url = sso_link("https://baro.example/", "k" * 64, "Kim@Ex.com", "/more", now=1_700_000_000)
    parts = urlsplit(url)
    assert (parts.netloc, parts.path) == ("baro.example", "/sso/erp")
    q = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
    assert (q["email"], q["ts"], q["next"]) == ("Kim@Ex.com", "1700000000", "/more")
    assert 16 <= len(q["nonce"]) <= 64
    msg = f"1700000000.{q['nonce']}.Kim@Ex.com./more".encode()
    assert q["sig"] == hmac.new(b"k" * 64, msg, hashlib.sha256).hexdigest()


def test_empty_next_ends_with_dot() -> None:
    q = parse_qs(
        urlsplit(sso_link("https://b", "s", "a@b.co", now=1)).query, keep_blank_values=True
    )
    msg = f"1.{q['nonce'][0]}.a@b.co.".encode()
    assert q["next"] == [""] and q["sig"][0] == hmac.new(b"s", msg, hashlib.sha256).hexdigest()


def test_nonce_differs() -> None:
    a, b = (sso_link("https://b", "s", "a@b.co") for _ in range(2))
    assert parse_qs(urlsplit(a).query)["nonce"] != parse_qs(urlsplit(b).query)["nonce"]


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("/more", "/more"),
        ("", ""),
        (None, ""),
        ("//evil.com", ""),
        ("https://evil.com", ""),
        ("/\\evil", ""),
    ],
)
def test_safe_next(given: str | None, expected: str) -> None:
    assert safe_next(given) == expected
