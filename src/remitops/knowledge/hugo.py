"""Hugo shortcodes rendered as a reader sees them, before a runbook is chunked (ADR-0007, rule 8).

Two sources are Hugo sites, and their pages hold shortcodes: {{< name args >}} and
{{% name args %}}, some paired with a closing {{< /name >}}. A reader never sees them, and in a
chunk they only blur search. Each is replaced by what the site shows, or removed:

- a shortcode with a text argument (glossary_tooltip, and any unknown one) becomes that text;
- ref and relref become the file they name; code_sample becomes "Example file: <file>";
- feature-state becomes "Feature state: Kubernetes v1.11 [stable]";
- heading becomes the site's title for it ("prerequisites" is "Before you begin");
- note, caution and warning open with "Note:" and the like; a tab opens with its name and a
  colon, so the label stays with the code under it; other paired tags just go;
- a shortcode with nothing to show (include, param, version-check, unknown ones) is removed,
  its whole line if it stood alone, else with one space before it.

An escaped shortcode, {{</* note */>}}, is how a page writes about shortcodes: it is shown as
{{< note >}} and not rendered again. Shortcodes inside code blocks are rendered too, as Hugo
does. Go and Helm templates ({{ .Values.x }}) do not start with < or %, and are left alone.

Rendering depends only on the text, so it is covered by the chunker's version.
"""

import re

# One pass over every form, so an escaped shortcode is never rendered after being unescaped.
_SHORTCODE = re.compile(
    r"\{\{<\s*/\*(?P<escaped_angle>.*?)\*/\s*>\}\}"
    r"|\{\{%\s*/\*(?P<escaped_percent>.*?)\*/\s*%\}\}"
    r"|\{\{<(?P<angle>.*?)>\}\}"
    r"|\{\{%(?P<percent>.*?)%\}\}",
    re.DOTALL,
)
_NAMED = re.compile(r'([A-Za-z_][\w-]*)\s*=\s*"([^"]*)"')
_POSITIONAL = re.compile(r'(?<![=\w])"([^"]*)"')

_REMOVED = "\ue000"  # a private-use character: marks where a shortcode left nothing

_HEADINGS = {
    "prerequisites": "Before you begin",
    "whatsnext": "What's next",
    "objectives": "Objectives",
    "cleanup": "Clean up",
    "seealso": "See also",
}
_CALLOUTS = {"note": "Note:", "caution": "Caution:", "warning": "Warning:"}
_SHOWS_NOTHING = {"include", "param", "version-check", "thirdparty-content", "tabs"}
_WRAPPERS = {"mermaid", "table", "details"}


def render(text: str) -> str:
    """The text with every Hugo shortcode replaced by what a reader sees, or removed."""
    if "{{<" not in text and "{{%" not in text:
        return text
    marked = _SHORTCODE.sub(_replace, text)
    if _REMOVED not in marked:
        return marked
    # A line holding nothing but removed shortcodes goes, with its line break.
    kept = [
        line
        for line in marked.split("\n")
        if not (_REMOVED in line and not line.replace(_REMOVED, "").strip())
    ]
    # Elsewhere a removed shortcode takes one space before it, so no double space is left.
    return "\n".join(kept).replace(f" {_REMOVED}", "").replace(_REMOVED, "")


def _replace(match: re.Match[str]) -> str:
    if match["escaped_angle"] is not None:
        return "{{<" + match["escaped_angle"] + ">}}"
    if match["escaped_percent"] is not None:
        return "{{%" + match["escaped_percent"] + "%}}"
    inner = (match["angle"] if match["angle"] is not None else match["percent"]).strip()
    closing = inner.startswith("/")
    words = inner.lstrip("/").split(maxsplit=1)  # the name may end a line
    if not words:
        return match.group()  # "{{< >}}" is not a shortcode: leave it as written
    name, arguments = words[0], words[1] if len(words) > 1 else ""
    shown = None if closing else _shown(name, arguments)
    return _REMOVED if shown is None else shown


def _shown(name: str, arguments: str) -> str | None:
    """What an opening shortcode shows, or None for nothing."""
    named = dict(_NAMED.findall(arguments))
    positional = _POSITIONAL.findall(arguments)
    if name in ("ref", "relref"):
        return positional[0] if positional else None
    if name == "feature-state":
        version = named.get("for_k8s_version", "")
        if version and not version.startswith("v"):
            version = f"v{version}"
        return f"Feature state: Kubernetes {version} [{named.get('state', '')}]"
    if name == "heading":
        key = positional[0] if positional else ""
        return _HEADINGS.get(key, key[:1].upper() + key[1:]) or None
    if name in ("code_sample", "codenew"):
        return f"Example file: {named['file']}" if "file" in named else None
    if name in _CALLOUTS:
        return _CALLOUTS[name]
    if name == "tab":
        return f"{named['name']}:" if "name" in named else None
    if name in _SHOWS_NOTHING or name in _WRAPPERS:
        return None
    return named.get("text")  # glossary_tooltip, and any shortcode not known here
