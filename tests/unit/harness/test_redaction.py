"""Redaction before embedding (GRD-2): personal data and secrets out, runbook commands kept.

The secret values used here come from the examples in guardrails/redaction.yaml, so no test file
holds one; that file and tests/fixtures/redaction/ are the only paths the secret scanners skip.
"""

import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from remitops.harness.redaction import (
    VALIDATORS,
    Redacted,
    RedactionError,
    Redactor,
    load_redactor,
)

DETECTORS = Path(__file__).parents[3] / "guardrails" / "redaction.yaml"
SHIPPED = load_redactor(DETECTORS)


def redact(text: str) -> Redacted:
    return SHIPPED.redact(text)


def example(detector_id: str) -> str:
    """The first text the shipped detector must redact."""
    return next(d for d in SHIPPED.detectors if d.id == detector_id).examples.redact[0]


# --- The shipped detectors ---------------------------------------------------------------------


def test_the_shipped_detectors_load_at_version_one() -> None:
    assert SHIPPED.version == "1"
    assert [d.id for d in SHIPPED.detectors] == [
        "email",
        "ipv4",
        "ipv6",
        "card",
        "phone",
        "ssn",
        "aadhaar",
        "iban",
        "private_key",
        "jwt",
        "aws_access_key",
        "github_token",
        "slack_token",
    ]


EXAMPLES = [
    (d.id, d.replacement, text, kind)
    for d in SHIPPED.detectors
    for kind, texts in (("redact", d.examples.redact), ("keep", d.examples.keep))
    for text in texts
]


@pytest.mark.parametrize(
    ("detector", "replacement", "text", "kind"),
    EXAMPLES,
    ids=[f"{d}-{k}-{i}" for i, (d, _, _, k) in enumerate(EXAMPLES)],
)
def test_every_example_is_redacted_whole_or_kept_as_written(
    detector: str, replacement: str, text: str, kind: str
) -> None:
    expected = f"[REDACTED:{replacement}]" if kind == "redact" else text
    assert redact(text).text == expected


def test_personal_data_in_a_sentence_is_replaced_by_its_kind() -> None:
    redacted = redact("Page jane.doe@acme.io or call +91 98765 43210, card 4111 1111 1111 1111.")

    assert redacted == Redacted(
        "Page [REDACTED:email] or call [REDACTED:phone], card [REDACTED:card].",
        {"card": 1, "email": 1, "phone": 1},
    )


def test_counts_are_per_replacement_and_never_hold_the_values() -> None:
    redacted = redact("from 93.184.216.34 and 2606:4700:4700::1111, again 93.184.216.34")

    assert redacted.counts == {"ip": 3}
    assert "93.184" not in repr(redacted.counts)


def test_secrets_are_redacted_in_a_runbook_line() -> None:
    line = f"export TOKEN={example('github_token')} # do not commit"

    assert redact(line).text == "export TOKEN=[REDACTED:github_token] # do not commit"


def test_a_private_key_block_is_redacted_whole() -> None:
    text = f"Paste the key:\n\n{example('private_key')}\n\nThen restart."

    assert redact(text).text == "Paste the key:\n\n[REDACTED:private_key]\n\nThen restart."


@pytest.mark.parametrize(
    "line",
    [
        "curl -s http://10.96.0.10:8080/healthz",
        "kubectl logs pod-1 --tail=200 --since=5m",
        "image: registry.k8s.io/pause:3.1",
        "commit 1f2ee10414166b51c494e4a6fb90a74056c2b455",
        "image@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f",
        "2026-12-24T09:15:14.628951Z source_ingested",
        "listen on 0.0.0.0:443 and [::1]:9090",
        "send alerts to oncall@example.com",
        "the epoch 1703419200000 in milliseconds",
        "On clusters older than 4.10, read the journal.",
        "ssh core@192.168.122.15 -p 2222",
    ],
)
def test_runbook_commands_and_identifiers_are_kept(line: str) -> None:
    assert redact(line) == Redacted(line, {})


