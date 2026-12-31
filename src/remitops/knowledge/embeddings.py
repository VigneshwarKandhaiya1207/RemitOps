"""Embedding providers (ADR-0008): a chunk or a question in, one vector out, or nothing at all.

    provider = await open_provider(settings.embeddings, http)
    vectors = await provider.embed(texts, "document")   # or "query"

Two providers implement the same protocol:

- OpenAI's embeddings endpoint, text-embedding-3-small (the default, ADR-0009) or -large, with
  an API key.
- Text Embeddings Inference (Hugging Face's server), running nomic-ai/nomic-embed-text-v1.5
  locally, on a machine with memory to spare (ADR-0009). The server names the model it serves,
  its revision, its pooling and its limits (GET /info), and the provider refuses a server that
  serves another model or revision, or pools otherwise than the model was trained (TEI_MODELS).

What every provider guarantees, checked here in code:

- exactly one vector per text, in the order given, each of exactly `dimensions` finite numbers;
  any other answer is refused as an EmbeddingError and nothing is returned;
- an input is embedded whole or not at all: every request asks for no truncation, and a text
  the model refuses as too long gets None in its place, while the rest of its batch is still
  embedded (the batch is sent again one text at a time to find it);
- whether trying again may help is decided from the status alone (429 and 5xx, timeouts and
  lost connections are temporary), never from the provider's words, and the error names neither
  the texts nor the key;
- no redirect is followed.

check_fits() refuses, before any text is sent, a model whose input limit cannot hold the largest
chunk the chunker can make.
"""

import asyncio
import math
from collections.abc import Sequence
from typing import Any, Literal, Protocol

import httpx2
import structlog

from remitops.core.settings import (
    OPENAI_EMBEDDING_MODELS,
    EmbeddingSettings,
    KnowledgeSettings,
)

type Purpose = Literal["document", "query"]
type Vector = tuple[float, ...]

OPENAI_URL = "https://api.openai.com/v1"
OPENAI_MAX_INPUT_TOKENS = 8192  # per input, for every text-embedding-3 model
TEMPORARY_STATUSES = frozenset({429, 500, 502, 503, 504})
# A request whose connection was refused or dropped while connecting is sent once more, after this
# pause (S2-9b): no byte of it reached the server, so the text cannot be sent or billed twice.
CONNECT_RETRY_PAUSE_SECONDS = 0.5

log = structlog.get_logger(__name__)
# What TEI answers for an input over the model's limit when truncation is off. It answers the
# same for a batch larger than it takes, which batch_size and the server's own limit rule out.
_TOO_LONG = 413

# The local models this code knows: how each was trained to pool its token vectors, and the
# prefix that tells a document from a question. A server that pools otherwise returns vectors of
# the right length that mean something else, so it is refused; a model not listed is refused.
TEI_MODELS: dict[str, tuple[str, dict[Purpose, str]]] = {
    "nomic-ai/nomic-embed-text-v1.5": (
        "mean",
        {"document": "search_document: ", "query": "search_query: "},
    ),
}

# The chunker estimates one token per three bytes of UTF-8 and no tokenizer makes more than one
# token of a byte, so three times an estimate bounds the real count. Room for a prefix and the
# tokenizer's own markers comes on top.
_BYTES_PER_ESTIMATED_TOKEN = 3
_PREFIX_AND_MARKERS = 32


class EmbeddingError(Exception):
    """A provider cannot be used, or did not embed. Nothing it returned may be stored."""

    def __init__(self, message: str, *, temporary: bool = False) -> None:
        super().__init__(message)
        self.temporary = temporary


class EmbeddingProvider(Protocol):
    model: str
    revision: str | None  # None when the provider publishes no revisions (OpenAI)
    dimensions: int
    max_input_tokens: int

    async def embed(self, texts: Sequence[str], purpose: Purpose) -> list[Vector | None]:
        """One vector per text, in order; None for a text over the model's input limit."""
        ...


def check_fits(max_input_tokens: int, knowledge: KnowledgeSettings) -> None:
    """Refuse a model that cannot hold the largest chunk the chunker can make (ADR-0008).

    The largest is a code block at the ceiling, plus a target's worth for its heading path,
    lead-in and output; a chunk over even that is refused by the model, never cut.
    """
    estimate = knowledge.chunk_code_max_tokens + knowledge.chunk_target_tokens
    needed = _BYTES_PER_ESTIMATED_TOKEN * estimate + _PREFIX_AND_MARKERS
    if max_input_tokens < needed:
        raise EmbeddingError(
            f"the embedding model reads at most {max_input_tokens} tokens, but a chunk can need "
            f"{needed}: knowledge.chunk_code_max_tokens ({knowledge.chunk_code_max_tokens}) and "
            f"knowledge.chunk_target_tokens ({knowledge.chunk_target_tokens}), at three tokens "
            "per estimated one. Lower them, or use a model that reads more"
        )


