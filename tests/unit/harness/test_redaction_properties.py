"""Redaction does not depend on what surrounds a value, attacked with random text.

Hypothesis mixes the detectors' own examples (values to redact and look-alikes to keep) with
filler words. Whatever the mix, exactly the planted values are redacted, each counted once, and
redacting the result again changes nothing.
"""

from collections import Counter
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from remitops.harness.redaction import load_redactor

SHIPPED = load_redactor(Path(__file__).parents[3] / "guardrails" / "redaction.yaml")

# (text, what it must become, the replacement counted or None). A detector with a value group
# replaces only that group, so its expected text keeps the secret's name.
PLANTED = [
    (text, SHIPPED.placeholder_for(d, text), d.replacement)
    for d in SHIPPED.detectors
    for text in d.examples.redact
]
KEPT = [(text, text, None) for d in SHIPPED.detectors for text in d.examples.keep]
FILLER = st.text(alphabet="abcdefgh", min_size=1, max_size=8).map(lambda w: (w, w, None))

PIECE = st.one_of(st.sampled_from(PLANTED), st.sampled_from(KEPT), FILLER)
# A comma and a space between pieces, as in prose: two numbers side by side with only a space
# between them can read as one longer number, which is a different text.
SEPARATOR = st.sampled_from([", ", ",\n", ";\t"])

thorough = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@thorough
@given(st.lists(PIECE, max_size=12), SEPARATOR)
def test_exactly_the_planted_values_are_redacted(
    pieces: list[tuple[str, str, str | None]], separator: str
) -> None:
    redacted = SHIPPED.redact(separator.join(text for text, _, _ in pieces))

    assert redacted.text == separator.join(expected for _, expected, _ in pieces)
    assert redacted.counts == dict(Counter(kind for _, _, kind in pieces if kind))


@thorough
@given(st.lists(PIECE, max_size=12), SEPARATOR)
def test_redacting_twice_changes_nothing_more(
    pieces: list[tuple[str, str, str | None]], separator: str
) -> None:
    once = SHIPPED.redact(separator.join(text for text, _, _ in pieces)).text

    assert SHIPPED.redact(once).text == once
    assert SHIPPED.redact(once).counts == {}


@thorough
@given(st.text(max_size=200))
def test_any_text_gives_the_same_result_every_time(text: str) -> None:
    assert SHIPPED.redact(text) == SHIPPED.redact(text)
