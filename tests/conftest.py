"""Shared pytest configuration for every test in the repository."""

import asyncio
import sys
from collections.abc import Callable, Mapping

import pytest


def pytest_asyncio_loop_factories(
    config: pytest.Config, item: pytest.Item
) -> Mapping[str, Callable[[], asyncio.AbstractEventLoop]]:
    """Choose the event loop every async test runs on.

    Async psycopg cannot run on Windows' default Proactor event loop, so on Windows async tests
    use the selector loop. Elsewhere (CI, containers) the platform default is used.
    """
    if sys.platform == "win32":
        return {"selector": asyncio.SelectorEventLoop}
    return {"default": asyncio.new_event_loop}
