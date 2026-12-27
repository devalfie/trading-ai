# The forward record before the laptop is set up

`.github/workflows/forward-record.yml` records the engine's intended orders after each US market
close, on the `forward-record` branch (`forward.db`, and `forward_report.md` to read). A day with
no row before the next open stays missed. `seed.db` is the first row, the close of 23 Dec 2026.

- A try saves and pushes the day first, then runs the trial lists, each with its own time limit.
  A trial that fails is logged in the record and filled in by a later try before the next open.
- A failed try shows red on the Actions tab, and GitHub emails whoever last changed the schedule
  (if their notification settings allow it). One red try with a green one after it lost nothing.
- A lost day cannot be recreated honestly. The try that finds one says `DAY LOST` or
  "this day is lost" and fails, and the report counts the missed sessions.
- GitHub pauses scheduled jobs after 60 days with no repository activity. Re-enable it on the
  Actions tab.
- Stop it: Actions tab, "Forward record", "Disable workflow". Do this once the laptop records.

## Moving the record to the laptop

`setup.ps1` does this on a laptop that has no `data\trading.db` yet, before the engine first
starts (`python scripts\forward_report.py adopt`). The phone's "Beating cash or a share fund?"
card reads that file. A database already there is never overwritten: the two cannot be merged.