def test_text_around_a_match_is_kept_exactly() -> None:
    text = "a\r\n\tjane.doe@acme.io  \r\nb"

    assert redact(text).text == "a\r\n\t[REDACTED:email]  \r\nb"


def test_redacting_again_changes_nothing() -> None:
    once = redact("jane.doe@acme.io, 4111 1111 1111 1111, 123-45-6789").text

    assert redact(once) == Redacted(once, {})


# --- Validators --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("validator", "text", "valid"),
    [
        ("card", "4111111111111111", True),
        ("card", "4111-1111-1111-1111", True),
        ("card", "378282246310005", True),
        ("card", "6011111111111117", True),
        ("card", "4111111111111112", False),  # Luhn fails
        ("card", "9111111111111111", False),  # no issuer starts with 9
        ("verhoeff", "234567890124", True),
        ("verhoeff", "2345 6789 0124", True),
        ("verhoeff", "234567890123", False),
        ("iban", "GB82 WEST 1234 5698 7654 32", True),
        ("iban", "DE89370400440532013000", True),
        ("iban", "GB82 WEST 1234 5698 7654 33", False),
        ("iban", "GB82 WEST", False),  # too short to be an account number
        ("public_ip", "93.184.216.34", True),
        ("public_ip", "2606:4700:4700::1111", True),
        ("public_ip", "10.1.2.3", False),
        ("public_ip", "203.0.113.9", False),  # documentation
        ("public_ip", "2001:db8::1", False),  # documentation
        ("public_ip", "300.1.1.1", False),  # not an address
        ("email_domain", "jane@acme.io", True),
        ("email_domain", "jane@EXAMPLE.org", False),
        ("email_domain", "jane@mail.example.net", False),
        ("email_domain", "jane@host.invalid", False),
        ("phone", "+91 98765 43210", True),
        ("phone", "+1 000 000 0000", False),
        ("jwt", "eyJraW5kIjoiZXhhbXBsZSJ9.eyJzdWIiOiJ4In0.c2ln", False),  # no "alg"
        ("jwt", "eyJub3QganNvbg.eyJ4Ijoi.c2ln", False),  # the header is not JSON
    ],
)
def test_validators(validator: str, text: str, valid: bool) -> None:
    assert VALIDATORS[validator](text) is valid


def test_a_jwt_with_an_algorithm_is_valid() -> None:
    assert VALIDATORS["jwt"](example("jwt")) is True


# --- Overlapping matches -----------------------------------------------------------------------


def detector(
    id: str, pattern: str, redact: list[str], keep: list[str] | None = None, **more: Any
) -> dict[str, Any]:
    return {
        "id": id,
        "kind": "pii",
        "replacement": id,
        "pattern": pattern,
        "examples": {"redact": redact, "keep": keep or ["nothing here"]},
        **more,
    }


def write(tmp_path: Path, *detectors: dict[str, Any], version: str = "7") -> Path:
    path = tmp_path / "redaction.yaml"
    path.write_text(yaml.safe_dump({"version": version, "detectors": list(detectors)}))
    return path


def loaded(tmp_path: Path, *detectors: dict[str, Any]) -> Redactor:
    return load_redactor(write(tmp_path, *detectors))


def test_of_two_overlapping_matches_the_first_to_start_wins(tmp_path: Path) -> None:
    redactor = loaded(tmp_path, detector("a", "abc", ["abc"]), detector("b", "bcd", ["bcd"]))

    assert redactor.redact("abcd") == Redacted("[REDACTED:a]d", {"a": 1})


def test_of_two_matches_starting_together_the_longer_wins(tmp_path: Path) -> None:
    redactor = loaded(tmp_path, detector("a", "ab", ["ab"]), detector("b", "abc", ["abc"]))

    assert redactor.redact("abcx").text == "[REDACTED:b]x"


