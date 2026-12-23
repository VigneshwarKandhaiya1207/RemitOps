"""Reading sources.yaml: what stops the file from loading.

A source is fetched only if it is declared here, reviewed, and pinned. Anything that is not
certain is refused rather than guessed: an unknown licence, a branch name instead of a commit, a
folder that could leave the repository, a reader role that does not exist.
"""

import copy
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from remitops.knowledge.sources import ALLOWED_LICENCES, SourcesError, load_sources

COMMIT = "dbe71e8ede3341f9db8714a91b4e6a04d587b527"


def open_source() -> dict[str, Any]:
    return {
        "name": "openshift-runbooks",
        "kind": "open_source",
        "repository": "openshift/runbooks",
        "commit": COMMIT,
        "folder": "alerts",
        "licence": "Apache-2.0",
        "attribution": "OpenShift alert runbooks, by the OpenShift authors",
        "owner_team": "platform",
        "classification": "public",
        "readers": {"roles": ["viewer", "responder"]},
    }


def internal() -> dict[str, Any]:
    return {
        "name": "payments-runbooks",
        "kind": "internal",
        "repository": "example-org/payments-runbooks",
        "commit": "0" * 40,
        "folder": "runbooks",
        "owner_team": "payments",
        "classification": "internal",
        "readers": {"teams": ["payments"]},
    }


Write = Callable[[Any], Path]


@pytest.fixture
def write(tmp_path: Path) -> Write:
    def to_file(content: Any) -> Path:
        path = tmp_path / "sources.yaml"
        text = content if isinstance(content, str) else yaml.safe_dump(content, sort_keys=False)
        path.write_text(text, encoding="utf-8")
        return path

    return to_file


def changed(base: dict[str, Any], **changes: Any) -> dict[str, Any]:
    source = copy.deepcopy(base)
    for key, value in changes.items():
        if value is None:
            source.pop(key, None)
        else:
            source[key] = value
    return {"sources": [source]}


def test_a_valid_file_is_loaded(write: Write) -> None:
    first, second = load_sources(write({"sources": [open_source(), internal()]}))

    assert first.name == "openshift-runbooks"
    assert first.repository == "openshift/runbooks"
    assert first.commit == COMMIT
    assert first.licence == "Apache-2.0"
    assert second.licence is None


def test_a_source_says_where_it_comes_from_at_its_commit(write: Write) -> None:
    # The address recorded with each document: the folder as it was at the pinned commit.
    (source,) = load_sources(write({"sources": [open_source()]}))

    assert source.url == f"https://github.com/openshift/runbooks/tree/{COMMIT}/alerts"


def test_readers_become_access_entries(write: Write) -> None:
    both = changed(open_source(), readers={"roles": ["viewer"], "teams": ["payments"]})
    (source,) = load_sources(write(both))

    assert source.acl == frozenset({("role", "viewer"), ("team", "payments")})


def test_the_allowed_licences_are_few_and_named_exactly() -> None:
    # SPDX identifiers. A new one is a decision, made here with a test, not in the file.
    assert frozenset({"Apache-2.0", "CC-BY-4.0", "MIT"}) == ALLOWED_LICENCES


@pytest.mark.parametrize(
    "content",
    [
        changed(open_source(), licence="GPL-3.0-only"),
        changed(open_source(), licence="apache-2.0"),
        changed(open_source(), licence=None),
        changed(open_source(), attribution=None),
        changed(open_source(), attribution=""),
        changed(internal(), licence="Apache-2.0"),
        changed(internal(), attribution="Ours"),
    ],
    ids=[
        "licence-not-allowed",
        "licence-not-spdx",
        "open-source-without-licence",
        "open-source-without-attribution",
        "empty-attribution",
        "internal-with-licence",
        "internal-with-attribution",
    ],
)
def test_licences_are_certain(write: Write, content: dict[str, Any]) -> None:
    with pytest.raises(SourcesError):
        load_sources(write(content))


