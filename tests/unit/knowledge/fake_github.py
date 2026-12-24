"""A fake GitHub for fetcher tests: the tree API and raw files, for one repository at one commit.

Git hashes are computed exactly as Git computes them, so the fetcher's check is tested against
the real rule. Tests can then break one thing at a time: serve other bytes than the tree says,
cut the file list short, redirect, or fail.
"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx2

API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"


def git_blob_hash(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def tree_id(path: str) -> str:
    return hashlib.sha1(f"tree:{path}".encode(), usedforsecurity=False).hexdigest()


@dataclass
class FakeGitHub:
    repository: str
    commit: str
    files: dict[str, bytes]  # path within the repository -> contents
    links: tuple[str, ...] = ()  # paths that are symbolic links
    submodules: tuple[str, ...] = ()  # paths that are submodules
    served: dict[str, bytes] = field(default_factory=dict)  # raw bytes that differ from the tree
    truncated: bool = False
    replies: dict[str, Callable[[httpx2.Request], httpx2.Response]] = field(default_factory=dict)
    requests: list[httpx2.Request] = field(default_factory=list)

    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handle))

    def requested(self) -> list[str]:
        return [str(request.url) for request in self.requests]

    # --- What GitHub answers -------------------------------------------------------------------

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        url = str(request.url)
        for prefix, reply in self.replies.items():
            if url.startswith(prefix):
                return reply(request)
        trees = f"{API}/repos/{self.repository}/git/trees/"
        raw = f"{RAW}/{self.repository}/{self.commit}/"
        if url.startswith(trees):
            sha, _, query = url.removeprefix(trees).partition("?")
            return self._tree(sha, recursive=query == "recursive=1")
        if url.startswith(raw):
            path = url.removeprefix(raw)
            if path in self.served:
                return httpx2.Response(200, content=self.served[path])
            if path in self.files:
                return httpx2.Response(200, content=self.files[path])
        return httpx2.Response(404, text="Not Found")

    def _tree(self, sha: str, *, recursive: bool) -> httpx2.Response:
        folder = next((d for d in self._folders() if tree_id(d) == sha), None)
        if sha == self.commit:
            folder = ""
        if folder is None:
            return httpx2.Response(404, json={"message": "Not Found"})
        entries = [e for e in self._entries() if self._under(e["path"], folder, recursive)]
        for entry in entries:
            entry["path"] = entry["path"].removeprefix(f"{folder}/" if folder else "")
        body = {"sha": tree_id(folder), "tree": entries, "truncated": self.truncated}
        return httpx2.Response(200, content=json.dumps(body).encode())

    # --- The repository's shape ----------------------------------------------------------------

    def _paths(self) -> list[str]:
        return [*self.files, *self.links, *self.submodules]

    def _folders(self) -> set[str]:
        folders: set[str] = set()
        for path in self._paths():
            parts = path.split("/")[:-1]
            folders |= {"/".join(parts[: i + 1]) for i in range(len(parts))}
        return folders

    def _entries(self) -> list[dict[str, object]]:
        entries: list[dict[str, object]] = [
            {"path": d, "mode": "040000", "type": "tree", "sha": tree_id(d)}
            for d in self._folders()
        ]
        for path, data in self.files.items():
            entries.append(
                {
                    "path": path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": git_blob_hash(data),
                    "size": len(data),
                }
            )
        for path in self.links:
            target = b"../elsewhere.md"
            entries.append(
                {
                    "path": path,
                    "mode": "120000",
                    "type": "blob",
                    "sha": git_blob_hash(target),
                    "size": len(target),
                }
            )
        for path in self.submodules:
            entries.append({"path": path, "mode": "160000", "type": "commit", "sha": "e" * 40})
        return sorted(entries, key=lambda e: str(e["path"]))

    @staticmethod
    def _under(path: object, folder: str, recursive: bool) -> bool:
        text = str(path)
        if folder and not text.startswith(f"{folder}/"):
            return False
        rest = text.removeprefix(f"{folder}/" if folder else "")
        return recursive or "/" not in rest
