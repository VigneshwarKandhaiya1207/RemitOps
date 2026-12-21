"""Reading policy.yaml: what stops the file from loading, and how two versions are compared.

The fingerprint covers the rules, not the text. A new comment is the same policy; one changed
permission is another. It is what stops one version number from meaning two things.
"""

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from remitops.harness.policy import Policy
from remitops.harness.policy_file import PolicyError, load_policy
from tests.unit.harness.test_policy import valid

TEXT = yaml.safe_dump(valid(), sort_keys=False)

Write = Callable[[str | bytes], Path]


@pytest.fixture
def write(tmp_path: Path) -> Write:
    def to_file(content: str | bytes) -> Path:
        path = tmp_path / "policy.yaml"
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        return path

    return to_file


def test_a_valid_file_is_loaded(write: Write) -> None:
    loaded = load_policy(write(TEXT))

    assert loaded.policy == Policy.model_validate(valid())


# --- The fingerprint -------------------------------------------------------------------------


def reordered() -> str:
    policy = valid()
    policy["roles"] = dict(reversed(policy["roles"].items()))
    policy["roles"]["viewer"]["capabilities"].reverse()
    return yaml.safe_dump(policy, sort_keys=False)


@pytest.mark.parametrize(
    "same_rules",
    [f"# Reviewed in December.\n{TEXT}", TEXT.replace("\n", "\r\n"), reordered()],
    ids=["comment", "windows-line-endings", "another-order"],
)
def test_the_same_rules_have_the_same_fingerprint(write: Write, same_rules: str) -> None:
    original = load_policy(write(TEXT)).fingerprint

    assert load_policy(write(same_rules)).fingerprint == original


def test_a_changed_rule_changes_the_fingerprint(write: Write) -> None:
    original = load_policy(write(TEXT)).fingerprint

    changed = TEXT.replace("prod: none", "prod: low")

    assert changed != TEXT
    assert load_policy(write(changed)).fingerprint != original


def test_the_fingerprint_is_the_same_in_every_process(write: Write) -> None:
    # Python orders sets differently in each process. A fingerprint that depended on that would
    # call the same file a different policy after a restart.
    path = write(TEXT)
    program = (
        "import sys; from pathlib import Path;"
        "from remitops.harness.policy_file import load_policy;"
        "print(load_policy(Path(sys.argv[1])).fingerprint)"
    )

    seen = {
        subprocess.run(  # noqa: S603 - our own interpreter and program
            [sys.executable, "-c", program, str(path)],
            env=os.environ | {"PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        ).stdout.strip()
        for seed in ("1", "2", "3")
    }

    assert seen == {load_policy(path).fingerprint}


def test_the_fingerprint_covers_the_content_that_is_kept(write: Write) -> None:
    # The content goes into the version history: anyone can check it against the fingerprint.
    loaded = load_policy(write(TEXT))

    assert hashlib.sha256(loaded.content.encode()).hexdigest() == loaded.fingerprint
    kept = json.loads(loaded.content)
    assert Policy.model_validate(kept) == loaded.policy
    # Only what the file says. With defaults included, a new optional field in the schema would
    # change the fingerprint of every old policy.
    assert set(kept["roles"]["viewer"]) == {"capabilities"}


# --- Refused files ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        "",
        "roles: [",
        "- a list",
        TEXT.encode("utf-16"),
        f"{TEXT}---\n{TEXT}",
        f"{TEXT}extra: !!python/object/apply:os.getcwd []\n",
        TEXT.replace("prod: none", "prod: high"),
    ],
    ids=[
        "empty",
        "broken-yaml",
        "not-a-policy",
        "not-utf-8",
        "two-documents",
        "runs-python",
        "breaks-a-rule",
    ],
)
def test_a_file_that_is_not_a_valid_policy_is_refused(write: Write, content: str | bytes) -> None:
    with pytest.raises(PolicyError):
        load_policy(write(content))


@pytest.mark.parametrize(
    ("before", "after", "name"),
    [
        ("  viewer:\n", "  viewer:\n    capabilities: [audit.read]\n  viewer:\n", "viewer"),
        ("  prod: none\n", "  prod: none\n  prod: low\n", "prod"),
        ("  prod: none\n", '  prod: none\n  "prod": low\n', "prod"),
    ],
    ids=["role", "environment", "written-with-quotes"],
)
def test_a_duplicate_entry_is_refused(write: Write, before: str, after: str, name: str) -> None:
    # YAML libraries keep the last one silently: a reviewer could read one rule and the code
    # use another.
    content = TEXT.replace(before, after)
    assert content != TEXT

    with pytest.raises(PolicyError, match=f"duplicate entry '{name}'"):
        load_policy(write(content))


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(PolicyError):
        load_policy(tmp_path / "policy.yaml")


def test_the_error_names_the_file_and_the_mistake(write: Write) -> None:
    path = write(TEXT.replace("prod: none", "prod: high"))

    with pytest.raises(PolicyError) as raised:
        load_policy(path)

    assert str(path) in str(raised.value)
    assert "autonomy.prod" in str(raised.value)
