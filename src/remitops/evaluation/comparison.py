"""The chunk-limit comparison (S2-14b): every setting side by side, in one committed report.

It says what changed between settings and what did not, whether the stack's own setting gave the
committed baseline's numbers again (so the isolated run can be trusted), and then each setting's
numbers by mode, by style and for abstention. Each setting's own report holds the rest, mistakes
included. A value that cannot be computed is written n/a, never 0.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC
from typing import TYPE_CHECKING

from remitops.evaluation.report import RunInfo, settings_line, value
from remitops.evaluation.runner import NDCG_K

if TYPE_CHECKING:
    from remitops.evaluation.sweep import SettingResult

TOLERANCE_WORDS = "0.05 in Hit@8 and MRR, in every mode"


def render_comparison(
    info: RunInfo,
    results: Sequence[SettingResult],
    *,
    baseline: str,
    differences: Sequence[str],
    retrieval_description: str,
    abstention_description: str,
) -> str:
    first = results[0].setting.name if results else "the first setting"
    lines = [
        "# Chunk limits compared",
        "",
        "| Run | |",
        "|---|---|",
        f"| Date (UTC) | {info.date.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')} |",
        f"| Embedding model | {info.model} ({info.dimensions} dimensions) |",
        f"| Chunker version | {info.chunker_version} |",
        *(f"| Source `{name}` | commit `{sha}` |" for name, sha in sorted(info.commits.items())),
        f"| Retrieval settings | `{settings_line(info.settings)}` |",
        f"| Asked as | {info.reader}, under row-level security, with no cache |",
        "",
        "## Question sets",
        "",
        f"- **Retrieval:** {retrieval_description}",
        f"- **Abstention:** {abstention_description}",
        "",
        "## What changed between settings",
        "",
        "Only the chunk target and whether the heading prefix is embedded. The overlap, the merge "
        "floor and the code ceiling are the same in every setting, and full text indexes the "
        "headings in every setting: the prefix switch changes only the text that is embedded. "
        "Each setting chunked the same sources again, in one database of its own.",
        "",
        "## Reproduction",
        "",
        *_reproduction(first, baseline, differences),
        "",
        "## Retrieval",
        "",
        f"| Setting | Mode | Chunks | Hit@1 | Hit@5 | Hit@8 | MRR | nDCG@{NDCG_K} |",
        "|---|---|---|---|---|---|---|---|",
        *(
            f"| {result.setting.name} | {report.mode} | {result.chunks:,} "
            f"| {value(report.overall.hit_at[1])} | {value(report.overall.hit_at[5])} "
            f"| {value(report.overall.hit_at[8])} | {value(report.overall.mrr)} "
            f"| {value(report.overall.ndcg)} |"
            for result in results
            for report in result.retrieval
        ),
        "",
        "### By style",
        "",
        "| Setting | Mode | Style | Hit@8 | MRR |",
        "|---|---|---|---|---|",
        *(
            f"| {result.setting.name} | {report.mode} | {style} "
            f"| {value(summary.hit_at[8])} | {value(summary.mrr)} |"
            for result in results
            for report in result.retrieval
            for style, summary in report.by_style.items()
        ),
        "",
        "## Abstention",
        "",
        "| Setting | Precision | Recall | Answerable answered |",
        "|---|---|---|---|",
        *(
            f"| {result.setting.name} | {value(result.abstention.scores.precision)} "
            f"| {value(result.abstention.scores.recall)} "
            f"| {result.abstention.scores.answered} of {result.abstention.scores.answerable} |"
            for result in results
        ),
    ]
    return "\n".join(lines) + "\n"


def _reproduction(first: str, baseline: str, differences: Sequence[str]) -> list[str]:
    if not differences:
        return [
            f"{first} reproduced the baseline (`{baseline}`) within {TOLERANCE_WORDS}, so the "
            "isolated database answers as the stack's does."
        ]
    return [
        f"{first} did not reproduce the baseline (`{baseline}`) within {TOLERANCE_WORDS}, so the "
        "sweep stopped after it:",
        "",
        *(f"- {difference}" for difference in differences),
    ]
