"""Fetches a declared source from GitHub, trusting nothing it receives.

- The file list comes from the tree API, starting at the pinned commit and walking down to the
  declared folder one level at a time, so a large repository is never listed whole.
- Contents come from raw files at the same commit. Each file's Git hash, computed from the bytes
  received, must equal the hash in the tree: a file that is not what the commit holds cannot get
  through, whatever the reason.
- The licence file in the repository's root at that commit must name the declared licence. Our
  code decides; GitHub's own licence detection is not used.
- Only two hosts, HTTPS, no redirects followed, a timeout on every call. Files are held in
  memory and never written to disk.

A source that cannot be trusted whole is refused whole (FetchError). A single odd file is
skipped and counted. FetchError.temporary says whether trying again later may help.

The caller may name files it already holds, by path and blob hash (`known`). A file whose tree
entry has the same hash is not downloaded: it is listed in Fetched.not_downloaded instead
(ADR-0005, decision 3). The licence file is always downloaded and checked, and the limits count
every file in the tree, downloaded or not.
"""

import hashlib
import re
from collections import Counter
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote

import httpx2

from remitops.knowledge.sources import Source

API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"
HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "remitops-ingestion",
}
TIMEOUT = httpx2.Timeout(30.0)
# 403 is how GitHub reports an exhausted rate limit to callers without a token.
TEMPORARY_STATUSES = frozenset({403, 429, 500, 502, 503, 504})

LICENCE_FILES = frozenset({"LICENSE", "LICENSE.md", "LICENSE.txt"})
# Words each licence's text starts with, looked for in the first characters of the file with
# spacing ignored. MIT files usually start with a copyright line, so its grant is looked for.
LICENCE_WORDS = {
    "Apache-2.0": "Apache License Version 2.0, January 2004",
    "CC-BY-4.0": "Attribution 4.0 International",
    "MIT": "Permission is hereby granted, free of charge, to any person obtaining a copy",
}
LICENCE_START = 1_000

TITLE_LENGTH = 200
_SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
_FRONT_MATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n", re.DOTALL)
_TITLE_LINE = re.compile(r"^title:[ \t]*(.+?)[ \t]*$", re.MULTILINE)
_HEADING = re.compile(r"^# +(.+?)[ \t]*#*[ \t]*$", re.MULTILINE)
_LINK_MODE = "120000"


class FetchError(Exception):
    """The source cannot be used as it is at its commit. Nothing from it may be stored."""

    def __init__(self, message: str, *, temporary: bool = False) -> None:
        super().__init__(message)
        self.temporary = temporary


@dataclass(frozen=True)
class Limits:
    max_files: int = 1_000  # Markdown files in the folder; more refuses the source
    max_total_bytes: int = 20_000_000  # their size together; more refuses the source
    max_file_bytes: int = 1_000_000  # one file; a larger one is skipped


@dataclass(frozen=True)
class FetchedFile:
    path: str  # within the repository
    text: str
    content_hash: str  # SHA-256 of the bytes, as documents.content_hash stores it
    title: str
    blob_sha: str  # the Git blob hash in the tree, which the bytes were checked against


@dataclass(frozen=True)
class Fetched:
    source: Source
    files: tuple[FetchedFile, ...]
    skipped: dict[str, int] = field(default_factory=dict)  # reason -> how many files
    # Files the caller holds with the same blob hash: path -> blob hash. Not downloaded.
    not_downloaded: dict[str, str] = field(default_factory=dict)
    downloaded: int = 0  # Markdown files read from GitHub, kept or skipped after reading


async def fetch_source(
    source: Source,
    http: httpx2.AsyncClient,
    limits: Limits,
    *,
    known: Mapping[str, str] | None = None,
) -> Fetched:
    """The source's Markdown files at its commit, except those `known` holds unchanged."""
    known = known or {}
    root = await _tree(http, source, source.commit)
    if source.licence is not None:  # a company's own runbooks have none
        await _check_licence(http, source, root)
    entries = await _folder(http, source, root)

    markdown = sorted(
        (e for e in entries if e["type"] != "tree" and str(e["path"]).lower().endswith(".md")),
        key=lambda e: str(e["path"]),
    )
    if not markdown:
        raise FetchError(f"{source.name}: no Markdown files in {source.folder}")
    if len(markdown) > limits.max_files:
        limit = limits.max_files
        raise FetchError(f"{source.name}: {len(markdown)} files, over the limit of {limit}")
    total = sum(int(e.get("size", 0)) for e in markdown)
    if total > limits.max_total_bytes:
        limit = limits.max_total_bytes
        raise FetchError(f"{source.name}: {total} bytes, over the limit of {limit}")

    files: list[FetchedFile] = []
    skipped: Counter[str] = Counter()
    not_downloaded: dict[str, str] = {}
    downloaded = 0
    for entry in markdown:
        relative = str(entry["path"])
        reason = _reason_to_skip(entry, relative, limits)
        if reason is not None:
            skipped[reason] += 1
            continue
        path, blob_sha = f"{source.folder}/{relative}", str(entry["sha"])
        if known.get(path) == blob_sha:
            not_downloaded[path] = blob_sha
            continue
        data = await _blob(http, source, path, blob_sha, int(entry["size"]))
        downloaded += 1
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            skipped["not_utf8"] += 1
            continue
        content_hash = hashlib.sha256(data).hexdigest()
        files.append(FetchedFile(path, text, content_hash, title_of(path, text), blob_sha))
    return Fetched(source, tuple(files), dict(skipped), not_downloaded, downloaded)


