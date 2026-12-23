"""YAML for files people review: plain data only, and no entry twice.

YAML libraries keep the last of two equal entries without a word, so a reviewer could read one
rule while the code uses another. Used for policy.yaml and sources.yaml.
"""

from typing import Any

import yaml


class StrictLoader(yaml.SafeLoader):
    """Like SafeLoader, but an entry written twice in one mapping is an error."""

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


def load_strict(text: str) -> Any:
    return yaml.load(text, Loader=StrictLoader)  # noqa: S506  # StrictLoader is a SafeLoader
