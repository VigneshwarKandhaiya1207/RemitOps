"""Fake embedding servers for provider tests: Text Embeddings Inference and OpenAI (ADR-0008).

Each answers as its API documents, so the providers are tested against the real contract:

- TEI: GET /info gives the model, its revision and limits; POST /embed takes {"inputs": [...],
  "truncate": false} and answers a list of vectors in order. An input over the model's limit, or
  more inputs than the server's batch limit, is refused with 413 and error_type "Validation".
- OpenAI: POST /v1/embeddings with a bearer key takes {"model", "input": [...],
  "encoding_format": "float", optional "dimensions"} and answers {"data": [{"index", "embedding"}],
  "model"}; the data may come in any order, so the client must sort by index.

Here a "token" is one character, so a test can make an input too long by its length alone.
Vectors are made from the text's hash, so the same text always gives the same vector.
"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx2

TEI = "http://tei:80"
OPENAI = "https://api.openai.com/v1"
NOMIC = "nomic-ai/nomic-embed-text-v1.5"
NOMIC_SHA = "e9f5b3a0c1d2e3f4a5b6c7d8e9f0a1b2c3d4e5f6"
KEY = "sk-test-key-never-in-a-message"


def vector(text: str, dimensions: int) -> list[float]:
    seed = hashlib.sha256(text.encode()).digest()
    values = [((seed[i % len(seed)] + i) % 251) / 251 - 0.5 for i in range(dimensions)]
    norm = sum(v * v for v in values) ** 0.5 or 1.0
    return [v / norm for v in values]


def _json(status: int, body: Any) -> httpx2.Response:
    return httpx2.Response(status, content=json.dumps(body).encode())


@dataclass
class FakeTEI:
    model: str = NOMIC
    sha: str = NOMIC_SHA
    max_input_length: int = 8192
    max_client_batch_size: int = 32
    dimensions: int = 768
    pooling: str = "mean"
    replies: dict[str, Callable[[httpx2.Request], httpx2.Response]] = field(default_factory=dict)
    requests: list[httpx2.Request] = field(default_factory=list)

    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handle))

    def embedded(self) -> list[list[str]]:
        """The inputs of each /embed request, in order."""
        return [
            json.loads(r.content)["inputs"] for r in self.requests if r.url.path.endswith("/embed")
        ]

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        for path, reply in self.replies.items():
            if request.url.path == path:
                return reply(request)
        if request.method == "GET" and request.url.path == "/info":
            return _json(
                200,
                {
                    "model_id": self.model,
                    "model_sha": self.sha,
                    "model_type": {"embedding": {"pooling": self.pooling}},
                    "max_input_length": self.max_input_length,
                    "max_client_batch_size": self.max_client_batch_size,
                    "version": "1.9.0",
                },
            )
        if request.method == "POST" and request.url.path == "/embed":
            body = json.loads(request.content)
            inputs = body["inputs"]
            if body.get("truncate", False) is not False:
                return _json(422, {"error": "this fake only embeds whole", "error_type": "Tok"})
            if len(inputs) > self.max_client_batch_size:
                return _json(413, {"error": "batch size error", "error_type": "Validation"})
            if any(len(text) > self.max_input_length for text in inputs):
                message = f"`inputs` must have less than {self.max_input_length} tokens"
                return _json(413, {"error": message, "error_type": "Validation"})
            return _json(200, [vector(text, self.dimensions) for text in inputs])
        return _json(404, {"error": "not found", "error_type": "NotFound"})


@dataclass
class FakeOpenAI:
    native: dict[str, int] = field(
        default_factory=lambda: {"text-embedding-3-small": 1536, "text-embedding-3-large": 3072}
    )
    shuffle: bool = True  # answer the data in reverse order, as the API may answer any order
    replies: dict[str, Callable[[httpx2.Request], httpx2.Response]] = field(default_factory=dict)
    requests: list[httpx2.Request] = field(default_factory=list)

    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handle))

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        for path, reply in self.replies.items():
            if request.url.path == path:
                return reply(request)
        if request.method != "POST" or request.url.path != "/v1/embeddings":
            return _json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})
        if request.headers.get("authorization") != f"Bearer {KEY}":
            error = {"message": "Incorrect API key provided", "type": "invalid_request_error"}
            return _json(401, {"error": {**error, "code": "invalid_api_key"}})
        body = json.loads(request.content)
        dimensions = body.get("dimensions", self.native[body["model"]])
        data = [
            {"object": "embedding", "index": index, "embedding": vector(text, dimensions)}
            for index, text in enumerate(body["input"])
        ]
        if self.shuffle:
            data.reverse()
        return _json(200, {"object": "list", "data": data, "model": body["model"]})
