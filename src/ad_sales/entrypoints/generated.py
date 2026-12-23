"""Docs generated from the code, committed so that a change to them is visible."""

import json
from pathlib import Path
from typing import cast

from pydantic import BaseModel

from ad_sales.booking.public import EVENTS, CloudEvent
from ad_sales.entrypoints.api import create_app
from ad_sales.platform.config import Settings

DOCS = Path("docs")


def envelope(event_type: str) -> type[BaseModel]:
    """The model of a whole event, for a type name known only at run time."""
    return cast("type[BaseModel]", CloudEvent.__class_getitem__(EVENTS[event_type]))


def files() -> dict[Path, str]:
    # Defaults only: a developer's .env must not change the result.
    app = create_app(Settings.model_construct())
    documents = {DOCS / "openapi.json": app.openapi()}
    for type_ in EVENTS:
        schema = envelope(type_).model_json_schema(mode="serialization")
        schema["title"] = type_
        schema["properties"]["type"]["const"] = type_
        documents[DOCS / "events" / f"{type_}.json"] = schema
    return {path: json.dumps(d, indent=2) + "\n" for path, d in documents.items()}
