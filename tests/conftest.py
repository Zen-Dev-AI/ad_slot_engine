"""Shared fixtures. Async tests use anyio's plugin: ``@pytest.mark.anyio``."""

import os
from typing import cast

import pytest

from ad_sales.platform.aio import new_event_loop
from ad_sales.platform.config import Settings


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark everything under tests/integration, so `just test` can skip it."""
    for item in items:
        if "integration" in item.path.parts:
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def anyio_backend() -> tuple[str, dict[str, object]]:
    return "asyncio", {"loop_factory": new_event_loop}


@pytest.fixture(autouse=True)
def no_ambient_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never see the developer's own ADS_* variables or .env file."""
    for name in list(os.environ):
        if name.upper().startswith("ADS_"):
            monkeypatch.delenv(name)
    monkeypatch.setitem(
        cast("dict[str, object]", Settings.model_config), "env_file", None
    )
