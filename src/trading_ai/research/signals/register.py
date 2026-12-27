"""Read every lane's list of ideas and ask which results are more than luck.

Each lane keeps one Markdown file with a table (see the register's README). Rows from all files
are pooled with the Benjamini-Hochberg rule. A row with no p yet still counts towards the total,
as if it had failed, so the bar does not drop because a test is unfinished.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

RATE = 0.10
_PIPE = re.compile(r"(?<!\\)\|")
_NUMBER = re.compile(r"(?:below |under |[<~≈] ?)?(\d*\.?\d+(?:e-\d+)?)(?!\.?\w|%)", re.IGNORECASE)


class RegisterError(ValueError):
    """A row that cannot be read. Never skipped quietly, because that would lower the bar."""


@dataclass(frozen=True)
class Idea:
    lane: str
    id: str
    text: str
    variants: int
    p: float | None      # None: not finished
    result: str

    @property
    def name(self) -> str:
        return f"{self.lane}/{self.id}"


@dataclass(frozen=True)
class Pooled:
    ideas: tuple[Idea, ...]     # finished first, smallest p first
    rate: float
    cleared: tuple[Idea, ...]

    @property
    def finished(self) -> int:
        return sum(i.p is not None for i in self.ideas)

    @property
    def variants(self) -> int:
        return sum(i.variants for i in self.ideas)

    def bar(self, rank: int) -> float:
        """The p that the idea in this place (from 1) is compared with."""
        return self.rate * rank / len(self.ideas)


def pool(ideas: Sequence[Idea], rate: float = RATE) -> Pooled:
    if not 0 < rate < 1:
        raise ValueError("rate must be between 0 and 1")
    ranked = sorted(ideas, key=lambda i: (i.p is None, i.p or 0.0, i.name))
    keep = 0
    for n, idea in enumerate(ranked, 1):
        if idea.p is not None and idea.p <= rate * n / len(ranked):
            keep = n
    return Pooled(tuple(ranked), rate, tuple(ranked[:keep]))


def read_register(folder: Path) -> list[Idea]:
    files = sorted(p for p in folder.glob("*.md") if p.name.lower() != "readme.md")
    if not files:
        raise RegisterError(f"no register files in {folder}")
    ideas: list[Idea] = []
    for path in files:
        found = _read_file(path)
        if not found:
            raise RegisterError(f"{path.name}: no table of ideas found")
        ideas += found
    seen: set[str] = set()
    for idea in ideas:
        if idea.name in seen:
            raise RegisterError(f"{idea.name} is listed twice")
        seen.add(idea.name)
    return ideas


def _cells(line: str) -> list[str]:
    return [c.strip().replace(r"\|", "|") for c in _PIPE.split(line.strip())[1:-1]]


def _read_file(path: Path) -> list[Idea]:
    ideas = []
    columns: dict[str, int] | None = None
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.lstrip().startswith("|"):
            if len(_PIPE.findall(line)) > 2:
                raise RegisterError(f"{path.name}:{n}: a table row must start with '|'")
            columns = None
            continue
        cells = _cells(line)
        if columns is None:
            heads = [c.lower() for c in cells]
            if not heads or heads[0] != "#":
                raise RegisterError(f"{path.name}:{n}: a table row with no '#' heading above it. "
                                    "Is there a blank line inside the table?")
            columns = {}
            for key, start in (("id", "#"), ("idea", "idea"), ("variants", "variants"),
                               ("p", "p ("), ("result", "result")):
                match = [i for i, h in enumerate(heads) if h.startswith(start)]
                if len(match) != 1:
                    raise RegisterError(f"{path.name}:{n}: expected one '{start}' column")
                columns[key] = match[0]
            width = len(cells)
            continue
        if all(set(c) <= set("-: ") for c in cells):
            continue
        where = f"{path.name}:{n}"
        if len(cells) != width:
            raise RegisterError(f"{where}: {len(cells)} cells, expected {width}")
        got = {k: cells[i] for k, i in columns.items()}
        ideas.append(Idea(path.stem, got["id"], got["idea"], _variants(got["variants"], where),
                          _p_value(got["p"], where), got["result"]))
    return ideas


def _variants(cell: str, where: str) -> int:
    match = re.match(r"\d+", cell)
    if match is None:
        raise RegisterError(f"{where}: cannot read the number of variants from {cell!r}")
    return int(match.group())


def _p_value(cell: str, where: str) -> float | None:
    """The first number in the cell. ``below 0.001`` counts as 0.001, the largest it can be."""
    if not cell or cell in {"-", "–", "—"}:
        return None
    match = _NUMBER.match(cell)
    if match is None:
        raise RegisterError(f"{where}: cannot read p from {cell!r}; leave it empty if unfinished")
    p = float(match.group(1))
    if not 0 < p <= 1:
        raise RegisterError(f"{where}: p must be above 0 and at most 1, got {p}")
    return p
