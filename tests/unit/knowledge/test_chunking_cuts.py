"""Where code over the ceiling is cut (ADR-0007, rule 3), and the step text repeated before a piece.

These count characters (count=len), so each expected cut can be checked by hand. The heading
path R, Fix (joined by SEPARATOR) and the blank line after it take 9 characters. In each case the
block is over the ceiling, so it must be cut, and the expected cut is where the code's own
structure allows one; cutting at lines, as version 3 did, would cut elsewhere.
"""

import pytest

from remitops.knowledge.chunking import ChunkLimits, chunk_document, split_document


def limits(target: int) -> ChunkLimits:
    return ChunkLimits(target_tokens=target, merge_below_tokens=0, code_max_tokens=target)


def contents(doc: str, target: int) -> list[str]:
    return [c.content for c in chunk_document("r.md", doc, limits=limits(target), count=len)]


def fix(body: str) -> str:
    return f"# R\n\n## Fix\n\n{body}\n"


def fenced(language: str, *lines: str) -> str:
    return "\n".join([f"```{language}", *lines, "```"])


# --- YAML ---------------------------------------------------------------------------------------


def test_yaml_is_cut_at_a_document_break_first() -> None:
    # The whole block takes 44. By lines, "a", "b", "---" and "c" would fit together (39).
    doc = fix(fenced("yaml", "a: 1", "b: 2", "---", "c: 3", "d: 4"))

    assert contents(doc, 43) == [
        fenced("yaml", "a: 1", "b: 2"),
        fenced("yaml", "---", "c: 3", "d: 4"),
    ]


MANIFEST = fenced(
    "yaml",
    "kind: Pod",
    "spec:",
    "  containers:",
    "  - name: web",
    "    image: nginx",
    "  - name: db",
    "    image: postgres",
)


def test_yaml_is_cut_at_its_shallowest_keys_then_deeper_with_the_keys_above_repeated() -> None:
    # The block takes 114 and spec alone 104, over 80: spec is cut between its containers, and
    # the second starts with the keys above it, so it still reads as spec.containers.
    assert contents(fix(MANIFEST), 80) == [
        fenced("yaml", "kind: Pod"),
        fenced("yaml", "spec:", "  containers:", "  - name: web", "    image: nginx"),
        fenced("yaml", "spec:", "  containers:", "  - name: db", "    image: postgres"),
    ]


def test_yaml_keys_above_beyond_a_quarter_of_the_target_are_left_out_from_the_outermost() -> None:
    # The two lines take 19, over 75 // 4 = 18: "spec:" is left out, the nearer key kept.
    assert contents(fix(MANIFEST), 75)[2] == fenced(
        "yaml", "  containers:", "  - name: db", "    image: postgres"
    )


def test_a_yaml_block_scalar_is_never_cut() -> None:
    # data takes 79, over 50, but the script under it is one string: it stays whole.
    script = ["data:", "  script: |", "    line one", "    line two", "    line three"]
    doc = fix(fenced("yaml", *script, "kind: ConfigMap"))

    assert contents(doc, 50) == [fenced("yaml", *script), fenced("yaml", "kind: ConfigMap")]


def test_a_yaml_comment_stays_with_the_line_after_it() -> None:
    doc = fix(fenced("yaml", "a: 1", "# the port", "b: 2"))

    assert contents(doc, 36) == [fenced("yaml", "a: 1"), fenced("yaml", "# the port", "b: 2")]


# --- Shell --------------------------------------------------------------------------------------


def test_a_shell_command_continued_on_the_next_line_is_never_cut() -> None:
    # By lines, the first command and the continued line would fit together (54 of 55).
    doc = fix(fenced("sh", "kubectl logs web", "kubectl get pods \\", "  -n web"))

    assert contents(doc, 55) == [
        fenced("sh", "kubectl logs web"),
        fenced("sh", "kubectl get pods \\", "  -n web"),
    ]


@pytest.mark.parametrize(
    "opener",
    ["cat <<EOF > a.conf", "cat <<-EOF > a.conf", "cat <<'EOF' > a.conf", 'cat <<"EOF" > a.conf'],
    ids=["plain", "dash", "single-quoted", "double-quoted"],
)
def test_a_heredoc_is_never_cut(opener: str) -> None:
    doc = fix(fenced("sh", "echo start", opener, "x", "EOF"))

    assert contents(doc, 50) == [fenced("sh", "echo start"), fenced("sh", opener, "x", "EOF")]


def test_a_blank_line_inside_a_heredoc_is_not_a_place_to_cut() -> None:
    doc = fix(fenced("sh", "cat <<EOF", "x", "", "y", "EOF", "echo done"))

    assert contents(doc, 40) == [
        fenced("sh", "cat <<EOF", "x", "", "y", "EOF"),
        fenced("sh", "echo done"),
    ]


def test_a_console_prompt_stays_with_its_output() -> None:
    # By lines, the second prompt and the first line of its output would end the first chunk.
    doc = fix(fenced("console", "$ date", "$ kubectl get pods", "NAME READY", "web 1/1"))

    assert contents(doc, 61) == [
        fenced("console", "$ date"),
        fenced("console", "$ kubectl get pods", "NAME READY", "web 1/1"),
    ]


# --- Any code -----------------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["text", ""], ids=["unknown-language", "no-language"])
def test_code_in_another_language_is_cut_between_lines(language: str) -> None:
    doc = fix(fenced(language, "long one", "long two", "long three"))
    target = 40 - (4 - len(language))  # the same room for the lines either way

    assert contents(doc, target) == [
        fenced(language, "long one", "long two"),
        fenced(language, "long three"),
    ]


@pytest.mark.parametrize("language", ["sh", "yaml", "text"])
def test_a_line_of_code_is_never_cut_even_over_the_target(language: str) -> None:
    line = "echo" + " aaaa" * 12
    doc = fix(fenced(language, line))

    assert contents(doc, 40) == [fenced(language, line)]


# --- Step text: the first sentence, as written ---------------------------------------------------

STEP = "1. Set the annotation on the\n   resource. Then wait."
KEYS = "\n".join(["   ```yaml", *(f"   k{i}: v{i}" for i in range(12)), "   ```"])
LONG_STEP = fix(f"{STEP}\n\n{KEYS}\n\n   Then check it.")


def test_the_whole_first_sentence_of_a_step_is_repeated() -> None:
    # The sentence ends on the step's second line; both lines are repeated, as written.
    assert contents(LONG_STEP, 220) == [
        f"{STEP}\n\n{KEYS}",
        f"{STEP}\n\n   Then check it.",
    ]


def test_a_first_sentence_over_the_budget_falls_back_to_the_first_line() -> None:
    # The sentence takes 52, over 200 // 4 = 50; its first line takes 28.
    assert contents(LONG_STEP, 200) == [
        STEP,
        f"1. Set the annotation on the\n\n{KEYS}\n\n   Then check it.",
    ]


@pytest.mark.parametrize(
    ("paragraph", "step"),
    [
        (STEP, STEP),
        ("1. Set the annotation:\n   it goes on the resource.", "1. Set the annotation:"),
        ("1. Run the check\n   now", "1. Run the check\n   now"),
        ("1. Run it. Then wait.", "1. Run it. Then wait."),
    ],
    ids=["wrapped", "ends-in-a-colon", "no-sentence-end", "one-line"],
)
def test_a_code_unit_names_the_first_sentence_of_its_step(paragraph: str, step: str) -> None:
    doc = fix(f"{paragraph}\n\n   ```sh\n   ls\n   ```")

    assert split_document("r.md", doc).code_units[0].steps == (step,)