async def open_provider(settings: EmbeddingSettings, http: httpx2.AsyncClient) -> EmbeddingProvider:
    """The provider the settings name, checked against what it serves."""
    if settings.provider == "openai":
        return _OpenAI(settings, http)
    return await _Tei.open(settings, http)


# --- Text Embeddings Inference -----------------------------------------------------------------


class _Tei:
    def __init__(
        self, settings: EmbeddingSettings, http: httpx2.AsyncClient, info: dict[str, Any]
    ) -> None:
        self._http = http
        self._url = settings.tei_url
        self._timeout = httpx2.Timeout(settings.timeout_seconds)
        self._batch = min(settings.batch_size, _whole(info, "max_client_batch_size"))
        self.model = settings.model
        self.revision: str | None = str(info.get("model_sha") or "") or None
        self.dimensions = settings.dimensions
        self.max_input_tokens = _whole(info, "max_input_length")

    @classmethod
    async def open(cls, settings: EmbeddingSettings, http: httpx2.AsyncClient) -> "_Tei":
        timeout = httpx2.Timeout(settings.timeout_seconds)
        info = _json(await _send(http, "GET", f"{settings.tei_url}/info", wait=timeout))
        if not isinstance(info, dict):
            raise EmbeddingError("the embedding server's /info is not an object")
        served = info.get("model_id")
        if served != settings.model:
            raise EmbeddingError(f"the embedding server serves {served}, not {settings.model}")
        known = TEI_MODELS.get(settings.model)
        if known is None:
            raise EmbeddingError(
                f"{settings.model} is not a model this code knows: its pooling and prefixes "
                "must be listed in TEI_MODELS first"
            )
        model_type = info.get("model_type")
        embedding = model_type.get("embedding") if isinstance(model_type, dict) else None
        pooling = embedding.get("pooling") if isinstance(embedding, dict) else None
        if pooling != known[0]:
            raise EmbeddingError(
                f"the embedding server pools by {pooling}, not {known[0]} as {settings.model} "
                "was trained: start it with --pooling"
            )
        if settings.revision is not None and info.get("model_sha") != settings.revision:
            raise EmbeddingError(
                f"the embedding server serves revision {info.get('model_sha')} of "
                f"{settings.model}, not the pinned {settings.revision}"
            )
        return cls(settings, http, info)

    async def embed(self, texts: Sequence[str], purpose: Purpose) -> list[Vector | None]:
        _check_texts(texts)
        prefix = TEI_MODELS[self.model][1][purpose]
        inputs = [f"{prefix}{text}" for text in texts]
        vectors: list[Vector | None] = []
        for start in range(0, len(inputs), self._batch):
            vectors.extend(await self._embed_batch(inputs[start : start + self._batch]))
        return vectors

    async def _embed_batch(self, inputs: list[str]) -> list[Vector | None]:
        response = await _send(
            self._http,
            "POST",
            f"{self._url}/embed",
            wait=self._timeout,
            body={"inputs": inputs, "truncate": False},
            refused_too_long=True,
        )
        if response is None:  # too long: find which, one text at a time
            if len(inputs) == 1:
                return [None]
            found: list[Vector | None] = []
            for text in inputs:
                found.extend(await self._embed_batch([text]))
            return found
        return list(_vectors(_json(response), len(inputs), self.dimensions, "the embedding server"))


# --- OpenAI ------------------------------------------------------------------------------------


