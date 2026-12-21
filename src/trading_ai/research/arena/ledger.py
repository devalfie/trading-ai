"""Append-only trial ledger. Every scored run is a trial; the deflated Sharpe
is charged with the ledger's count, so quietly trying many variants shows up.

Default location is shared by every thread: ``/mnt/project-files/research/arena``
when it exists, else ``research-arena/`` in the repo (git-ignored). Override
with ``TRADING_ARENA_DIR``.
"""

from __future__ import annotations

import json
import os
import statistics
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[4]


def arena_dir() -> Path:
    env = os.environ.get("TRADING_ARENA_DIR")
    if env:
        return Path(env)
    shared = Path("/mnt/project-files")
    return shared / "research" / "arena" if shared.is_dir() else ROOT / "research-arena"


class Ledger:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or arena_dir() / "trials.jsonl"

    def records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue      # a torn write from a crashed run; skip it
        return out

    def append(self, record: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, sort_keys=True, default=str) + "\n"
        with self.path.open("a", encoding="utf-8") as fh:   # one write per line: atomic enough
            fh.write(line)

    def trials(self, suite: str) -> list[dict[str, Any]]:
        return [r for r in self.records() if r.get("suite") == suite]

    def trial_count(self, suite: str) -> int:
        return len(self.trials(suite))

    def sharpe_std(self, suite: str) -> float | None:
        """Std of annualised Sharpes over the suite's trials (None below 5 trials)."""
        s = [r["score"]["sharpe"] for r in self.trials(suite) if "score" in r]
        return statistics.stdev(s) if len(s) >= 5 else None
