"""Docs generated from the code, committed so that a change to them is visible."""

import json
from pathlib import Path

from ad_sales.entrypoints.api import create_app
from ad_sales.platform.config import Settings

DOCS = Path("docs")


def files() -> dict[Path, str]:
    # Defaults only: a developer's .env must not change the result.
    app = create_app(Settings.model_construct())
    return {DOCS / "openapi.json": json.dumps(app.openapi(), indent=2) + "\n"}
