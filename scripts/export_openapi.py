#!/usr/bin/env python3
"""
Export the phone API contract from the server code.

    python scripts/export_openapi.py            write docs/openapi.json + Android snapshots
    python scripts/export_openapi.py --check    exit 1 if either is out of date (used by check.sh)

What it writes:
  docs/openapi.json
      The OpenAPI document FastAPI builds from the routes and pydantic schemas.
      The live server keeps it hidden (openapi_url=None); this file is the
      reviewable record of the contract, so an API change shows up in the diff.
  android/app/src/test/resources/contract/*.json
      One real response per phone route from a seeded in-process server.
      The app's ContractSnapshotTest parses each with the real Kotlin models,
      so a server change the app can't read fails the Android unit tests.

Snapshots are compared by shape (keys and value types), not by value, so
timestamps and ids changing between runs don't count as drift.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))

from loguru import logger  # noqa: E402

from tests.contract.stack import (  # noqa: E402
    OPENAPI_FILE,
    SNAPSHOT_DIR,
    build_stack,
    capture_responses,
    openapi_schema,
    shape,
    shape_diff,
)


def _dump(data: object) -> str:
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--check", action="store_true", help="don't write; exit 1 on drift")
    args = ap.parse_args(argv)
    logger.remove()  # the seeded engine logs fills and blocks; not useful here

    with build_stack() as stack:
        schema = openapi_schema(stack.app)
        responses = capture_responses(stack)

    problems: list[str] = []
    current = json.loads(OPENAPI_FILE.read_text(encoding="utf-8")) if OPENAPI_FILE.exists() else None
    if current != schema:
        problems.append(f"{OPENAPI_FILE.relative_to(REPO)} is out of date")
        if not args.check:
            OPENAPI_FILE.write_text(_dump(schema), encoding="utf-8")

    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    wanted = {f"{name}.json" for name in responses}
    for stale in sorted(p for p in SNAPSHOT_DIR.glob("*.json") if p.name not in wanted):
        problems.append(f"stale snapshot {stale.name}")
        if not args.check:
            stale.unlink()
    for name, body in responses.items():
        path = SNAPSHOT_DIR / f"{name}.json"
        old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        diffs = ["missing"] if old is None else shape_diff(shape(old), shape(body))
        if diffs:
            problems += [f"snapshot {name}.json: {d}" for d in diffs]
            if not args.check:
                path.write_text(_dump(body), encoding="utf-8")

    if not problems:
        print("API contract is up to date.")
        return 0
    for p in problems:
        print(("DRIFT: " if args.check else "updated: ") + p)
    if args.check:
        print("Run: python scripts/export_openapi.py   (then review and commit the diff)")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
