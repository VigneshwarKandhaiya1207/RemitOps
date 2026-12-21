"""PKCE and the return path: the parts of starting a login that need no Redis.

The PKCE values are checked against the worked example in RFC 7636, Appendix B.
"""

import re

import pytest

from remitops.identity.login import new_secret, pkce_challenge, safe_return_path

URL_SAFE = re.compile(r"^[A-Za-z0-9_-]{43}$")


def test_challenge_matches_the_rfc_7636_example() -> None:
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"

    assert pkce_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_secrets_are_256_bits_of_url_safe_text() -> None:
    # 43 characters is also the shortest verifier RFC 7636 allows.
    assert URL_SAFE.match(new_secret())


def test_secrets_are_unique() -> None:
    assert len({new_secret() for _ in range(100)}) == 100


@pytest.mark.parametrize(
    "path",
    ["/", "/incidents", "/incidents/42?tab=timeline", "/search?q=a%2Fb"],
)
def test_local_paths_are_kept(path: str) -> None:
    assert safe_return_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        None,
        "",
        "incidents",
        "//evil.example",
        "/\\evil.example",
        "https://evil.example/",
        "javascript:alert(1)",
        "/incidents\r\nSet-Cookie: x=1",
        "/incidents\x00",
        "/" + "a" * 2048,
    ],
    ids=[
        "none",
        "empty",
        "relative",
        "protocol-relative",
        "backslash",
        "absolute-url",
        "javascript",
        "header-injection",
        "nul",
        "too-long",
    ],
)
def test_anything_but_a_local_path_falls_back_to_the_home_page(path: str | None) -> None:
    # Otherwise /auth/login?next=... would redirect a signed-in user to an attacker's site.
    assert safe_return_path(path) == "/"
