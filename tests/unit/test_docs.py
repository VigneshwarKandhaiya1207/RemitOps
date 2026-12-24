"""The README says what is built, and only that.

ADR-0001 records, layer by layer, whether each enforcement layer is in place and since which
story. The README's table must agree with it: a security project that calls a missing check
"in place", or a built one "planned", misleads the people who rely on it.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "README.md"
ADR = ROOT / "docs" / "adr" / "0001-deterministic-enforcement.md"

LAYER_ROW = re.compile(r"^\| (\d)\. [^|]+\|(?:[^|]*\|)*? ?([^|]*?) ?\|$", re.MULTILINE)
STORY = re.compile(r"S\d-\d+")


def layers(path: Path) -> dict[str, str]:
    """Layer number -> the last cell of its row in the file's enforcement table."""
    return {number: status for number, status in LAYER_ROW.findall(path.read_text("utf-8"))}


def test_both_tables_list_the_same_five_layers() -> None:
    assert set(layers(README)) == set(layers(ADR)) == {"0", "1", "2", "3", "4"}


def test_each_layer_is_in_place_in_the_readme_exactly_when_it_is_in_the_adr() -> None:
    adr, readme = layers(ADR), layers(README)
    for layer, where in adr.items():
        built = "in place since" in where
        assert readme[layer].startswith("**In place**") == built, (layer, readme[layer])
        assert ("Planned" in readme[layer]) == (not built), (layer, readme[layer])


def test_each_layer_names_the_same_story_in_both() -> None:
    # The story that built it, or the story that will.
    adr, readme = layers(ADR), layers(README)
    for layer, where in adr.items():
        assert STORY.findall(where)[0] in STORY.findall(readme[layer]), (layer, readme[layer])


def test_the_readme_does_not_say_runbooks_have_no_access_rules() -> None:
    assert "with no rules yet" not in README.read_text("utf-8")
