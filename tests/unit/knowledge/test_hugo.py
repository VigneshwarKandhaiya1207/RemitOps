"""Hugo shortcodes are rendered before chunking (ADR-0007, rule 8).

Two sources are Hugo sites: their runbooks hold shortcodes such as {{< note >}} and
{{< glossary_tooltip text="Pod" >}}, which a reader never sees and which would only blur
search. They are replaced by what a reader sees, or removed. Go and Helm templates, which look
alike, are text and are left alone.
"""

import pytest

from remitops.knowledge.hugo import render


@pytest.mark.parametrize(
    ("text", "rendered"),
    [
        (
            'A {{< glossary_tooltip text="Pod" term_id="pod" >}} runs.',
            "A Pod runs.",
        ),
        (
            '{{<glossary_tooltip text="kube-apiserver" term_id="kube-apiserver">}} answers.',
            "kube-apiserver answers.",
        ),
        (
            'The {{< glossary_tooltip\ntext="Container Runtime" term_id="container-runtime" >}}.',
            "The Container Runtime.",
        ),
        (
            'See [the skew]({{< ref "./NodeClockSkewDetected.md" >}}).',
            "See [the skew](./NodeClockSkewDetected.md).",
        ),
        (
            '{{< feature-state for_k8s_version="v1.11" state="stable" >}}',
            "Feature state: Kubernetes v1.11 [stable]",
        ),
        (
            '{{< feature-state state="beta" for_k8s_version="1.37" >}}',
            "Feature state: Kubernetes v1.37 [beta]",
        ),
        ('## {{% heading "prerequisites" %}}', "## Before you begin"),
        ('## {{% heading "whatsnext" %}}', "## What's next"),
        ('## {{% heading "synopsis" %}}', "## Synopsis"),
        (
            '{{% code_sample file="debug/termination.yaml" %}}',
            "Example file: debug/termination.yaml",
        ),
        (
            '{{% code_sample language="yaml" file="application/shell-demo.yaml" %}}',
            "Example file: application/shell-demo.yaml",
        ),
        ('{{< mytip text="Read the logs" >}} first.', "Read the logs first."),
    ],
    ids=[
        "glossary",
        "glossary-without-spaces",
        "glossary-over-two-lines",
        "ref",
        "feature-state",
        "feature-state-in-another-order",
        "heading-prerequisites",
        "heading-whatsnext",
        "heading-unknown",
        "code-sample",
        "code-sample-with-language",
        "unknown-with-text",
    ],
)
def test_a_shortcode_becomes_what_a_reader_sees(text: str, rendered: str) -> None:
    assert render(text) == rendered


@pytest.mark.parametrize(
    ("text", "rendered"),
    [
        ("{{< note >}}\nRestart it first.\n{{< /note >}}\n", "Note:\nRestart it first.\n"),
        ("{{% caution %}}\nBack it up.\n{{% /caution %}}\n", "Caution:\nBack it up.\n"),
        ("{{< warning >}}\nData is lost.\n{{< /warning >}}\n", "Warning:\nData is lost.\n"),
        (
            "{{< mermaid >}}\ngraph TD;\n  A-->B;\n{{< /mermaid >}}\n",
            "graph TD;\n  A-->B;\n",
        ),
        (
            '{{< table caption="Ports" >}}\n| Port |\n|---|\n| 443 |\n{{< /table >}}\n',
            "| Port |\n|---|\n| 443 |\n",
        ),
    ],
    ids=["note", "caution", "warning", "mermaid", "table"],
)
def test_a_paired_shortcode_keeps_its_text(text: str, rendered: str) -> None:
    assert render(text) == rendered


def test_each_tab_keeps_its_label_above_its_content() -> None:
    # The label becomes a line ending in a colon, so it stays with the code after it.
    text = (
        '{{< tabs name="install" >}}\n'
        '{{% tab name="Linux" %}}\n'
        "```shell\nsudo apt-get install kubectl\n```\n"
        "{{% /tab %}}\n"
        '{{% tab name="macOS" %}}\n'
        "```shell\nbrew install kubectl\n```\n"
        "{{% /tab %}}\n"
        "{{< /tabs >}}\n"
    )

    assert render(text) == (
        "Linux:\n```shell\nsudo apt-get install kubectl\n```\n"
        "macOS:\n```shell\nbrew install kubectl\n```\n"
    )


@pytest.mark.parametrize(
    ("text", "rendered"),
    [
        ('Text.\n{{< include "task-tutorial-prereqs.md" >}}\nMore.\n', "Text.\nMore.\n"),
        ("Text.\n{{% thirdparty-content %}}\nMore.\n", "Text.\nMore.\n"),
        ("{{< version-check >}}\nCheck it.\n", "Check it.\n"),
        ('Kubernetes {{< param "version" >}} or later.', "Kubernetes or later."),
        ("Text.\n{{< shiny >}}\nMore.\n", "Text.\nMore.\n"),
    ],
    ids=["include", "thirdparty-content", "version-check", "param-inline", "unknown"],
)
def test_a_shortcode_a_reader_does_not_see_is_removed(text: str, rendered: str) -> None:
    assert render(text) == rendered


@pytest.mark.parametrize(
    ("text", "rendered"),
    [
        ("Write {{</* note */>}} to add a note.", "Write {{< note >}} to add a note."),
        ("Or {{%/* tab name=x */%}}.", "Or {{% tab name=x %}}."),
    ],
    ids=["angle", "percent"],
)
def test_an_escaped_shortcode_is_shown_as_written(text: str, rendered: str) -> None:
    # Hugo shows {{</* x */>}} as {{< x >}}: it is how a page writes about shortcodes.
    assert render(text) == rendered


@pytest.mark.parametrize(
    "text",
    [
        "image: {{ .Values.image.repository }}:{{ .Values.image.tag }}",
        "{{- if .Values.enabled }}\nkind: Deployment\n{{- end }}",
        "kubectl get pods -o go-template='{{range .items}}{{.metadata.name}}{{end}}'",
        "docker inspect -f '{{.State.Status}}' web",
        "A plain runbook with no markup at all.\n",
        "",
        "An empty {{< >}} or {{% / %}} is not a shortcode.",
    ],
    ids=[
        "helm-values",
        "helm-control",
        "go-template",
        "docker-format",
        "plain",
        "empty",
        "empty-shortcode",
    ],
)
def test_go_and_helm_templates_and_plain_text_are_left_alone(text: str) -> None:
    assert render(text) == text


def test_shortcodes_inside_a_code_block_are_rendered_as_hugo_does() -> None:
    text = '```shell\nkubectl version  # {{< param "version" >}}\n```\n'

    assert render(text) == "```shell\nkubectl version  #\n```\n"


def test_rendered_text_has_no_shortcodes_left() -> None:
    # Without escaped shortcodes, which render to shortcodes on purpose, nothing is left to
    # render: the chunker renders once, and this is what makes once enough.
    text = (
        '## {{% heading "prerequisites" %}}\n\n{{< note >}}\nA {{< glossary_tooltip text="Pod"'
        ' term_id="pod" >}} and {{< shiny >}}.\n{{< /note >}}\n'
    )
    once = render(text)

    assert "{{<" not in once and "{{%" not in once
    assert render(once) == once