class _OpenAI:
    def __init__(self, settings: EmbeddingSettings, http: httpx2.AsyncClient) -> None:
        key = settings.require_openai_key()
        self._http = http
        self._headers = {"Authorization": f"Bearer {key.get_secret_value()}"}
        self._timeout = httpx2.Timeout(settings.timeout_seconds)
        self._batch = settings.batch_size
        self._shorter = settings.dimensions < OPENAI_EMBEDDING_MODELS[settings.model]
        self.model = settings.model
        self.revision: str | None = None
        self.dimensions = settings.dimensions
        self.max_input_tokens = OPENAI_MAX_INPUT_TOKENS

    async def embed(self, texts: Sequence[str], purpose: Purpose) -> list[Vector | None]:
        # The same text for documents and questions: these models take no prefix.
        _check_texts(texts)
        vectors: list[Vector | None] = []
        for start in range(0, len(texts), self._batch):
            vectors.extend(await self._embed_batch(list(texts[start : start + self._batch])))
        return vectors

    async def _embed_batch(self, inputs: list[str]) -> list[Vector]:
        body: dict[str, Any] = {"model": self.model, "input": inputs, "encoding_format": "float"}
        if self._shorter:
            body["dimensions"] = self.dimensions
        response = await _send(
            self._http,
            "POST",
            f"{OPENAI_URL}/embeddings",
            wait=self._timeout,
            body=body,
            headers=self._headers,
        )
        answer = _json(response)
        data = answer.get("data") if isinstance(answer, dict) else None
        if not isinstance(data, list):
            raise EmbeddingError("OpenAI's answer holds no list of embeddings")
        indexes = [item.get("index") if isinstance(item, dict) else None for item in data]
        if sorted(i for i in indexes if isinstance(i, int)) != list(range(len(inputs))):
            raise EmbeddingError(
                f"OpenAI's answer does not hold each index from 0 to {len(inputs) - 1} once"
            )
        ordered = [item["embedding"] for item in sorted(data, key=lambda item: item["index"])]
        return _vectors(ordered, len(inputs), self.dimensions, "OpenAI")


# --- Shared ------------------------------------------------------------------------------------


def _check_texts(texts: Sequence[str]) -> None:
    if any(not text.strip() for text in texts):
        raise ValueError("an empty text cannot be embedded")


async def _send(
    http: httpx2.AsyncClient,
    method: str,
    url: str,
    *,
    wait: httpx2.Timeout,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    refused_too_long: bool = False,
) -> httpx2.Response | None:
    """One request: no redirects, a timeout, and anything but 200 an EmbeddingError.

    A ConnectError, which means nothing was sent, is tried once more after a fixed pause. Nothing
    else is: after a timeout, or an error while sending or reading, the server may have the text,
    and an answer is the server's own. Those stay temporary errors, for the caller to rerun.

    With refused_too_long, TEI's answer for an input over the limit returns None instead.
    """
    for attempt in (1, 2):
        try:
            response = await http.request(
                method, url, json=body, headers=headers, timeout=wait, follow_redirects=False
            )
            break
        except httpx2.ConnectError as error:
            if attempt == 2:
                raise _lost(method, url, error) from error
            # The endpoint only: never the body, the headers (the key) or a query string.
            log.warning(
                "embedding request retried", method=method, url=_endpoint(url), error="ConnectError"
            )
            await _pause(CONNECT_RETRY_PAUSE_SECONDS)
        except httpx2.TransportError as error:  # timeouts, and failures once connected
            raise _lost(method, url, error) from error
    status = response.status_code
    if refused_too_long and status == _TOO_LONG:
        return None
    if status != 200:
        # The status only: an answer's words may quote the texts or the key.
        raise EmbeddingError(
            f"{method} {url} answered {status}", temporary=status in TEMPORARY_STATUSES
        )
    return response


def _lost(method: str, url: str, error: Exception) -> EmbeddingError:
    return EmbeddingError(f"{method} {url}: {type(error).__name__}", temporary=True)


def _endpoint(url: str) -> str:
    """The URL without user, password or query string, for the log."""
    parsed = httpx2.URL(url)
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{parsed.host}{port}{parsed.path}"


async def _pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _json(response: httpx2.Response | None) -> Any:
    if response is None:
        raise EmbeddingError("the embedding server refused the input as too long")
    try:
        return response.json()
    except ValueError as error:
        raise EmbeddingError("the embedding server's answer is not JSON") from error


def _whole(info: dict[str, Any], name: str) -> int:
    value = info.get(name)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise EmbeddingError(f"the embedding server's /info has no {name}")
    return value


def _vectors(answer: Any, count: int, dimensions: int, who: str) -> list[Vector]:
    """The answer as `count` vectors of `dimensions` finite numbers, or an EmbeddingError."""
    if not isinstance(answer, list):
        raise EmbeddingError(f"{who} answered {type(answer).__name__}, not a list of vectors")
    if len(answer) != count:
        raise EmbeddingError(f"{who} answered {len(answer)} vectors for {count} texts")
    vectors: list[Vector] = []
    for values in answer:
        if not isinstance(values, list):
            raise EmbeddingError(f"{who} answered a vector that is not a list")
        if len(values) != dimensions:
            raise EmbeddingError(
                f"{who} answered a vector of {len(values)} numbers, not {dimensions}"
            )
        if not all(_finite(value) for value in values):
            raise EmbeddingError(f"{who} answered a value that is not a finite number")
        vectors.append(tuple(float(value) for value in values))
    return vectors


def _finite(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
