"""Reads policy.yaml. A file that is not a complete, valid policy is refused, never half-used.

The fingerprint identifies the rules rather than the text, so comments, line endings and the
order of entries do not matter. It is a SHA-256 of ``content``, the rules in one fixed form.
"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import ValidationError

from remitops.core.strict_yaml import load_strict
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
        policy = Policy.model_validate(load_strict(text))
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as error:
        raise PolicyError(f"{path}: {error}") from error
    content = _fixed_form(policy)
    return LoadedPolicy(policy, content, hashlib.sha256(content.encode()).hexdigest())


def _fixed_form(policy: Policy) -> str:
    """The rules as JSON, the same text for the same rules in every process.

    Sets have no order of their own, so they are sorted. Only what the file says is included: a
    default added to the schema later must not change the fingerprint of an old policy.
    """
    rules = policy.model_dump(exclude_unset=True)
    return json.dumps(rules, sort_keys=True, separators=(",", ":"), default=sorted)
