"""The ``ads`` command: every process starts here."""

from typing import Annotated

import typer
import uvicorn
from alembic import command
from alembic.config import Config

from ad_sales.entrypoints import worker as worker_process
from ad_sales.platform.config import get_settings
from ad_sales.platform.logs import configure_logging

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command()
def api(
    host: str = "127.0.0.1",
    port: int = 8010,
    reload: Annotated[bool, typer.Option(help="One process, for development.")] = False,
) -> None:
    """Run the HTTP API."""
    uvicorn.run(
        "ad_sales.entrypoints.api:create_app",
        factory=True,
        host=host,
        port=port,
        reload=reload,
        reload_dirs=["src"] if reload else None,
        workers=None if reload else get_settings().api_processes,
        loop="ad_sales.platform.aio:new_event_loop",
        log_config=None,  # create_app configures logging
        access_log=False,
        timeout_graceful_shutdown=20,
    )


@app.command()
def worker() -> None:
    """Run the worker: periodic loops and the queue consumer."""
    worker_process.main()


@app.command()
def migrate() -> None:
    """Upgrade the database to the newest migration (run from the repo root)."""
    settings = get_settings()
    configure_logging(level=settings.log_level, json=settings.log_json)
    command.upgrade(Config("alembic.ini"), "head")


if __name__ == "__main__":
    app()
