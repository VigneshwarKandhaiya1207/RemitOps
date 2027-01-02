"""The full-text query built from a question (S2-14c, RAG-5).

The S2-14a baseline found the text list lowering hybrid search below vector search alone. An
alert asked by name ("KubePodCrashLooping") was one word that matched no chunk where the
runbook's title splits it ("Kube Pod Crash Looping"), and every other word was ORed, so "alert |
mean" matched 791 of 1,783 chunks. The question is now turned into three queries, in code:

- either: any term, the candidates, as before (no question loses a candidate);
- every: all terms, whose matches rank first;
- names: all the names, whose matches rank next.

A name, a word with capitals or digits inside it, is matched as itself or as all its parts. Only
letters and digits reach Postgres, lowercased, so no question can change a query's shape; the
queries are bound as parameters, never written into SQL. Stop words are left for Postgres's
English configuration to drop, as the index does.
"""

import re

import pytest

from remitops.knowledge.retrieval_cache import RANKING_CODE
from remitops.knowledge.text_query import MAX_TERMS, MAX_WORD, TextQuery, text_query

SHAPE = re.compile(r"[a-z0-9 &|()]*")  # all that a built query may hold


def built(question: str) -> TextQuery:
    query = text_query(question)
    assert query is not None
    return query


def test_plain_words_are_matched_each_and_all() -> None:
    query = built("How do I see the logs of an init container?")

    words = "how do i see the logs of an init container".split()
    assert query.either == " | ".join(words)
    assert query.every == " & ".join(words)
    assert query.names is None  # no name: nothing ranks between all and any


@pytest.mark.parametrize(
    ("name", "term"),
    [
        ("KubePodCrashLooping", "(kubepodcrashlooping | (kube & pod & crash & looping))"),
        ("etcdMembersDown", "(etcdmembersdown | (etcd & members & down))"),
        # Capitals in a row are one part, ending where a capitalised word begins.
        ("CPUThrottlingHigh", "(cputhrottlinghigh | (cpu & throttling & high))"),
        (
            "etcdHighNumberOfFailedGRPCRequests",
            "(etcdhighnumberoffailedgrpcrequests"
            " | (etcd & high & number & of & failed & grpc & requests))",
        ),
        # Digits are a part of their own.
        ("Http2Errors", "(http2errors | (http & 2 & errors))"),
    ],
)
def test_a_name_is_matched_as_itself_or_as_all_its_parts(name: str, term: str) -> None:
    # The two corpora write alert names both ways: OpenShift's headings as the name itself,
    # Prometheus Operator's titles as words. The joined form, stemmed as the index stems it
    # ("kubepodcrashloop"), finds the first; the parts find the second.
    query = built(f"What does {name} mean?")

    assert query.either == f"what | does | {term} | mean"
    assert query.every == f"what & does & {term} & mean"
    assert query.names == term


@pytest.mark.parametrize(("word", "term"), [("CPUs", "cpus"), ("PVCs", "pvcs"), ("IPs", "ips")])
def test_a_plural_after_capitals_is_one_word_not_a_name(word: str, term: str) -> None:
    # "CPUs" is the plural of CPU, not the parts "CPU" and "s" (S2-14e): read as a name, a
    # question by symptom would be weighed as one asked by name.
    query = built(f"Pods asking for dedicated {word} are rejected")

    assert query.either == f"pods | asking | for | dedicated | {term} | are | rejected"
    assert query.names is None


def test_a_plural_inside_a_name_stays_with_its_capitals() -> None:
    query = built("What does PVCsPending mean?")

    assert query.names == "(pvcspending | (pvcs & pending))"


def test_every_name_in_the_question_is_needed_for_the_names_tier() -> None:
    query = built("Is KubePodCrashLooping caused by KubeNodeUnreachable?")

    assert query.names == (
        "(kubepodcrashlooping | (kube & pod & crash & looping))"
        " & (kubenodeunreachable | (kube & node & unreachable))"
    )


@pytest.mark.parametrize("word", ["GRPC", "crictl", "Watchdog", "kubectl", "42"])
def test_a_word_of_one_part_is_a_plain_word_not_a_name(word: str) -> None:
    query = built(f"what is {word}")

    assert query.either == f"what | is | {word.lower()}"
    assert query.names is None


def test_punctuation_separates_words_and_is_never_kept() -> None:
    # Hyphens, slashes, colons and dots separate words, as they do in "kube-state-metrics" and
    # "Init:N/M"; the index holds those parts too.
    query = built("kube-state-metrics shows Init:N/M at 10.5")

    assert query.either == "kube | state | metrics | shows | init | n | m | at | 10 | 5"
    assert query.names is None


def test_a_word_asked_twice_is_one_term() -> None:
    query = built("Pod pod POD logs pod")

    assert query.either == "pod | logs"


@pytest.mark.parametrize(
    "question",
    [
        "'); DROP TABLE remitops.chunks; --",
        "kube & !pod | (node) <-> crash:* 'quoted' \"double\"",
        "a\\b\x00c\nd\te",
        "名前 KubePodCrashLooping ümlaut",
        "((((((((((kube))))))))))",
    ],
)
def test_no_question_can_change_a_query_s_shape(question: str) -> None:
    query = built(question)

    for part in (query.either, query.every, query.names or ""):
        assert SHAPE.fullmatch(part), part
        assert part.count("(") == part.count(")")
        assert "||" not in part.replace(" ", "") and "&&" not in part.replace(" ", "")


def test_letters_outside_ascii_are_not_words() -> None:
    # Only ASCII letters and digits reach Postgres: the corpus is English runbooks.
    query = built("名前 KubePodCrashLooping ümlaut")

    assert query.either == "(kubepodcrashlooping | (kube & pod & crash & looping)) | mlaut"


@pytest.mark.parametrize("question", ["", "   ", "?!", "--- ::: ///", "名前"])
def test_a_question_without_a_word_has_no_text_query(question: str) -> None:
    assert text_query(question) is None


def words(count: int) -> list[str]:
    """Distinct plain words of one part each: "waa", "wab", ... (digits would make names)."""
    return [f"w{chr(97 + n // 26)}{chr(97 + n % 26)}" for n in range(count)]


def test_a_long_question_keeps_its_first_terms_only() -> None:
    query = built(" ".join(words(MAX_TERMS * 3)))

    assert query.either == " | ".join(words(MAX_TERMS))
    assert query.every == " & ".join(words(MAX_TERMS))


def test_a_name_counts_as_one_term() -> None:
    query = built("KubePodCrashLooping " + " ".join(words(MAX_TERMS * 2)))

    name = "(kubepodcrashlooping | (kube & pod & crash & looping))"
    assert query.either == " | ".join([name, *words(MAX_TERMS - 1)])


def test_a_word_longer_than_any_runbook_word_is_dropped() -> None:
    # Postgres ignores such a word with a notice; dropping it here keeps the query small.
    query = built("pod " + "x" * (MAX_WORD + 1) + " logs")

    assert query.either == "pod | logs"


def test_the_ranking_code_is_raised_with_the_text_query() -> None:
    # A result cached under an older rule must never be served under a newer one: the code is
    # part of every key's ranking digest (retrieval_cache.key). 2: text matches in tiers
    # (S2-14c); 3: the plural rule and the text weight chosen per question (S2-14e).
    assert RANKING_CODE == "3"
