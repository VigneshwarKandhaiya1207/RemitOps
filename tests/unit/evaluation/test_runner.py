"""The settings each evaluation mode searches with (S2-14a, S2-14e).

Hybrid is the settings as they are; vector only and text only switch the other lists off. Since
S2-14e the text list has two weights, one for questions that name something and one for those that
do not, so a mode must set both: vector only must never fuse text for a question without a name,
and text only must search every question, whatever the weight for questions without a name.
"""

import pytest

from remitops.core.settings import RetrievalSettings
from remitops.evaluation.runner import MODES, Mode, settings_for
from remitops.knowledge.search import text_weight
from remitops.knowledge.text_query import text_query

# As S2-14e's evaluation sets them: the text list off for a question that names nothing.
SETTINGS = RetrievalSettings(weight_text=0.5, weight_text_without_names=0.0)
NAMED = text_query("What does KubePodCrashLooping mean?")
UNNAMED = text_query("A node runs so many pods that it is getting slow")


def test_hybrid_searches_with_the_settings_as_they_are() -> None:
    assert settings_for(SETTINGS, "hybrid") == SETTINGS


@pytest.mark.parametrize("settings", [SETTINGS, RetrievalSettings(weight_text_without_names=0.25)])
def test_vector_only_fuses_no_text_for_any_question(settings: RetrievalSettings) -> None:
    vector = settings_for(settings, "vector")

    assert vector.weight_vector == settings.weight_vector
    assert text_weight(NAMED, vector) == 0.0
    assert text_weight(UNNAMED, vector) == 0.0


@pytest.mark.parametrize("settings", [SETTINGS, RetrievalSettings(weight_text=0.0)])
def test_text_only_searches_every_question_by_text(settings: RetrievalSettings) -> None:
    text = settings_for(settings, "text")

    assert text.weight_vector == 0.0
    assert text_weight(NAMED, text) > 0
    assert text_weight(UNNAMED, text) > 0


@pytest.mark.parametrize("mode", MODES)
def test_every_mode_s_settings_are_valid_settings(mode: Mode) -> None:
    # model_copy does not validate: checked here, so no mode searches with settings the
    # application itself would refuse.
    moded = settings_for(SETTINGS, mode)

    assert RetrievalSettings.model_validate(moded.model_dump()) == moded
