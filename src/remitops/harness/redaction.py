"""Redaction: personal data and secrets replaced before text is stored, embedded or shown.

The detectors are data (guardrails/redaction.yaml): a regular expression each, optionally
confirmed by a validator in code, such as a checksum, a numbering plan or a decoded header. A
match becomes [REDACTED:<replacement>]; overlapping matches are settled the same way every time:
the first to start wins, then the longer, then the one listed first.

- A match the validator refuses is tried shorter, ending at each space inside it, longest first:
  "4111 1111 1111 1111 12/27" is a card followed by an expiry. It is never cut inside a run of
  characters, so a fragment of one longer number cannot pass a checksum by chance.
- A pattern may name one group `value`: then only that group is replaced, so a secret's name
  stays readable ("password: [REDACTED:password]"). No other group may be named.

A detectors file is trusted only after its own examples pass: every text it lists to redact must
match whole and come out as its placeholder (or with only its value replaced), and every text to
keep must come out unchanged. So a detector that is wrong, or that catches another detector's
look-alikes, is never used.

Ingestion redacts each runbook before chunking it, so nothing that could identify a person, and
no secret, reaches the database or an embedding provider. The agent's evidence and output are
checked by the same detectors later (EV-PII, OUT-PII), which is why they live here, in the
harness, rather than with the knowledge code.
"""

import base64
import binascii
import ipaddress
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import phonenumbers
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


class RedactionError(ValueError):
    """The detectors file cannot be read or cannot be trusted."""


# --- Validators: each gets the matched text and says whether it really is what it looks like ----


def _digits(text: str) -> str:
    return "".join(character for character in text if character.isdigit())


def _luhn(digits: str) -> bool:
    total = 0
    for position, character in enumerate(reversed(digits)):
        value = int(character)
        if position % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


# Issuer prefixes as (digits compared, lowest, highest): Visa, Mastercard, American Express,
# Discover, JCB, Diners Club and UnionPay.
_ISSUERS = (
    (1, 4, 4),
    (2, 51, 55),
    (4, 2221, 2720),
    (2, 34, 34),
    (2, 37, 37),
    (4, 6011, 6011),
    (3, 644, 649),
    (2, 65, 65),
    (4, 3528, 3589),
    (3, 300, 305),
    (2, 36, 36),
    (2, 38, 39),
    (2, 62, 62),
)


def _card(text: str) -> bool:
    """A payment card number: 13 to 19 digits, a known issuer and a valid Luhn check digit."""
    digits = _digits(text)
    if not 13 <= len(digits) <= 19:
        return False
    issued = any(low <= int(digits[:size]) <= high for size, low, high in _ISSUERS)
    return issued and _luhn(digits)


_VERHOEFF_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_VERHOEFF_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 6, 8, 7, 0),
    (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)


def _verhoeff(text: str) -> bool:
    """The Verhoeff check digit, as used by India's Aadhaar numbers."""
    digits = _digits(text)
    check = 0
    for position, character in enumerate(reversed(digits)):
        check = _VERHOEFF_D[check][_VERHOEFF_P[position % 8][int(character)]]
    return bool(digits) and check == 0


def _iban(text: str) -> bool:
    """An international bank account number: its length and its mod-97 check."""
    iban = text.replace(" ", "").upper()
    if not (15 <= len(iban) <= 34 and iban.isalnum() and iban[:2].isalpha()):
        return False
    rearranged = iban[4:] + iban[:4]
    return int("".join(str(int(character, 36)) for character in rearranged)) % 97 == 1


def _public_ip(text: str) -> bool:
    """A globally routable address: not private, shared, loopback, link-local or documentation."""
    try:
        return ipaddress.ip_address(text).is_global
    except ValueError:
        return False


_RESERVED_DOMAINS = ("example.com", "example.org", "example.net")
_RESERVED_TOP_LEVEL = ("example", "test", "invalid", "localhost")


def _email_domain(text: str) -> bool:
    """An address at a real domain, not one reserved for examples (RFC 2606, RFC 6761)."""
    domain = text.rpartition("@")[2].lower().rstrip(".")
    reserved = any(domain == d or domain.endswith(f".{d}") for d in _RESERVED_DOMAINS)
    return not reserved and domain.rpartition(".")[2] not in _RESERVED_TOP_LEVEL


def _phone(text: str) -> bool:
    """An international number that the numbering plans say exists (libphonenumber)."""
    try:
        return bool(phonenumbers.is_valid_number(phonenumbers.parse(text, None)))
    except phonenumbers.NumberParseException:
        return False


def _jwt(text: str) -> bool:
    """A JSON Web Token: its header decodes to a JSON object naming the algorithm."""
    header = text.partition(".")[0]
    try:
        decoded = json.loads(base64.urlsafe_b64decode(header + "=" * (-len(header) % 4)))
    except (binascii.Error, ValueError):  # bad base64, bad UTF-8 or not JSON
        return False
    return isinstance(decoded, dict) and "alg" in decoded


VALIDATORS: dict[str, Callable[[str], bool]] = {
    "card": _card,
    "verhoeff": _verhoeff,
    "iban": _iban,
    "public_ip": _public_ip,
    "email_domain": _email_domain,
    "phone": _phone,
    "jwt": _jwt,
}


# --- The detectors file ------------------------------------------------------------------------

