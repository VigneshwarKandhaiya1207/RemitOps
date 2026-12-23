"""Reads sources/sources.yaml: the only places RemitOps may take documents from.

A file that is not a complete, valid list of sources is refused, never half-used. What is not
certain is refused rather than guessed: a licence outside the allow-list, a branch or tag instead
of a full commit (either can move, so what was reviewed would not be what is fetched), a folder
that could leave the repository, a reader role that does not exist.

Run as a module, it writes SOURCES.md, the attribution page, from the same file:

    uv run python -m remitops.knowledge.sources > SOURCES.md
"""

import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Annotated, Literal, Self, get_args

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from remitops.core.strict_yaml import load_strict
from remitops.identity.tokens import ROLES

# SPDX identifiers. Adding one is a decision, pinned by a test.
Licence = Literal["Apache-2.0", "CC-BY-4.0", "MIT"]
ALLOWED_LICENCES: frozenset[str] = frozenset(get_args(Licence))

SOURCES_FILE = Path(__file__).resolve().parents[3] / "sources" / "sources.yaml"

_SEGMENT = r"[A-Za-z0-9_-][A-Za-z0-9._-]*"  # no ".", no "..", nothing hidden
Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]*$")]
Repository = Annotated[str, Field(pattern=rf"^[A-Za-z0-9][A-Za-z0-9-]*/{_SEGMENT}$")]
Commit = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
Folder = Annotated[str, Field(pattern=rf"^{_SEGMENT}(/{_SEGMENT})*$")]
Text = Annotated[str, Field(min_length=1)]


class SourcesError(Exception):
    """sources.yaml cannot be used. The message says why; the file contains no secrets."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Readers(_Strict):
    """Who may read a source's documents. Each becomes a row in document_acl."""

    roles: frozenset[str] = frozenset()
    teams: frozenset[Text] = frozenset()

    @field_validator("roles")
    @classmethod
    def _known_roles(cls, roles: frozenset[str]) -> frozenset[str]:
        unknown = roles - ROLES
        if unknown:
            raise ValueError(f"unknown roles: {sorted(unknown)}")
        return roles

    @model_validator(mode="after")
    def _someone(self) -> Self:
        if not self.roles and not self.teams:
            raise ValueError("a source nobody may read would be stored for nothing")
        return self


class Source(_Strict):
    name: Name
    kind: Literal["open_source", "internal"]
    repository: Repository  # owner/name on GitHub
    commit: Commit
    folder: Folder  # only Markdown under this folder is taken
    licence: Licence | None = None
    attribution: Text | None = None  # how the source is credited in SOURCES.md
    owner_team: Text
    classification: Literal["public", "internal", "confidential"]
    readers: Readers

    @model_validator(mode="after")
    def _licence_matches_kind(self) -> Self:
        if self.kind == "open_source" and (self.licence is None or self.attribution is None):
            raise ValueError("an open-source source needs a licence and an attribution")
        if self.kind == "internal" and (self.licence is not None or self.attribution is not None):
            raise ValueError("an internal source has no licence and no attribution")
        return self

    @property
    def url(self) -> str:
        """The folder as it was at the pinned commit."""
        return f"https://github.com/{self.repository}/tree/{self.commit}/{self.folder}"

    @property
    def acl(self) -> frozenset[tuple[str, str]]:
        """(grantee_type, grantee) pairs, as document_acl stores them."""
        return frozenset(
            {("role", role) for role in self.readers.roles}
            | {("team", team) for team in self.readers.teams}
        )


class _File(_Strict):
    sources: tuple[Source, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_names(self) -> Self:
        seen: set[str] = set()
        for source in self.sources:
            if source.name in seen:
                raise ValueError(f"two sources are named {source.name!r}")
            seen.add(source.name)
        return self


def load_sources(path: Path = SOURCES_FILE) -> tuple[Source, ...]:
    try:
        text = path.read_text(encoding="utf-8")
        return _File.model_validate(load_strict(text)).sources
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as error:
        raise SourcesError(f"{path}: {error}") from error


def render_attributions(sources: Iterable[Source]) -> str:
    """SOURCES.md: each open-source source with its attribution, licence and pinned address."""
    lines = [
        "# Sources",
        "",
        "The open-source documents RemitOps reads, and the licence each is used under. This page",
        "is written from `sources/sources.yaml`; a test checks that the two match.",
        "",
        "Each source is fetched at the commit given here and at no other. RemitOps stores its",
        "Markdown split into sections for search; the wording is not changed.",
    ]
    for source in sources:
        if source.kind != "open_source":
            continue
        lines += [
            "",
            f"## {source.name}",
            "",
            f"- {source.attribution}",
            f"- Licence: `{source.licence}`",
            f"- Source: {source.url}",
        ]
    return "\n".join(lines) + "\n"


def main() -> None:
    sys.stdout.buffer.write(render_attributions(load_sources()).encode("utf-8"))


if __name__ == "__main__":
    main()
