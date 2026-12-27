#!/usr/bin/env bash
# Append today's row to the record kept on the `forward-record` branch, and push it.
# The first run creates the branch from seed.db. A row that cannot be written fails the job.
# The day is saved and pushed first; the trial lists follow, so they cannot cost it.
set -euo pipefail

branch=forward-record
seed="$PWD/deploy/forward/seed.db"
root="$PWD"
script="$root/scripts/forward_report.py"
pause="${FORWARD_RETRY_SECONDS:-20}"
log="$(mktemp)"

fresh_copy() {      # the record as origin has it now, in $work
  work="$(mktemp -d)/record"
  local found=0
  git -C "$root" ls-remote --exit-code --heads origin "$branch" >/dev/null || found=$?
  case $found in
    0) git -C "$root" fetch -q origin "$branch"
       git -C "$root" worktree add -q --detach "$work" FETCH_HEAD ;;
    2) git -C "$root" worktree add -q --detach "$work"          # no such branch yet
       git -C "$work" checkout -q --orphan "new-$branch-${work//[!a-zA-Z0-9]/}"   # a retry needs a new name
       git -C "$work" rm -rqf .
       cp "$seed" "$work/forward.db" ;;
    *) echo "::error::could not ask origin about $branch" >&2; exit 1 ;;   # never start over by mistake
  esac
  db="sqlite:///$work/forward.db"
}

save() {            # commit what changed and push it
  # Called under `if` and `||`, where `set -e` is off: each step says so if it fails.
  timeout 5m python "$script" --db "$db" report --out "$work/forward_report.md" \
    || echo "::warning::the report could not be written; saving the record without it"
  git -C "$work" add -f forward.db || return 1
  if [ -f "$work/forward_report.md" ]; then git -C "$work" add -f forward_report.md || return 1; fi
  if git -C "$work" diff --cached --quiet; then
    echo "nothing new to save"
    return 0
  fi
  git -C "$work" -c user.name="forward record" -c user.email="actions@users.noreply.github.com" \
    commit -qm "Forward record $(date -u +%F)" || return 1
  timeout 2m git -C "$work" push -q origin "HEAD:refs/heads/$branch"
}

# The day. If it cannot be saved (say someone else pushed), start from origin again.
for attempt in 1 2 3; do
  fresh_copy
  if ! timeout 10m python "$script" --db "$db" record --no-trials 2>&1 | tee "$log"; then
    echo "::error::not recorded on this try (a day with no record before the next open is lost)"
    exit 1
  fi
  if save; then break; fi
  if [ "$attempt" = 3 ]; then
    echo "::error::the record could not be saved, so this try saved nothing"
    exit 1
  fi
  sleep "$pause"
done
lost=0
if grep -q '^::error::DAY LOST' "$log"; then lost=1; fi

# The trial lists. Nothing here can undo the push above.
if timeout 25m python "$script" --db "$db" record; then
  save || echo "::warning::the trial rows could not be pushed; a later try adds them"
else
  echo "::warning::the trial lists failed; the day itself is saved"
fi

if [ "$lost" = 1 ]; then exit 1; fi      # loud, after everything is saved
