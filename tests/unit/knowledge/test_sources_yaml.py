"""The real sources/sources.yaml, pinned source by source, and SOURCES.md kept in step with it.

Changing a source, its commit or who may read it needs a change here too, so it is reviewed.
"""

from pathlib import Path

import pytest

from remitops.harness.decisions import can, effective
from remitops.harness.policy_file import load_policy
from remitops.identity.principal import Principal
from remitops.knowledge.sources import Source, load_sources, render_attributions

ROOT = Path(__file__).resolve().parents[3]
SOURCES = ROOT / "sources" / "sources.yaml"
ATTRIBUTIONS = ROOT / "SOURCES.md"
POLICY = ROOT / "policy" / "policy.yaml"

# Every role that may read runbooks. Admin manages and does not read (S2-3).
ROLES = ("viewer", "responder", "service_owner", "change_approver", "auditor")
READERS = frozenset({("role", role) for role in ROLES})

PINNED = {
    "openshift-runbooks": (
        "openshift/runbooks",
        "dbe71e8ede3341f9db8714a91b4e6a04d587b527",
        "alerts",
        "Apache-2.0",
    ),
    "prometheus-operator-runbooks": (
        "prometheus-operator/runbooks",
        "a685d14cf5128bb30e2bf935c3983decd772d885",
        "content/runbooks",
        "Apache-2.0",
    ),
    "kubernetes-debugging": (
        "kubernetes/website",
        "1f2ee10414166b51c494e4a6fb90a74056c2b455",
        "content/en/docs/tasks/debug",
        "CC-BY-4.0",
    ),
}


def sources() -> dict[str, Source]:
    return {source.name: source for source in load_sources(SOURCES)}


def test_the_declared_sources_are_exactly_these() -> None:
    assert set(sources()) == set(PINNED)


@pytest.mark.parametrize("name", PINNED)
def test_each_source_is_pinned_as_reviewed(name: str) -> None:
    source = sources()[name]

    assert (source.repository, source.commit, source.folder, source.licence) == PINNED[name]
    assert source.kind == "open_source"


@pytest.mark.parametrize("name", PINNED)
def test_open_source_runbooks_are_public_owned_by_platform_and_read_by_every_reader(
    name: str,
) -> None:
    source = sources()[name]

    assert source.classification == "public"
    assert source.owner_team == "platform"
    assert source.acl == READERS


def test_every_reader_role_may_read_runbooks_under_the_active_policy() -> None:
    # A role without runbook.read would be granted a row it can never see: a sign of a mistake.
    policy = load_policy(POLICY).policy
    for source in load_sources(SOURCES):
        for grantee_type, grantee in source.acl:
            if grantee_type == "role":
                user = Principal("s", frozenset({grantee}), frozenset(), session_id="x")
                assert can(effective(user, None, policy), "runbook.read"), (source.name, grantee)


def test_sources_md_matches_sources_yaml() -> None:
    # Written from sources.yaml: uv run python -m remitops.knowledge.sources > SOURCES.md
    assert ATTRIBUTIONS.read_text(encoding="utf-8") == render_attributions(load_sources(SOURCES))


def test_sources_md_credits_each_source_with_its_licence_and_commit() -> None:
    text = ATTRIBUTIONS.read_text(encoding="utf-8")
    for source in load_sources(SOURCES):
        assert source.attribution is not None
        assert source.attribution in text
        assert source.url in text
        assert f"`{source.licence}`" in text
