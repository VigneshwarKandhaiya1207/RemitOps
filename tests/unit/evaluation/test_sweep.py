"""The chunk-limit sweep's rules (S2-14b), without a database.

- It runs only against a database of its own: on this machine, and named remitops_eval. The
  stack's database and Supabase's are both named postgres, so neither can be written by mistake.
- Six settings, 300, 500 and 800 tokens with and without the heading prefix, the stack's own
  (500 with the prefix) first, so the isolated run can be checked against the committed baseline
  before anything else is measured.
- Only the target changes; the overlap, the merge floor and the code ceiling come from settings.
- A report that exists is never replaced, checked before the first setting runs.
"""

from pathlib import Path

import pytest

from remitops.core.settings import KnowledgeSettings
from remitops.evaluation.metrics import abstention_scores
from remitops.evaluation.runner import AbstentionReport, RetrievalReport, Summary
from remitops.evaluation.sweep import (
    EVAL_DATABASE,
    SETTINGS,
    NotIsolated,
    Setting,
    SettingResult,
    check_isolated,
    check_new,
    differences,
    limits_for,
    planned_outputs,
)

# --- Isolation ---------------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_a_local_database_named_for_the_evaluation_is_accepted(host: str) -> None:
    check_isolated(f"postgresql+psycopg://remitops_ingest:pw@{host}:5435/{EVAL_DATABASE}")


def test_the_evaluation_database_has_its_own_name() -> None:
    assert EVAL_DATABASE == "remitops_eval"


@pytest.mark.parametrize(
    "url",
    [
        # The stack's database, published on this machine: refused by its name.
        "postgresql+psycopg://remitops_ingest:secret-pw@127.0.0.1:5433/postgres",
        # Inside Compose, the stack's Postgres by its service name.
        "postgresql+psycopg://remitops_ingest:secret-pw@postgres:5432/remitops_eval",
        # A hosted database, whatever it is called (a made-up host, as in every test).
        "postgresql+psycopg://remitops_ingest:secret-pw@pooler.example:6543/remitops_eval",
        "postgresql+psycopg://remitops_ingest:secret-pw@127.0.0.1:5435/remitops_evaluation",
    ],
)
def test_any_other_database_is_refused_without_its_password(url: str) -> None:
    with pytest.raises(NotIsolated) as refused:
        check_isolated(url)

    assert "secret-pw" not in str(refused.value)


# --- Settings ----------------------------------------------------------------------------------


def test_six_settings_the_stacks_own_first() -> None:
    assert SETTINGS == (
        Setting(500, heading_prefix=True),
        Setting(500, heading_prefix=False),
        Setting(300, heading_prefix=True),
        Setting(300, heading_prefix=False),
        Setting(800, heading_prefix=True),
        Setting(800, heading_prefix=False),
    )


def test_each_setting_has_a_name_for_its_report() -> None:
    assert [setting.name for setting in SETTINGS] == [
        "500-prefix",
        "500-no-prefix",
        "300-prefix",
        "300-no-prefix",
        "800-prefix",
        "800-no-prefix",
    ]


def test_only_the_target_changes() -> None:
    knowledge = KnowledgeSettings(
        chunk_overlap=0.2, chunk_merge_below_tokens=50, chunk_code_max_tokens=2000
    )

    limits = limits_for(Setting(300, heading_prefix=False), knowledge)

    assert limits.target_tokens == 300
    assert (limits.overlap, limits.merge_below_tokens, limits.code_max_tokens) == (0.2, 50, 2000)


# --- Reports -----------------------------------------------------------------------------------


def test_each_setting_and_the_comparison_get_a_report(tmp_path: Path) -> None:
    paths = planned_outputs(tmp_path, "2027-01-02-chunking")

    assert [path.name for path in paths] == [
        *(f"2027-01-02-chunking-{setting.name}.md" for setting in SETTINGS),
        "2027-01-02-chunking-comparison.md",
    ]


def test_a_report_that_exists_stops_the_sweep_before_it_starts(tmp_path: Path) -> None:
    paths = planned_outputs(tmp_path, "run")
    paths[3].write_text("committed evidence", encoding="utf-8")

    with pytest.raises(SystemExit, match=paths[3].name):
        check_new(paths)

    check_new(planned_outputs(tmp_path, "another-run"))  # nothing there: no complaint


# --- The reproduction check --------------------------------------------------------------------


def summary(hit8: float, mrr: float) -> Summary:
    return Summary(count=60, hit_at={1: 0.0, 3: 0.0, 5: 0.0, 8: hit8}, mrr=mrr, ndcg=0.0)


def result(**modes: tuple[float, float]) -> SettingResult:
    reports = tuple(
        RetrievalReport(
            mode=mode,  # type: ignore[arg-type]  # the test's modes are the runner's
            overall=summary(*numbers),
            by_source={},
            by_style={},
            questions=(),
        )
        for mode, numbers in modes.items()
    )
    none = AbstentionReport(scores=abstention_scores([], []), outcomes=())
    return SettingResult(SETTINGS[0], chunks=1783, retrieval=reports, abstention=none)


BASELINE = {"hybrid": (0.867, 0.556), "vector": (0.950, 0.768), "text": (0.400, 0.226)}


def test_a_run_within_the_tolerance_reproduces_the_baseline() -> None:
    run = result(hybrid=(0.867, 0.556), vector=(0.933, 0.760), text=(0.400, 0.230))

    assert differences(BASELINE, run) == []


def test_a_run_further_off_than_the_tolerance_is_named_by_mode_and_measure() -> None:
    run = result(hybrid=(0.800, 0.556), vector=(0.950, 0.700), text=(0.400, 0.226))

    found = differences(BASELINE, run)

    assert len(found) == 2
    assert "hybrid" in found[0] and "Hit@8" in found[0] and "0.867" in found[0]
    assert "vector" in found[1] and "MRR" in found[1] and "0.768" in found[1]


def test_a_mode_missing_from_the_run_is_a_difference() -> None:
    run = result(hybrid=(0.867, 0.556), vector=(0.950, 0.768))

    assert differences(BASELINE, run) == ["text: not run"]
