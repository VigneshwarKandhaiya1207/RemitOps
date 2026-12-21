"""Reads policy.yaml. A file that is not a complete, valid policy is refused, never half-used.

The fingerprint identifies the rules rather than the text, so comments, line endings and the
order of entries do not matter. It is a SHA-256 of ``content``, the rules in one fixed form.
"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from remitops.harness.policy import Policy


class PolicyError(Exception):
    """The policy cannot be used. The message says why; a policy contains no secrets."""


@dataclass(frozen=True)
class LoadedPolicy:
    policy: Policy
    content: str  # the rules as JSON, as kept in the version history
    fingerprint: str


def load_policy(path: Path) -> LoadedPolicy:
    try:
        text = path.read_text(encoding="utf-8")
        policy = Policy.model_validate(yaml.load(text, Loader=_StrictLoader))  # noqa: S506
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as error:
        raise PolicyError(f"{path}: {error}") from error
    content = _fixed_form(policy)
    return LoadedPolicy(policy, content, hashlib.sha256(content.encode()).hexdigest())


class _StrictLoader(yaml.SafeLoader):
    """Plain data only, like SafeLoader, and no entry twice.

    YAML libraries keep the last of two equal entries without a word, so a reviewer could read
    one rule while the code uses another.
    """

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[str] = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode):
                continue
            if key.value in seen:
                line = key.start_mark.line + 1
                raise yaml.YAMLError(f"duplicate entry {key.value!r} in line {line}")
            seen.add(key.value)
        return super().construct_mapping(node, deep=deep)


def _fixed_form(policy: Policy) -> str:
    """The rules as JSON, the same text for the same rules in every process.

    Sets have no order of their own, so they are sorted. Only what the file says is included: a
    default added to the schema later must not change the fingerprint of an old policy.
    """
    rules = policy.model_dump(exclude_unset=True)
    return json.dumps(rules, sort_keys=True, separators=(",", ":"), default=sorted)
