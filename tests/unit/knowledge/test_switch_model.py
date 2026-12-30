"""The switch command's arguments (S2-7c), without a database.

    python -m remitops.knowledge.switch_model <model> <dimensions>

What the switch does is tested against Postgres in tests/integration/test_switch_model.py.
"""

import pytest

from remitops.knowledge.switch_model import parse_args


def test_a_model_is_named_with_its_dimensions() -> None:
    assert parse_args(["text-embedding-3-large", "1536"]) == ("text-embedding-3-large", 1536)


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["text-embedding-3-large"],
        ["text-embedding-3-large", "many"],
        ["text-embedding-3-large", "0"],
        ["text-embedding-3-large", "-1536"],
        ["text-embedding-3-large", "1536", "now"],
        ["", "1536"],
    ],
    ids=["nothing", "no-dimensions", "words", "zero", "negative", "extra", "empty-model"],
)
def test_anything_else_is_refused_before_the_database_is_reached(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        parse_args(argv)

    assert refused.value.code == 2
