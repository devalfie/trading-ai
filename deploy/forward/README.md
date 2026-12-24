# The forward record before the laptop is set up

`.github/workflows/forward-record.yml` records the engine's intended orders after each US market
close, on the `forward-record` branch (`forward.db`, and `forward_report.md` to read). A day with
no row before the next open stays missed. `seed.db` is the first row, the close of 23 Dec 2026.

- GitHub emails the repository owner when a scheduled run fails.
- GitHub pauses scheduled jobs after 60 days with no repository activity. Re-enable it on the
  Actions tab.
- Stop it: Actions tab, "Forward record", "Disable workflow". Do this once the laptop records.

## Moving the record to the laptop

`setup.ps1` does this on a laptop that has no `data\trading.db` yet, before the engine first
starts (`python scripts\forward_report.py adopt`). The phone's "Beating cash or a share fund?"
card reads that file. A database already there is never overwritten: the two cannot be merged.
