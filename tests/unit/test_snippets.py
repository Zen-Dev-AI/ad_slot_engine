"""Docs quote the code, and links lead somewhere: these fail when they don't.

A source snippet stands under a line that names its file::

    From `locks.py`:

The path is relative to the page, or to the root of the repo. The snippet's
lines must be in that file, next to each other and in the same order; only the
indentation of the whole block may differ. A line `# ...` (`-- ...` in SQL,
`// ...` in JavaScript) marks a gap.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from textwrap import dedent

import pytest

ROOT = Path(__file__).resolve().parents[2]
FOLDERS = ("docs", "concepts", "system-design", "src", "migrations", "loadtest")
# Commands, output and diagrams. Every other block counts as source code.
NOT_SOURCE = {"", "sh", "powershell", "text", "mermaid"}
FENCE = re.compile(r"^```(.*?)^```$", re.MULTILINE | re.DOTALL)
SOURCE_LINE = re.compile(r"^From `([^`]+)`.*:$")
GAPS = {"# ...", "-- ...", "// ..."}
LINK = re.compile(r"\]\(([^)\s]+)\)")


@dataclass(frozen=True)
class Block:
    info: str  # what follows the opening ```
    body: str
    before: str  # the last line above it that isn't blank


def pages() -> list[Path]:
    nested = (path for folder in FOLDERS for path in (ROOT / folder).rglob("*.md"))
    return sorted([*ROOT.glob("*.md"), *nested])


def blocks(text: str) -> Iterator[Block]:
    for found in FENCE.finditer(text):
        info, _, body = found[1].partition("\n")
        above = text[: found.start()].rstrip().splitlines()
        yield Block(info.strip(), body, above[-1] if above else "")


def parts(snippet: str) -> list[list[str]]:
    """The snippet's lines, split at its gaps."""
    result: list[list[str]] = [[]]
    for line in snippet.splitlines():
        if line.strip() in GAPS:
            result.append([])
        else:
            result[-1].append(line)
    return [part for part in map(normal, result) if part]


def normal(lines: list[str]) -> list[str]:
    text = "\n".join(line.rstrip() for line in lines)
    return dedent(text).strip("\n").splitlines()


def is_quoted(snippet: str, source: str) -> bool:
    lines = source.splitlines()
    position = 0
    wanted = parts(snippet)
    for part in wanted:
        size = len(part)
        for start in range(position, len(lines) - size + 1):
            if normal(lines[start : start + size]) == part:
                position = start + size
                break
        else:
            return False
    return bool(wanted)


def problems(page: Path, text: str) -> list[str]:
    folder = page.relative_to(ROOT).parts[0]
    found = []
    for block in blocks(text):
        words = block.info.split()
        if (words[0] if words else "") in NOT_SOURCE:
            continue
        where = f"the block under {block.before!r}"
        if folder == "concepts" and words[1:] == ["illustration"]:
            continue
        if folder in {"docs", "concepts"}:
            found.append(f"{where}: source code belongs in a feature README")
            continue
        named = SOURCE_LINE.match(block.before)
        if not named:
            found.append(f"{where}: no line that names its source file")
            continue
        source = next(
            (p for base in (page.parent, ROOT) if (p := base / named[1]).is_file()),
            None,
        )
        if source is None:
            found.append(f"{where}: no such file")
        elif not is_quoted(block.body, source.read_text(encoding="utf-8")):
            found.append(f"{where}: the code has changed")
    return found


def anchors(text: str) -> set[str]:
    headings = re.findall(r"^#+ (.+)$", FENCE.sub("", text), re.MULTILINE)
    return {
        re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
        for heading in headings
    }


def broken_links(page: Path, text: str) -> list[str]:
    broken = []
    for link in LINK.findall(FENCE.sub("", text)):
        if link.startswith(("http://", "https://")):
            continue
        path, _, anchor = link.partition("#")
        target = (page.parent / path).resolve() if path else page
        # A link out of the repo works on one computer only.
        if not target.is_relative_to(ROOT) or not (target == page or target.exists()):
            broken.append(link)
        elif anchor:
            there = text if target == page else target.read_text(encoding="utf-8")
            if anchor not in anchors(there):
                broken.append(link)
    return broken


@pytest.mark.parametrize("page", pages(), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_snippets_and_links_are_current(page: Path) -> None:
    text = page.read_text(encoding="utf-8")
    assert problems(page, text) == []
    assert broken_links(page, text) == []


SOURCE = """\
def outer():
    first = 1
    if first:
        second = 2
    return second
"""


@pytest.mark.parametrize(
    ("snippet", "quoted"),
    [
        ("first = 1\nif first:\n    second = 2", True),
        ("def outer():\n    # ...\n    return second", True),
        ("first = 1\nsecond = 2", False),  # a gap that isn't marked
        ("first = 1\nif first:\nsecond = 2", False),  # another indentation
        ("return second\n# ...\nfirst = 1", False),  # another order
        ("first = 2", False),
        ("# ...", False),  # quotes nothing
    ],
)
def test_the_check_notices_a_changed_line(snippet: str, *, quoted: bool) -> None:
    assert is_quoted(snippet, SOURCE) is quoted


@pytest.mark.parametrize(
    ("page", "text", "why"),
    [
        ("src/README.md", "Text\n\n```python\nx = 1\n```\n", "names its source"),
        ("src/README.md", "From `no.py`:\n\n```python\nx = 1\n```\n", "no such file"),
        ("src/README.md", "From `pyproject.toml`:\n\n```toml\nx\n```\n", "changed"),
        ("docs/a.md", "From `justfile`:\n\n```sql\nx\n```\n", "feature README"),
        ("concepts/a.md", "Text\n\n```python\nx = 1\n```\n", "feature README"),
    ],
)
def test_the_check_refuses_other_source_blocks(page: str, text: str, why: str) -> None:
    (problem,) = problems(ROOT / page, text)
    assert why in problem


def test_the_check_allows_commands_and_illustrations() -> None:
    text = "```sh\njust dev\n```\n\n```python illustration\nx = 1\n```\n"
    assert problems(ROOT / "concepts/a.md", text) == []


def test_the_check_finds_broken_links() -> None:
    text = "# One `two`\n\n[a](#one-two) [b](#three) [c](no.md) [d](../../x.md)"
    assert broken_links(ROOT / "docs/a.md", text) == ["#three", "no.md", "../../x.md"]
