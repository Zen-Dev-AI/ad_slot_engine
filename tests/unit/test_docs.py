"""Docs are claims: these fail when the code and the docs disagree."""

import re
from pathlib import Path

import pytest

import ad_sales
from ad_sales.entrypoints import generated

ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(ad_sales.__file__).parent
INSTRUMENT = re.compile(r"create_(?:counter|histogram|gauge)\(\s*\"([a-z_]+)\"")


def test_generated_docs_are_current(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)
    stale = [
        str(path)
        for path, content in generated.files().items()
        if not path.exists() or path.read_text(encoding="utf-8") != content
    ]
    assert not stale, "run `just docs`"


def test_the_design_lists_exactly_the_metrics_in_the_code() -> None:
    design = (ROOT / "docs/design.md").read_text(encoding="utf-8")
    table = design.split("| Metric | Phase | Alert |")[1].split("\n\n")[0]
    documented = {
        re.sub(r"\{.*", "", name)
        for row in table.splitlines()[2:]
        for name in re.findall(r"`([a-z_{, }]+)`", row.split("|")[1])
    }
    in_code = {
        name
        for path in SOURCE.rglob("*.py")
        for name in INSTRUMENT.findall(path.read_text(encoding="utf-8"))
    }
    later = {"makegood_backlog", "outbox_lag_seconds", "dlq_depth"}  # phases 3 and 4
    assert in_code == documented - later
