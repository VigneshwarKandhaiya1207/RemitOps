"""The README says what is built, and only that, briefly; the detail lives in docs/.

ADR-0001 records, layer by layer, whether each enforcement layer is in place and since which
story. The README's table must agree with it: a security project that calls a missing check
"in place", or a built one "planned", misleads the people who rely on it.

Since S2-15b the README is kept short enough to read in a few minutes (the features and the
development notes are pages of their own), every link in it and in docs/ leads somewhere, and no
test count is typed by hand, where it would go out of date.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "README.md"
DOCS = ROOT / "docs"
ADR = DOCS / "adr" / "0001-deterministic-enforcement.md"
# The pages a reader is sent to from the README (S2-15b).
FEATURES = DOCS / "features.md"
DEVELOPMENT = DOCS / "development.md"
MAX_README_WORDS = 800

FENCE = re.compile(r"^```.*?^```[^\n]*$", re.MULTILINE | re.DOTALL)
LINK = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)")
HEADING = re.compile(r"^#{1,6} +(.+?) *#*$", re.MULTILINE)
# A test count written in by hand, such as "# 65 passed" after a command.
TYPED_COUNT = re.compile(r"\b\d+ (?:passed|failed|skipped)\b")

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


# --- Short, and every link leads somewhere (S2-15b) ---------------------------------------------


def prose(path: Path) -> str:
    """The page without its code blocks, and links reduced to their text."""
    text = FENCE.sub("", path.read_text("utf-8"))
    return LINK.sub(lambda link: link.group(0).split("](")[0], text)


def pages() -> list[Path]:
    return [README, *sorted(DOCS.rglob("*.md"))]


def slug(heading: str) -> str:
    """The anchor GitHub gives a heading: lowercase, a link reduced to its text, punctuation
    dropped except hyphens and underscores, spaces made hyphens."""
    text = re.sub(r"\]\([^)]*\)", "", heading.strip().lower())
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def anchors(path: Path) -> set[str]:
    return {slug(heading) for heading in HEADING.findall(FENCE.sub("", path.read_text("utf-8")))}


def test_the_readme_can_be_read_in_a_few_minutes() -> None:
    words = len(prose(README).split())

    assert words <= MAX_README_WORDS, f"{words} words; the detail belongs in docs/"


def test_the_readme_sends_readers_to_the_detail() -> None:
    text = README.read_text("utf-8")

    assert "docs/features.md" in text
    assert "docs/development.md" in text


def test_the_readme_says_what_is_not_built_yet() -> None:
    # The incident agents are the project's aim, not yet its code.
    assert "Not built yet" in README.read_text("utf-8")


@pytest.mark.parametrize("page", pages(), ids=lambda page: page.relative_to(ROOT).as_posix())
def test_every_link_in_a_page_leads_somewhere(page: Path) -> None:
    broken = []
    for target in LINK.findall(FENCE.sub("", page.read_text("utf-8"))):
        if re.match(r"[a-z][a-z0-9+.-]*:", target):  # https:, mailto: and the like
            continue
        path, _, anchor = target.partition("#")
        file = (page.parent / path).resolve() if path else page
        if not file.exists():
            broken.append(target)
        elif anchor and file.suffix == ".md" and anchor not in anchors(file):
            broken.append(target)
    assert broken == [], broken


@pytest.mark.parametrize(
    "page", [README, FEATURES, DEVELOPMENT], ids=["README", "features", "development"]
)
def test_no_test_count_is_typed_in_by_hand(page: Path) -> None:
    # A count written after a command goes out of date with the next test; the command is enough.
    assert TYPED_COUNT.findall(page.read_text("utf-8")) == []