def test_of_two_equal_matches_the_one_listed_first_wins(tmp_path: Path) -> None:
    redactor = loaded(tmp_path, detector("a", "ab", ["ab"]), detector("b", "a[bc]", ["ac"]))

    assert redactor.redact("ab").text == "[REDACTED:a]"


def test_a_match_the_validator_refuses_is_kept(tmp_path: Path) -> None:
    redactor = loaded(
        tmp_path,
        detector("card", r"\d{16}", ["4111111111111111"], ["4111111111111112"], validator="card"),
    )

    assert redactor.redact("4111111111111112 4111111111111111").text == (
        "4111111111111112 [REDACTED:card]"
    )


def test_the_version_comes_from_the_file(tmp_path: Path) -> None:
    assert loaded(tmp_path, detector("a", "abc", ["abc"])).version == "7"


# --- A file that cannot be trusted is refused ---------------------------------------------------


@pytest.mark.parametrize(
    ("detectors", "message"),
    [
        ([detector("a", "abc", ["abc"], validator="nope")], "nope"),
        ([detector("a", "(unclosed", ["abc"])], "pattern"),
        ([detector("a", "x*", ["x"])], "empty"),
        ([detector("a", "abc", [])], "redact"),
        ([{**detector("a", "abc", ["abc"]), "examples": {"redact": ["abc"], "keep": []}}], "keep"),
        ([detector("a", "abc", ["abc"]), detector("a", "def", ["def"])], "duplicate"),
        ([detector("a", "abc", ["abcabc"])], "abcabc"),  # redacted twice, not whole
        ([detector("a", "abc", ["xabcx"])], "xabcx"),  # not redacted whole
        ([detector("a", "abc", ["abc"], ["has abc"])], "has abc"),  # a keep example is redacted
        ([{**detector("a", "abc", ["abc"]), "colour": "red"}], "colour"),
        ([{**detector("a", "abc", ["abc"]), "kind": "other"}], "kind"),
        ([{**detector("a", "abc", ["abc"]), "replacement": "Not Ok"}], "replacement"),
        ([], "detectors"),
    ],
    ids=[
        "unknown-validator",
        "bad-pattern",
        "matches-empty",
        "no-redact-example",
        "no-keep-example",
        "duplicate-id",
        "redact-example-twice",
        "redact-example-partly",
        "keep-example-redacted",
        "unknown-field",
        "unknown-kind",
        "bad-replacement",
        "no-detectors",
    ],
)
def test_a_detectors_file_that_cannot_be_trusted_is_refused(
    tmp_path: Path, detectors: list[dict[str, Any]], message: str
) -> None:
    with pytest.raises(RedactionError, match=message):
        load_redactor(write(tmp_path, *detectors))


def test_a_file_without_a_version_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RedactionError, match="version"):
        load_redactor(write(tmp_path, detector("a", "abc", ["abc"]), version=""))


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RedactionError, match=r"missing\.yaml"):
        load_redactor(tmp_path / "missing.yaml")


# --- The secret scanners skip only the fake secrets ----------------------------------------------


def test_the_secret_scanners_skip_only_the_redaction_examples() -> None:
    # Widening either exception would hide real secrets; it must take a change to this test.
    root = DETECTORS.parents[1]
    gitleaks = tomllib.loads((root / ".gitleaks.toml").read_text(encoding="utf-8"))
    hooks = yaml.safe_load((root / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    every_hook = [hook for repo in hooks["repos"] for hook in repo["hooks"]]
    private_key_hook = next(hook for hook in every_hook if hook["id"] == "detect-private-key")

    assert [allowlist["paths"] for allowlist in gitleaks["allowlists"]] == [
        [
            r"(^|[/\\])guardrails[/\\]redaction\.yaml$",
            r"(^|[/\\])tests[/\\]fixtures[/\\]redaction[/\\]",
        ]
    ]
    assert private_key_hook["exclude"] == r"^(guardrails/redaction\.yaml|tests/fixtures/redaction/)"