def body_of(text: str) -> str:
    """The text after the front matter, or all of it when there is none."""
    front = _FRONT_MATTER.match(text)
    return text[front.end() :] if front else text


def title_of(path: str, text: str) -> str:
    """The front matter's title, else the first level-one heading, else the file's name.

    Plain matching only: front matter is never parsed as YAML, so nothing in it can run.
    """
    title = ""
    front = _FRONT_MATTER.match(text)
    line = _TITLE_LINE.search(front.group(1)) if front else None
    if line:
        title = line.group(1).strip()
        if len(title) >= 2 and title[0] == title[-1] and title[0] in "\"'":
            title = title[1:-1].strip()
    if not title:
        body = text[front.end() :] if front else text
        heading = _HEADING.search(body)
        title = heading.group(1).strip() if heading else ""
    return (title or PurePosixPath(path).stem)[:TITLE_LENGTH]


# --- Steps -------------------------------------------------------------------------------------


async def _check_licence(http: httpx2.AsyncClient, source: Source, root: dict[str, Any]) -> None:
    found = [
        e
        for e in root["tree"]
        if e["path"] in LICENCE_FILES and e["type"] == "blob" and e["mode"] != _LINK_MODE
    ]
    if len(found) != 1:
        names = sorted(str(e["path"]) for e in found)
        raise FetchError(f"{source.name}: expected one licence file at the commit, found {names}")
    entry = found[0]
    data = await _blob(http, source, str(entry["path"]), str(entry["sha"]), int(entry["size"]))
    start = " ".join(data.decode("utf-8", errors="replace")[: LICENCE_START * 2].split())
    words = LICENCE_WORDS[str(source.licence)]
    if words not in start[:LICENCE_START]:
        raise FetchError(f"{source.name}: the licence file does not hold {source.licence}")


async def _folder(
    http: httpx2.AsyncClient, source: Source, root: dict[str, Any]
) -> list[dict[str, Any]]:
    """Every entry under the declared folder, walked to one level at a time."""
    entries: list[dict[str, Any]] = root["tree"]
    segments = source.folder.split("/")
    for depth, segment in enumerate(segments):
        found = next((e for e in entries if e["path"] == segment and e["type"] == "tree"), None)
        if found is None:
            raise FetchError(f"{source.name}: folder {source.folder} is not at the commit")
        last = depth == len(segments) - 1
        entries = (await _tree(http, source, str(found["sha"]), recursive=last))["tree"]
    return entries


def _reason_to_skip(entry: dict[str, Any], relative: str, limits: Limits) -> str | None:
    if entry["type"] == "commit":
        return "submodule"
    if entry["mode"] == _LINK_MODE:
        return "link"
    if not all(_SEGMENT.fullmatch(segment) for segment in relative.split("/")):
        return "unsafe_path"
    if int(entry["size"]) > limits.max_file_bytes:
        return "too_large"
    return None


# --- Talking to GitHub -------------------------------------------------------------------------


async def _tree(
    http: httpx2.AsyncClient, source: Source, sha: str, *, recursive: bool = False
) -> dict[str, Any]:
    url = f"{API}/repos/{source.repository}/git/trees/{sha}"
    if recursive:
        url += "?recursive=1"
    async with _get(http, url) as response:
        await response.aread()
        tree: dict[str, Any] = response.json()
    if tree.get("truncated"):
        raise FetchError(f"{source.name}: GitHub truncated the file list")
    return tree


async def _blob(http: httpx2.AsyncClient, source: Source, path: str, sha: str, size: int) -> bytes:
    """A file at the commit, read no further than its size in the tree, and checked."""
    url = f"{RAW}/{source.repository}/{source.commit}/{quote(path)}"
    data = bytearray()
    async with _get(http, url) as response:
        async for chunk in response.aiter_bytes():
            data += chunk
            if len(data) > size:
                break
    if len(data) != size or _git_blob_hash(bytes(data)) != sha:
        raise FetchError(f"{source.name}: {path} differs from the commit (hash mismatch)")
    return bytes(data)


@asynccontextmanager
async def _get(http: httpx2.AsyncClient, url: str) -> AsyncIterator[httpx2.Response]:
    """GET one URL: no redirects, a timeout, and anything but 200 is a FetchError."""
    try:
        async with http.stream(
            "GET", url, headers=HEADERS, timeout=TIMEOUT, follow_redirects=False
        ) as response:
            status = response.status_code
            if status != 200:
                temporary = status in TEMPORARY_STATUSES
                raise FetchError(f"GitHub answered {status} for {url}", temporary=temporary)
            yield response
    except httpx2.TransportError as error:  # timeouts and lost connections, also mid-file
        raise FetchError(f"{url}: {type(error).__name__}", temporary=True) from error


def _git_blob_hash(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
