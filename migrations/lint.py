"""Checks the SQL of every migration with Squawk, for locks that stop bookings.

uv run python -m migrations.lint
"""

import io
import subprocess
import sys
import tempfile
from pathlib import Path

from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory


def write_sql(folder: Path) -> list[Path]:
    """What each revision's upgrade would run, one file per revision."""
    revisions = ScriptDirectory.from_config(Config("alembic.ini")).walk_revisions()
    files = []
    for revision in reversed(list(revisions)):
        sql = io.StringIO()
        context = MigrationContext.configure(
            dialect_name="postgresql", opts={"as_sql": True, "output_buffer": sql}
        )
        with Operations.context(context):
            revision.module.upgrade()
        files.append(folder / f"{revision.revision}.sql")
        files[-1].write_text(sql.getvalue(), encoding="utf-8")
    return files


def main() -> int:
    with tempfile.TemporaryDirectory() as folder:
        files = [str(path) for path in write_sql(Path(folder))]
        return subprocess.run(
            ["squawk", "--config", ".squawk.toml", *files], check=False
        ).returncode


if __name__ == "__main__":
    sys.exit(main())