@pytest.mark.parametrize(
    "commit",
    ["main", "master", "dbe71e8", COMMIT.upper(), COMMIT + "0", "v4.17.0", ""],
    ids=["main", "master", "short", "upper-case", "too-long", "tag", "empty"],
)
def test_a_source_is_pinned_to_a_full_commit(write: Write, commit: str) -> None:
    # A branch or a tag can move: what was reviewed would no longer be what is fetched.
    with pytest.raises(SourcesError):
        load_sources(write(changed(open_source(), commit=commit)))


@pytest.mark.parametrize(
    "folder",
    ["", "/alerts", "../alerts", "alerts/../../etc", "alerts\\sub", "alerts/", "./alerts"],
    ids=["empty", "absolute", "parent", "parent-inside", "backslash", "trailing", "dot"],
)
def test_the_folder_stays_inside_the_repository(write: Write, folder: str) -> None:
    with pytest.raises(SourcesError):
        load_sources(write(changed(open_source(), folder=folder)))


def test_a_nested_folder_is_fine(write: Write) -> None:
    (source,) = load_sources(write(changed(open_source(), folder="content/en/docs/tasks/debug")))

    assert source.folder == "content/en/docs/tasks/debug"


@pytest.mark.parametrize(
    "repository",
    ["openshift", "openshift/runbooks/alerts", "https://github.com/openshift/runbooks", ""],
    ids=["owner-only", "with-path", "url", "empty"],
)
def test_a_repository_is_owner_and_name(write: Write, repository: str) -> None:
    with pytest.raises(SourcesError):
        load_sources(write(changed(open_source(), repository=repository)))


@pytest.mark.parametrize(
    "readers",
    [
        {},
        {"roles": []},
        {"roles": ["superuser"]},
        {"roles": ["viewer"], "principals": ["someone"]},
        {"teams": [""]},
    ],
    ids=["none", "empty-roles", "unknown-role", "unknown-kind", "empty-team"],
)
def test_readers_are_known_and_not_empty(write: Write, readers: dict[str, Any]) -> None:
    # A source nobody may read would be stored for nothing; an unknown role is a typo.
    with pytest.raises(SourcesError):
        load_sources(write(changed(open_source(), readers=readers)))


@pytest.mark.parametrize(
    "changes",
    [
        {"owner_team": None},
        {"owner_team": ""},
        {"classification": "secret"},
        {"kind": "vendor"},
        {"name": "Payments Runbooks"},
        {"comment": "not a field"},
    ],
    ids=[
        "internal-without-owner-team",
        "empty-owner-team",
        "unknown-classification",
        "unknown-kind",
        "name-not-a-slug",
        "unknown-field",
    ],
)
def test_every_other_field_is_checked(write: Write, changes: dict[str, Any]) -> None:
    with pytest.raises(SourcesError):
        load_sources(write(changed(internal(), **changes)))


def test_two_sources_cannot_share_a_name(write: Write) -> None:
    other = {**internal(), "name": "openshift-runbooks"}

    with pytest.raises(SourcesError, match="openshift-runbooks"):
        load_sources(write({"sources": [open_source(), other]}))


def test_an_entry_written_twice_is_refused(write: Write) -> None:
    # YAML keeps the last of two equal entries without a word: a reviewer would read one licence
    # while the code used another.
    text = yaml.safe_dump({"sources": [open_source()]}, sort_keys=False)
    twice = "  licence: Apache-2.0\n  licence: GPL-3.0-only\n"
    text = text.replace("  licence: Apache-2.0\n", twice)

    with pytest.raises(SourcesError, match="duplicate"):
        load_sources(write(text))


@pytest.mark.parametrize("content", ["", "sources: []", "[]", "sources: [1]", ": :"])
def test_a_file_that_is_not_a_list_of_sources_is_refused(write: Write, content: str) -> None:
    with pytest.raises(SourcesError):
        load_sources(write(content))


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SourcesError):
        load_sources(tmp_path / "absent.yaml")
