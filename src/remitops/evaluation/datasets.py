"""The evaluation sets (S2-14a), read as strictly as any other reviewed input.

A retrieval question names the document that answers it, by source and path, and quotes one or
more exact sentences from the answering passage (anchors.py). It is tagged by how it is asked:
by the alert's or the tool's name, or by the symptom someone sees. Symptom questions share
fewer words with the runbook, so the report splits the two. An abstention set lists questions
the corpus does not answer.
"""

from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from remitops.core.strict_yaml import load_strict

type Style = Literal["name", "symptom"]
type Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RetrievalQuestion(_Strict):
    question: Text
    source: Text
    path: Text
    anchors: tuple[Text, ...] = Field(min_length=1)
    style: Style


class RetrievalSet(_Strict):
    description: Text  # what the questions are, and who wrote and reviewed them
    questions: tuple[RetrievalQuestion, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _once_each(self) -> Self:
        _once([question.question for question in self.questions])
        return self


class AbstentionSet(_Strict):
    description: Text
    no_source: tuple[Text, ...] = Field(min_length=1)  # near-domain questions it cannot answer

    @model_validator(mode="after")
    def _once_each(self) -> Self:
        _once(list(self.no_source))
        return self


def load_retrieval_set(path: Path) -> RetrievalSet:
    return RetrievalSet.model_validate(load_strict(path.read_text(encoding="utf-8")))


def load_abstention_set(path: Path) -> AbstentionSet:
    return AbstentionSet.model_validate(load_strict(path.read_text(encoding="utf-8")))


def _once(questions: list[str]) -> None:
    seen: set[str] = set()
    for question in questions:
        if question in seen:
            raise ValueError(f"asked twice: {question}")
        seen.add(question)