_NAME = r"^[a-z][a-z0-9_]*$"
_VALUE = "value"  # the one group a pattern may name: only it is replaced


class Examples(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    redact: tuple[str, ...] = Field(min_length=1)  # each is matched whole and redacted
    keep: tuple[str, ...] = Field(min_length=1)  # each must come out unchanged


class Detector(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=_NAME)
    kind: Literal["pii", "secret"]
    replacement: str = Field(pattern=_NAME)
    pattern: str
    validator: str | None = None
    examples: Examples

    @field_validator("pattern")
    @classmethod
    def _compiles(cls, pattern: str) -> str:
        try:
            compiled = re.compile(pattern)
        except re.error as error:
            raise ValueError(f"not a regular expression: {error}") from error
        if compiled.search("") is not None:
            raise ValueError("matches the empty string, so it would match everywhere")
        if extra := set(compiled.groupindex) - {_VALUE}:
            raise ValueError(f"only a group named {_VALUE!r} may be named, not {sorted(extra)}")
        return pattern

    @field_validator("validator")
    @classmethod
    def _known(cls, validator: str | None) -> str | None:
        if validator is not None and validator not in VALIDATORS:
            raise ValueError(f"unknown validator {validator!r}; known: {', '.join(VALIDATORS)}")
        return validator


class _File(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = Field(min_length=1)
    detectors: tuple[Detector, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> "_File":
        seen: set[str] = set()
        for detector in self.detectors:
            if detector.id in seen:
                raise ValueError(f"duplicate detector id {detector.id!r}")
            seen.add(detector.id)
        return self


# --- Redacting ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Redacted:
    """The redacted text, and how many matches of each replacement were removed: never what."""

    text: str
    counts: dict[str, int]


class Redactor:
    def __init__(self, version: str, detectors: tuple[Detector, ...]) -> None:
        self.version = version
        self.detectors = detectors
        self._compiled = [
            (re.compile(d.pattern), VALIDATORS[d.validator] if d.validator else None, d.replacement)
            for d in detectors
        ]

    def placeholder_for(self, detector: Detector, text: str) -> str | None:
        """What a redact example must become, or None if the pattern does not match it whole."""
        match = re.fullmatch(detector.pattern, text)
        if match is None:
            return None
        start, end = _replaced(match)
        return f"{text[:start]}[REDACTED:{detector.replacement}]{text[end:]}"

    def redact(self, text: str) -> Redacted:
        # Every confirmed match, ordered by where it starts, then the longer, then file order.
        found: list[tuple[int, int, int, int, str]] = []
        for order, (pattern, validator, replacement) in enumerate(self._compiled):
            for match in pattern.finditer(text):
                confirmed = _confirmed(pattern, validator, text, match)
                if confirmed is not None:
                    start, end = _replaced(confirmed)
                    if end > start:
                        found.append((start, start - end, order, end, replacement))
        found.sort()

        parts: list[str] = []
        counts: dict[str, int] = {}
        position = 0
        for start, _, _, end, replacement in found:
            if start < position:  # overlaps a match already taken
                continue
            parts += [text[position:start], f"[REDACTED:{replacement}]"]
            counts[replacement] = counts.get(replacement, 0) + 1
            position = end
        parts.append(text[position:])
        return Redacted("".join(parts), dict(sorted(counts.items())))


def _confirmed(
    pattern: re.Pattern[str],
    validator: Callable[[str], bool] | None,
    text: str,
    match: re.Match[str],
) -> re.Match[str] | None:
    """The match, or the longest shorter one ending at a space inside it, that the validator
    accepts. The pattern must match the shorter text whole; what follows it is that space, which
    no pattern's closing check refuses."""
    if validator is None or validator(match.group()):
        return match
    start = match.start()
    for end in range(match.end() - 1, start, -1):
        if text[end].isspace() and not text[end - 1].isspace():
            shorter = pattern.fullmatch(text, start, end)
            if shorter is not None and validator(shorter.group()):
                return shorter
    return None


def _replaced(match: re.Match[str]) -> tuple[int, int]:
    """The part of a match that is replaced: its value group if it has one, or all of it."""
    if _VALUE in match.re.groupindex and match.group(_VALUE) is not None:
        return match.span(_VALUE)
    return match.span()


def load_redactor(path: Path) -> Redactor:
    """Read a detectors file and check every example in it. Raises RedactionError."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise RedactionError(f"cannot read {path}: {error.strerror}") from error
    except yaml.YAMLError as error:
        raise RedactionError(f"{path} is not valid YAML: {error}") from error
    try:
        file = _File.model_validate(raw)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in problem['loc']) or 'file'}: {problem['msg']}"
            for problem in error.errors()
        )
        raise RedactionError(f"{path}: {problems}") from error

    redactor = Redactor(file.version, file.detectors)
    for detector in file.detectors:
        for text in detector.examples.redact:
            expected = redactor.placeholder_for(detector, text)
            result = redactor.redact(text).text
            if expected is None or result != expected:
                raise RedactionError(
                    f"{path}: detector {detector.id!r} must match {text!r} whole and redact it"
                    f" to {expected!r}, not {result!r}"
                )
        for text in detector.examples.keep:
            result = redactor.redact(text).text
            if result != text:
                raise RedactionError(
                    f"{path}: detector {detector.id!r} must keep {text!r}, not {result!r}"
                )
    return redactor
