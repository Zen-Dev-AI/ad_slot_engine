"""The one place event loops are created."""

import asyncio
import sys


def new_event_loop() -> asyncio.AbstractEventLoop:
    """uvloop, or on Windows, which it doesn't support, a selector loop.

    Windows defaults to the Proactor loop, which psycopg's async mode doesn't
    support.
    """
    if sys.platform != "win32":
        import uvloop  # noqa: PLC0415 (not installed on Windows)

        return uvloop.new_event_loop()
    return asyncio.SelectorEventLoop()
