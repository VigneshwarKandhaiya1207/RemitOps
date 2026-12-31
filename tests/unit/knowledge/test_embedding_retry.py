"""One retry for an embedding request whose connection failed before anything was sent (S2-9b).

A ConnectError means no byte of the request reached the server: trying once more cannot send a
text twice, or pay for it twice. Anything later (a timeout, an error while sending or reading, an
answer) is not retried here: the server may have the text, and the embed job's own rerun or the
search's 503 with Retry-After already handle it. The pause between attempts is fixed.
"""

from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from structlog.testing import capture_logs

from remitops.core.settings import EmbeddingSettings
from remitops.knowledge import embeddings
from remitops.knowledge.embeddings import EmbeddingError, open_provider
from tests.unit.knowledge.fake_embedders import KEY, FakeOpenAI, FakeTEI
from tests.unit.knowledge.test_embeddings import openai, tei

TEXT = "kubectl get secret prod-db -o yaml"  # what a text can hold: never logged
Handler = Callable[[httpx2.Request], httpx2.Response]


class Flaky:
    """A server that fails its first connections with the given error, then answers as the fake.

    Every attempt is counted, whether it got through or not.
    """

    def __init__(self, server: Handler, error: type[Exception], failures: int = 1) -> None:
        self.server = server
        self.error = error
        self.failures = failures
        self.attempts: list[str] = []  # "METHOD path" of each attempt

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.attempts.append(f"{request.method} {request.url.path}")
        if len(self.attempts) <= self.failures:
            raise self.error("the network failed", request=request)  # type: ignore[call-arg]
        return self.server(request)

    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self))


@pytest.fixture
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Each pause between attempts, in seconds, taken without waiting."""
    taken: list[float] = []

    async def pause(seconds: float) -> None:
        taken.append(seconds)

    monkeypatch.setattr(embeddings, "_pause", pause)
    return taken


def retried(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [entry for entry in logs if entry["event"] == "embedding request retried"]


# --- A connection that failed before anything was sent -----------------------------------------


async def test_a_refused_connection_is_tried_once_more_after_a_fixed_pause(
    pauses: list[float],
) -> None:
    server = Flaky(FakeOpenAI().handle, httpx2.ConnectError)

    with capture_logs() as logs:
        async with server.client() as http:
            [vector] = await (await open_provider(openai(), http)).embed([TEXT], "query")

    assert vector is not None and len(vector) == 1536
    assert server.attempts == ["POST /v1/embeddings", "POST /v1/embeddings"]
    assert pauses == [0.5]
    [warning] = retried(logs)
    assert warning["log_level"] == "warning"
    assert warning["error"] == "ConnectError"
    assert warning["method"] == "POST"
    assert warning["url"] == "https://api.openai.com/v1/embeddings"


async def test_a_second_refused_connection_is_a_temporary_failure_and_there_is_no_third(
    pauses: list[float],
) -> None:
    server = Flaky(FakeOpenAI().handle, httpx2.ConnectError, failures=5)

    with pytest.raises(EmbeddingError, match="ConnectError") as failed:
        async with server.client() as http:
            await (await open_provider(openai(), http)).embed([TEXT], "query")

    assert failed.value.temporary is True
    assert len(server.attempts) == 2
    assert pauses == [0.5]


@pytest.mark.parametrize(
    ("make", "settings", "path"),
    [
        (lambda: FakeTEI().handle, tei, "GET /info"),
        (lambda: FakeTEI().handle, tei, "POST /embed"),
        (lambda: FakeOpenAI().handle, openai, "POST /v1/embeddings"),
    ],
    ids=["tei-info", "tei-embed", "openai-embeddings"],
)
async def test_every_request_a_provider_sends_is_retried_once(
    pauses: list[float],
    make: Callable[[], Handler],
    settings: Callable[[], EmbeddingSettings],
    path: str,
) -> None:
    fake = make()

    class FailsOnce(Flaky):
        def __call__(self, request: httpx2.Request) -> httpx2.Response:
            if f"{request.method} {request.url.path}" != path:
                return self.server(request)
            return super().__call__(request)

    server = FailsOnce(fake, httpx2.ConnectError)

    async with server.client() as http:
        await (await open_provider(settings(), http)).embed([TEXT], "document")

    assert server.attempts == [path, path]


# --- Anything later is not retried ----------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        httpx2.ConnectTimeout,  # nothing sent, but each attempt may take the whole timeout
        httpx2.PoolTimeout,
        httpx2.WriteError,  # part of the request may have been sent
        httpx2.WriteTimeout,
        httpx2.ReadError,  # all of it was sent: the server may have embedded and billed it
        httpx2.ReadTimeout,
        httpx2.RemoteProtocolError,
    ],
)
async def test_a_failure_after_connecting_or_a_timeout_is_not_retried(
    pauses: list[float], error: type[Exception]
) -> None:
    server = Flaky(FakeOpenAI().handle, error)

    with capture_logs() as logs, pytest.raises(EmbeddingError, match=error.__name__) as failed:
        async with server.client() as http:
            await (await open_provider(openai(), http)).embed([TEXT], "query")

    assert failed.value.temporary is True  # as before: the job reruns, the search answers 503
    assert len(server.attempts) == 1
    assert pauses == []
    assert retried(logs) == []


@pytest.mark.parametrize("status", [429, 503])
async def test_an_answer_is_never_retried_here(pauses: list[float], status: int) -> None:
    server = FakeOpenAI(replies={"/v1/embeddings": lambda _: httpx2.Response(status)})

    with pytest.raises(EmbeddingError, match=str(status)):
        async with server.client() as http:
            await (await open_provider(openai(), http)).embed([TEXT], "query")

    assert len(server.requests) == 1
    assert pauses == []


# --- What the warning says ------------------------------------------------------------------------


async def test_the_warning_holds_neither_the_text_nor_the_key(pauses: list[float]) -> None:
    server = Flaky(FakeOpenAI().handle, httpx2.ConnectError)

    with capture_logs() as logs:
        async with server.client() as http:
            await (await open_provider(openai(), http)).embed([TEXT], "query")

    assert retried(logs)
    assert TEXT not in repr(logs)
    assert KEY not in repr(logs)


# --- A real refused connection --------------------------------------------------------------------


async def test_a_real_refused_connection_is_tried_twice_then_fails_as_temporary(
    pauses: list[float],
) -> None:
    # A real socket: nothing listens on port 1, so the operating system refuses the connection.
    with capture_logs() as logs, pytest.raises(EmbeddingError, match="ConnectError") as failed:
        async with httpx2.AsyncClient() as http:
            await open_provider(tei(tei_url="http://127.0.0.1:1"), http)

    assert failed.value.temporary is True
    assert len(retried(logs)) == 1
    assert pauses == [0.5]
