"""The sweep's reports (S2-14b): each setting's, the comparison, and the baseline read back.

- A setting's report is the S2-14a report with two more rows: how many chunks the reader could
  read, and whether the heading prefix was embedded, saying in words that full text still indexes
  the headings either way.
- The comparison puts every setting side by side, by mode, by style and for abstention, and says
  whether the stack's own setting reproduced the committed baseline.
- The baseline's overall numbers are read back from its own table, as render wrote it.
"""

from datetime import UTC, datetime
from pathlib import Path

from remitops.core.settings import RetrievalSettings
from remitops.evaluation.comparison import render_comparison
from remitops.evaluation.metrics import abstention_scores
from remitops.evaluation.report import RunInfo, read_overall, render
from remitops.evaluation.runner import (
    AbstentionOutcome,
    AbstentionReport,
    RetrievalReport,
    Summary,
)
from remitops.evaluation.sweep import SETTINGS, SettingResult

BASELINE = Path(__file__).parents[3] / "eval" / "reports" / "2027-01-01-baseline.md"
INFO = RunInfo(
    date=datetime(2027, 1, 2, 9, 30, tzinfo=UTC),
    model="text-embedding-3-small",
    dimensions=1536,
    chunker_version="5",
    generation=7,
    commits={"openshift-runbooks": "0123456789abcdef0123456789abcdef01234567"},
    settings=RetrievalSettings(),
    reader="viewer",
)


def summary(hit8: float, mrr: float, count: int = 60) -> Summary:
    return Summary(count=count, hit_at={1: 0.25, 3: 0.5, 5: 0.75, 8: hit8}, mrr=mrr, ndcg=0.6)


def reports(hit8: float, mrr: float) -> tuple[RetrievalReport, ...]:
    return tuple(
        RetrievalReport(
            mode=mode,
            overall=summary(hit8, mrr),
            by_source={"openshift-runbooks": summary(hit8, mrr)},
            by_style={"name": summary(1.0, 0.9, 30), "symptom": summary(hit8, mrr, 30)},
            questions=(),
        )
        for mode in ("hybrid", "vector", "text")
    )


ABSTENTION = AbstentionReport(
    scores=abstention_scores([True, True, False, False], [True, False, False, False]),
    outcomes=(AbstentionOutcome("Why is Vault sealed?", True, True, 0.31),),
)


def rendered(**info: object) -> str:
    return render(
        RunInfo(**{**INFO.__dict__, **info}),  # type: ignore[arg-type]
        retrieval_description="r",
        retrieval=reports(0.9, 0.7),
        abstention_description="a",
        abstention=ABSTENTION,
    )


# --- A setting's report ------------------------------------------------------------------------


def test_a_settings_report_says_how_many_chunks_were_read() -> None:
    assert "| Chunks read | 1,783 |" in rendered(chunks=1783)


def test_a_settings_report_says_whether_the_prefix_was_embedded() -> None:
    off = rendered(heading_prefix=False)
    on = rendered(heading_prefix=True)

    assert "| Heading prefix | not embedded; full text still indexes the headings |" in off
    assert "| Heading prefix | embedded; full text indexes the headings |" in on


def test_the_baseline_report_has_neither_row() -> None:
    # S2-14a's report, as committed: nothing said that was not measured.
    text = rendered()

    assert "Chunks read" not in text
    assert "Heading prefix" not in text


# --- The baseline read back --------------------------------------------------------------------


def test_the_overall_numbers_are_read_back_as_render_wrote_them() -> None:
    assert read_overall(rendered()) == {
        "hybrid": (0.9, 0.7),
        "vector": (0.9, 0.7),
        "text": (0.9, 0.7),
    }


def test_the_committed_baseline_is_read() -> None:
    assert read_overall(BASELINE.read_text(encoding="utf-8")) == {
        "hybrid": (0.867, 0.556),
        "vector": (0.950, 0.768),
        "text": (0.400, 0.226),
    }


# --- The comparison ----------------------------------------------------------------------------


def results() -> list[SettingResult]:
    return [
        SettingResult(
            setting, chunks=1000 + i, retrieval=reports(0.8 + i / 100, 0.6), abstention=ABSTENTION
        )
        for i, setting in enumerate(SETTINGS)
    ]


def comparison(found: list[str]) -> str:
    return render_comparison(
        INFO,
        results(),
        baseline="2027-01-01-baseline.md",
        differences=found,
        retrieval_description="r",
        abstention_description="a",
    )


def test_the_comparison_has_a_row_per_setting_and_mode_with_its_chunks() -> None:
    text = comparison([])

    assert "| 500-prefix | hybrid | 1,000 | 0.250 | 0.750 | 0.800 | 0.600 | 0.600 |" in text
    assert "| 800-no-prefix | text | 1,005 | 0.250 | 0.750 | 0.850 | 0.600 | 0.600 |" in text


def test_the_comparison_splits_by_style() -> None:
    text = comparison([])

    assert "| 300-prefix | vector | name | 1.000 | 0.900 |" in text
    assert "| 300-prefix | vector | symptom | 0.820 | 0.600 |" in text


def test_the_comparison_puts_abstention_side_by_side() -> None:
    assert "| 500-no-prefix | 1.000 | 0.500 | 2 of 2 |" in comparison([])


def test_the_comparison_says_the_baseline_was_reproduced() -> None:
    text = comparison([])

    assert "2027-01-01-baseline.md" in text
    assert "500-prefix reproduced the baseline" in text


def test_the_comparison_names_each_difference_from_the_baseline() -> None:
    text = comparison(["hybrid: Hit@8 0.800, baseline 0.867"])

    assert "did not reproduce the baseline" in text
    assert "hybrid: Hit@8 0.800, baseline 0.867" in text


def test_the_comparison_says_what_the_prefix_switch_leaves_alone() -> None:
    assert "full text indexes the headings in every setting" in comparison([])
