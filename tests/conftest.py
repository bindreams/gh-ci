from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ghci.github import BrokenDownloadError, GitHubError


class FakeDownload:
    """Downloads for FakeGh: each path has its bytes or its error."""

    def __init__(self) -> None:
        self.responses: dict[str, Any] = {}
        self.calls: list[dict] = []

    def set_ok(self, path: str, data: bytes) -> None:
        self.responses[path] = data

    def set_error(self, path: str, message: str, *, status: int | None = None, bytes_written: int = 0) -> None:
        self.responses[path] = (message, status, bytes_written)

    def __call__(self, path: str, dest: Path, *, host: str | None = None) -> int:
        self.calls.append({"path": path, "dest": str(dest), "host": host})
        if path not in self.responses:
            raise AssertionError(f"FakeDownload: no response for {path!r}")
        resp = self.responses[path]
        if isinstance(resp, tuple):
            message, status, bytes_written = resp
            if not bytes_written:
                raise GitHubError(message, status=status)
            tmp = dest.with_suffix(dest.suffix + ".tmp")
            tmp.write_bytes(b"x" * bytes_written)
            raise BrokenDownloadError(message, tmp_path=tmp, bytes_written=bytes_written)
        # Success: write file.
        dest.write_bytes(resp)
        return len(resp)


class FakeGh:
    """A Client that gives the answers a test states."""

    def __init__(self) -> None:
        # Each path can map to either a single response (returned each call)
        # or a list of responses (popped in order).
        self.get_responses: dict[str, Any] = {}
        self.graphql_responses: list[dict] = []
        self.get_calls: list[dict] = []
        self.graphql_calls: list[dict] = []
        self.downloads = FakeDownload()

    # Configuration =====

    def set_get(self, path: str, response: Any) -> None:
        """Set a single response for path; reused for every call."""
        self.get_responses[path] = response

    def queue_get(self, path: str, *responses: Any) -> None:
        """Queue a sequence of responses for path."""
        self.get_responses[path] = list(responses)

    def queue_graphql(self, *responses: dict) -> None:
        self.graphql_responses.extend(responses)

    # get =====

    def get(self, path: str, *, host: str | None = None, paginate: bool = False,
               time_limit: float | None = None):
        self.get_calls.append({"path": path, "host": host, "paginate": paginate})
        # Strip query string for path matching.
        base = path.split("?", 1)[0]
        for key in (path, base):
            if key in self.get_responses:
                resp = self.get_responses[key]
                if isinstance(resp, list):
                    return resp.pop(0) if resp else {}
                return resp
        raise AssertionError(f"FakeGh: no response set for {path!r}")

    # graphql =====

    def graphql(self, query: str, *, host: str | None = None, time_limit: float | None = None, **variables):
        self.graphql_calls.append({"host": host, "variables": variables})
        if not self.graphql_responses:
            raise AssertionError("FakeGh: no graphql responses queued")
        return self.graphql_responses.pop(0)

    # download =====

    def download(self, path: str, dest: Path, *, host: str | None = None) -> int:
        return self.downloads(path, dest, host=host)


@pytest.fixture
def fake_gh() -> FakeGh:
    return FakeGh()
