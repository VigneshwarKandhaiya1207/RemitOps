"""The report committed under eval/reports/ (S2-14a): the numbers, and enough to trust them.

It says when it ran (UTC) and with what: the model, the chunker and how the stored corpus was
chunked, the corpus generation, the source commits and the retrieval settings. Then what the
question sets are and who wrote them, each mode's numbers overall, by source and by style, the
abstention scores, and the mistakes question by question. A value that cannot be computed is
written n/a, never 0.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from remitops.core.settings import RetrievalSettings
from remitops.evaluation.runner import NDCG_K, AbstentionReport, K, RetrievalReport, Summary


@dataclass(frozen=True)
class RunInfo:
    date: datetime
    model: str
    dimensions: int
    chunker_version: str
    generation: int
    commits: Mapping[str, str]  # source name: the commit its documents were read at
    settings: RetrievalSettings
    reader: str  # the role the questions were asked as
    chunking: tuple[str, ...] = ()  # how the stored documents were chunked, as recorded
    chunks: int | None = None  # how many chunks the reader could read (S2-14b)
    heading_prefix: bool | None = None  # whether chunks were embedded with it (S2-14b)


def render(
    info: RunInfo,
    *,
    retrieval_description: str,
    retrieval: Sequence[RetrievalReport],
    abstention_description: str,
    abstention: AbstentionReport,
) -> str:
    lines = [
        "# Retrieval and abstention evaluation",
        "",
        "| Run | |",
        "|---|---|",
        f"| Date (UTC) | {info.date.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')} |",
        f"| Embedding model | {info.model} ({info.dimensions} dimensions) |",
        f"| Chunker version | {info.chunker_version} |",
        *(f"| Chunking, as stored | `{chunking}` |" for chunking in info.chunking),
        *_measured(info),
        f"| Corpus generation | {info.generation} |",
        *(f"| Source `{name}` | commit `{sha}` |" for name, sha in sorted(info.commits.items())),
        f"| Retrieval settings | `{settings_line(info.settings)}` |",
        f"| Asked as | {info.reader}, under row-level security, with no cache |",
        "",
        "## Question sets",
        "",
        f"- **Retrieval:** {retrieval_description}",
        f"- **Abstention:** {abstention_description}",
        "",
        "## Retrieval",
        "",
        "A question's rank is where the first chunk holding its anchored answer appears. "
        f"Hit@k is the share ranked within k; MRR the mean of 1/rank; nDCG@{NDCG_K} binary.",
        "",
        _header("Mode"),
        _rule(1),
        *(f"| {report.mode} | {_numbers(report.overall)}" for report in retrieval),
        "",
        "### By source",
        "",
        _header("Mode", "Source"),
        _rule(2),
        *(
            f"| {report.mode} | {name} | {_numbers(summary)}"
            for report in retrieval
            for name, summary in report.by_source.items()
        ),
        "",
        "### By style",
        "",
        _header("Mode", "Style"),
        _rule(2),
        *(
            f"| {report.mode} | {name} | {_numbers(summary)}"
            for report in retrieval
            for name, summary in report.by_style.items()
        ),
        "",
        "## Abstention",
        "",
        "The evidence gate (S2-9) at the settings' threshold decides each question.",
        "",
        "| Measure | Value |",
        "|---|---|",
        f"| Should be refused | {abstention.scores.should_abstain} |",
        f"| Refused | {abstention.scores.abstained} |",
        f"| Refused correctly | {abstention.scores.correct} |",
        f"| Precision | {value(abstention.scores.precision)} |",
        f"| Recall | {value(abstention.scores.recall)} |",
        f"| Answerable answered | {abstention.scores.answered} of {abstention.scores.answerable} |",
        "",
        "## Mistakes",
        "",
    ]
    lines += _missed(retrieval)
    lines += _wrongly_decided(abstention)
    return "\n".join(lines).rstrip("\n") + "\n"  # one final newline, as committed files end


def read_overall(report: str) -> dict[str, tuple[float, float]]:
    """Each mode's Hit@8 and MRR, from the overall table of a report render wrote."""
    lines = report.splitlines()
    start = lines.index(_header("Mode")) + 2  # past the header and its rule
    found: dict[str, tuple[float, float]] = {}
    for line in lines[start:]:
        if not line.startswith("| "):
            break
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        # mode, questions, Hit@k for each k, MRR, nDCG
        found[cells[0]] = (float(cells[1 + len(K)]), float(cells[2 + len(K)]))
    return found


def _measured(info: RunInfo) -> list[str]:
    """The rows a sweep's run adds; a report that did not measure them has neither."""
    rows = []
    if info.chunks is not None:
        rows.append(f"| Chunks read | {info.chunks:,} |")
    if info.heading_prefix is not None:
        rows.append(f"| Heading prefix | {_prefix(info.heading_prefix)} |")
    return rows


def _prefix(embedded: bool) -> str:
    if embedded:
        return "embedded; full text indexes the headings"
    return "not embedded; full text still indexes the headings"


def _missed(retrieval: Sequence[RetrievalReport]) -> list[str]:
    rows = [
        f"| {report.mode} | {result.source} | {result.style} | {result.question} |"
        for report in retrieval
        for result in report.questions
        if result.rank is None or result.rank > NDCG_K
    ]
    if not rows:
        return [f"Every answer was found within the top {NDCG_K} in every mode.", ""]
    return [
        f"### Not found within the top {NDCG_K}",
        "",
        "| Mode | Source | Style | Question |",
        "|---|---|---|---|",
        *rows,
        "",
    ]


def _wrongly_decided(abstention: AbstentionReport) -> list[str]:
    wrong = [o for o in abstention.outcomes if o.expected_abstain != o.abstained]
    if not wrong:
        return ["Every abstention decision was as expected.", ""]
    return [
        "### Abstention decisions not as expected",
        "",
        "| Question | Expected | Decided | Best similarity |",
        "|---|---|---|---|",
        *(
            f"| {o.question} | {_decision(o.expected_abstain)} | {_decision(o.abstained)} "
            f"| {value(o.best_similarity)} |"
            for o in wrong
        ),
        "",
    ]


def _header(*first: str) -> str:
    hits = " | ".join(f"Hit@{k}" for k in K)
    return f"| {' | '.join(first)} | Questions | {hits} | MRR | nDCG@{NDCG_K} |"


def _rule(leading: int) -> str:
    return "|" + "---|" * (leading + len(K) + 3)


def _numbers(summary: Summary) -> str:
    hits = " | ".join(value(summary.hit_at[k]) for k in K)
    return f"{summary.count} | {hits} | {value(summary.mrr)} | {value(summary.ndcg)} |"


def value(number: float | None) -> str:
    return "n/a" if number is None else f"{number:.3f}"


def _decision(abstain: bool) -> str:
    return "refuse" if abstain else "answer"


def settings_line(settings: RetrievalSettings) -> str:
    return (
        f"top_k={settings.top_k} k_candidates={settings.k_candidates} rrf_k={settings.rrf_k} "
        f"weight_vector={settings.weight_vector} weight_text={settings.weight_text} "
        f"weight_text_without_names={settings.weight_text_without_names} "
        f"min_relevance={dict(settings.min_relevance)} min_sources={settings.min_sources}"
    )
