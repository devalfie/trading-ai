"""deploy/forward/record.sh under faults, against a local origin and a stand-in recorder."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "forward" / "record.sh"
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("timeout"),
                                reason="the GitHub job runs on Linux")

# Stands in for "python forward_report.py --db sqlite:///X record|report".
FAKE = """#!/usr/bin/env bash
db="${3#sqlite:///}"
case " $* " in
  *" report "*) [ -z "$REPORT_FAILS" ] && echo report >> "$6" ;;
  *" --no-trials "*) [ -z "$DAY_FAILS" ] || exit 1
     echo day >> "$db"; [ -z "$LOST" ] || echo "::error::DAY LOST: no record for 2026-12-28" ;;
  *) [ -z "$TRIALS_FAIL" ] || { echo junk >> "$db"; exit 1; }
     echo trials >> "$db" ;;
esac
"""

# git, except for the one step named in GIT_FAILS.
GIT = """#!/usr/bin/env bash
if [ -n "$GIT_FAILS" ] && [[ " $* " == *" $GIT_FAILS "* ]]; then exit 1; fi
exec "$REAL_GIT" "$@"
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                          check=True, capture_output=True, text=True, encoding="utf-8").stdout


def make(tmp_path: Path, reject_pushes: int = 0) -> None:
    origin, repo, bin_dir = tmp_path / "origin.git", tmp_path / "repo", tmp_path / "bin"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(repo))
    (repo / "deploy" / "forward").mkdir(parents=True)
    shutil.copy(SCRIPT, repo / "deploy" / "forward" / "record.sh")
    (repo / "deploy" / "forward" / "seed.db").write_text("seed\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "code")
    hook = origin / "hooks" / "pre-receive"
    hook.write_text(f'#!/bin/sh\nn=$(cat n 2>/dev/null || echo 0); echo $((n+1)) > n\n'
                    f'[ "$n" -ge {reject_pushes} ]\n', encoding="utf-8")
    bin_dir.mkdir()
    (bin_dir / "python").write_text(FAKE, encoding="utf-8")
    (bin_dir / "git").write_text(GIT, encoding="utf-8")
    for f in (hook, bin_dir / "python", bin_dir / "git"):
        f.chmod(0o755)


def record(tmp_path: Path, **faults: str):
    origin, repo, bin_dir = tmp_path / "origin.git", tmp_path / "repo", tmp_path / "bin"
    env = {**os.environ, **faults, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
           "FORWARD_RETRY_SECONDS": "0", "REAL_GIT": shutil.which("git")}
    done = subprocess.run(["bash", "deploy/forward/record.sh"], cwd=repo, env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    try:
        saved = git(origin, "show", "forward-record:forward.db").split()
    except subprocess.CalledProcessError:
        saved = []
    return done.returncode, saved


def run(tmp_path: Path, reject_pushes: int = 0, **faults: str):
    make(tmp_path, reject_pushes)
    return record(tmp_path, **faults)


def test_a_good_run_saves_the_day_then_the_trials(tmp_path):
    assert run(tmp_path) == (0, ["seed", "day", "trials"])


@pytest.mark.parametrize("fault", ["TRIALS_FAIL", "REPORT_FAILS"])
def test_broken_trials_or_report_still_save_the_day(tmp_path, fault):
    code, saved = run(tmp_path, **{fault: "1"})
    assert code == 0 and saved[:2] == ["seed", "day"] and "junk" not in saved


def test_a_rejected_push_is_tried_again_from_origin(tmp_path):
    assert run(tmp_path, reject_pushes=2) == (0, ["seed", "day", "trials"])


def test_a_push_that_never_works_fails_the_job(tmp_path):
    assert run(tmp_path, reject_pushes=99) == (1, [])


def test_a_day_that_cannot_be_recorded_fails_the_job(tmp_path):
    assert run(tmp_path, DAY_FAILS="1") == (1, [])


def test_a_lost_day_fails_the_job_after_saving(tmp_path):
    assert run(tmp_path, LOST="1") == (1, ["seed", "day", "trials"])


@pytest.mark.parametrize("step", ["add -f forward.db", "add -f forward_report.md", "commit"])
def test_a_day_that_cannot_be_committed_fails_the_job(tmp_path, step):
    make(tmp_path)
    _, before = record(tmp_path)                      # the branch exists already
    assert record(tmp_path, GIT_FAILS=step) == (1, before)
