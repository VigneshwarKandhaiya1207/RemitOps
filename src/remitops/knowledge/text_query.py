"""The full-text queries built from a question (S2-14c, RAG-5).

An alert asked by name is one word to Postgres ("KubePodCrashLooping" is the lexeme
"kubepodcrashloop"), but the runbooks write names two ways: OpenShift's headings as the name
itself, Prometheus Operator's titles as words ("Kube Pod Crash Looping"). And a question's words
ORed match most of the corpus ("alert | mean" matched 791 of 1,783 chunks), so the chunk that
answers could rank far below the candidates kept. So a question becomes three queries:

- either: any of its terms. These are the candidates, as before: no question loses one.
- every: all of its terms. Their matches rank first.
- names: all of its names, if it has any. Their matches rank next.

A name is a word with parts inside it: capitals after lowercase letters, a run of capitals before
a capitalised word, or digits. It is matched as itself or as all of its parts:
"(kubepodcrashlooping | (kube & pod & crash & looping))". A lowercase "s" after two or more
capitals is a plural ("CPUs", "PVCs"), part of the capitals, not a part of its own (S2-14e).

Only ASCII letters and digits are kept, lowercased; anything else separates words. So the queries
hold nothing but words, "&", "|" and balanced parentheses, whatever the question, and they are
bound as parameters, never written into SQL. Stop words are left for Postgres's English
configuration to drop, as the index drops them.
"""

import re
from dataclasses import dataclass

MAX_TERMS = 32  # a question's first terms; a name is one term
MAX_WORD = 64  # longer words are dropped: longer than any word a runbook is searched by

_WORD = re.compile(r"[A-Za-z0-9]+")
# A plural of capitals ("CPUs"), a run of capitals not followed by a lowercase letter ("GRPC" in
# "GRPCRequests"), a word with at most one leading capital ("Kube", "etcd"), or digits.
_PART = re.compile(r"[A-Z]{2,}s(?![a-z])|[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")


@dataclass(frozen=True)
class TextQuery:
    """Three to_tsquery texts for the 'english' configuration."""

    either: str
    every: str
    names: str | None  # None: the question names nothing


def text_query(question: str) -> TextQuery | None:
    """The question's queries, or None if it has no word to search by."""
    terms: list[str] = []
    names: list[str] = []
    seen: set[str] = set()
    for word in _WORD.findall(question):
        joined = word.lower()
        if len(word) > MAX_WORD or joined in seen:
            continue
        seen.add(joined)
        parts = [part.lower() for part in _PART.findall(word)]
        if len(parts) > 1:
            term = f"({joined} | ({' & '.join(parts)}))"
            names.append(term)
        else:
            term = joined
        terms.append(term)
        if len(terms) == MAX_TERMS:
            break
    if not terms:
        return None
    return TextQuery(
        either=" | ".join(terms),
        every=" & ".join(terms),
        names=" & ".join(names) if names else None,
    )
