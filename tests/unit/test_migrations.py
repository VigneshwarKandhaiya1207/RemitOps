"""Migration history: one straight line from one baseline, so every database upgrades alike."""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


def scripts() -> ScriptDirectory:
    return ScriptDirectory.from_config(Config(ALEMBIC_INI))


def test_history_has_exactly_one_head() -> None:
    # Two heads means two branches of history: databases could end up in different states.
    assert len(scripts().get_heads()) == 1


def test_the_baseline_is_the_only_root() -> None:
    assert scripts().get_bases() == ["0001"]
