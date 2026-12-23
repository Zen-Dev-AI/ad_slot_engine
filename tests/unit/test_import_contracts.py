"""The import contracts really bind: a forbidden import breaks them."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def lint_imports(root: Path) -> subprocess.CompletedProcess[str]:
    script = Path(sys.executable).with_name("lint-imports")
    return subprocess.run(
        [script, "--no-cache"],
        cwd=root,
        # The copy comes before the installed package on the import path.
        env={**os.environ, "PYTHONPATH": str(root / "src"), "PYTHONUTF8": "1"},
        capture_output=True,
        encoding="utf-8",
        check=False,
    )


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    shutil.copy(ROOT / "pyproject.toml", tmp_path)
    shutil.copytree(ROOT / "src", tmp_path / "src")
    return tmp_path


def test_an_unchanged_copy_passes(copy: Path) -> None:
    result = lint_imports(copy)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("module", "forbidden", "contract"),
    [
        ("intake/__init__.py", "ad_sales.booking.services", "intake uses only"),
        ("booking/services/__init__.py", "ad_sales.intake", "Modules:"),
        ("platform/db.py", "ad_sales.booking.public", "Modules:"),
        ("booking/services/__init__.py", "ad_sales.booking.adapters", "Layers inside"),
        ("booking/api/__init__.py", "ad_sales.booking.adapters", "Layers inside"),
        ("booking/domain/__init__.py", "sqlalchemy", "framework-free"),
        ("booking/public.py", "ad_sales.platform.config", "framework-free"),
    ],
)
def test_a_forbidden_import_fails(
    copy: Path, module: str, forbidden: str, contract: str
) -> None:
    with (copy / "src/ad_sales" / module).open("a", encoding="utf-8") as file:
        file.write(f"\nimport {forbidden}\n")

    result = lint_imports(copy)

    assert result.returncode == 1, result.stdout + result.stderr
    broken = [line for line in result.stdout.splitlines() if "BROKEN" in line]
    assert any(contract in line for line in broken), result.stdout
