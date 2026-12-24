#!/usr/bin/env bash
# Append today's row to the record kept on the `forward-record` branch, and push it.
# The first run creates the branch from seed.db. A row that cannot be written fails the job.
set -euo pipefail

branch=forward-record
seed="$PWD/deploy/forward/seed.db"
work="$(mktemp -d)/record"

found=0
git ls-remote --exit-code --heads origin "$branch" >/dev/null || found=$?
case $found in
  0) git fetch -q origin "$branch"
     git worktree add -q --detach "$work" FETCH_HEAD ;;
  2) git worktree add -q --detach "$work"          # no such branch yet
     git -C "$work" checkout -q --orphan "$branch"
     git -C "$work" rm -rqf .
     cp "$seed" "$work/forward.db" ;;
  *) echo "could not ask origin about $branch" >&2; exit 1 ;;   # never start over by mistake
esac

db="sqlite:///$work/forward.db"
python scripts/forward_report.py --db "$db" record
python scripts/forward_report.py --db "$db" report --out "$work/forward_report.md"

cd "$work"
git add -f forward.db forward_report.md
if git diff --cached --quiet; then
  echo "nothing new to save"
  exit 0
fi
git -c user.name="forward record" -c user.email="actions@users.noreply.github.com" \
  commit -qm "Forward record $(date -u +%F)"
git push -q origin "HEAD:refs/heads/$branch"
