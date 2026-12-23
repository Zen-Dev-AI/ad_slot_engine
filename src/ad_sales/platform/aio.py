"""The one place event loops are created."""

import asyncio


def new_event_loop() -> asyncio.AbstractEventLoop:
    """A selector-based loop on every OS.

    Windows defaults to the Proactor loop, which psycopg's async mode doesn't
    support. On Linux the selector loop already is the default.
    """
    return asyncio.SelectorEventLoop()
