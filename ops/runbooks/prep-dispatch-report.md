# Report-only prep dispatch

**Status: UNEXECUTED / OPERATOR-GATED.** Local candidate of MPI-DDEP D2. Nothing here has run
against the NAS. Applying the migration, deploying and switching on are separate operator
decisions.

## 1. What it does

It reads your native Meetings for the next 14 days, keeps the job table
`knowledge.prep_dispatch_jobs` in step with them, and says when each prep would be offered,
when it would finish and what would be late.

It cannot offer a job, wake a worker, take the production prep lock, or write a prep, Meeting,
plan or calendar entry: the code it is made of has no way to reach any of them. No setting
turns it into a dispatcher.

The forecast times follow from assumed work times (60 minutes for a first prep, 20 for a
refresh). They are not measured, and nothing in a report says that a prep or notebook is ready.
Only `measured` is measured: how long the report itself took.

The forecast replays the dispatcher's rules from when each Meeting was first seen. A job with
`before_report` would already have begun by now. Work on Meetings that have started, were
cancelled or moved is replayed too, for deadlines up to seven days back: it took slots.

It assumes that every worker finishes in the assumed time and renews its claim when My PA
cannot be read. A claim lasts 90 minutes and can be renewed to 150 in all, never into the last
five minutes before the start. These numbers are assumptions too. The outlook `needs_release`
is a prep that a real dispatcher would stop until a person releases it by name: its claim ran
out during a longer outage or over the midnight before a closed day, on which nothing is
written, or it was interrupted on each of its three attempts.

`attempts` says how often one prep is begun. `begun` counts all beginnings in the replay and
`interrupted` those of them that are lost. All take slots and are in `peak_planned`;
`queued_minutes` is only the time in which no slot was free.

What happens between two reports is not seen. When the database itself is down, no report runs
and no claim can be renewed: that is in no forecast.

`calendar` is `null`: neither the step nor the command reads Google Calendar, so differences
from it are unknown.

## 2. Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `MY_PA_PREP_DISPATCH_REPORT_ENABLED` | `false` | Runs the report on the `cycles` plane. |
| `MY_PA_PREP_DISPATCH_REPORT_INTERVAL_SECONDS` | `900` | How often, 300 to 86400. |
| `MY_PA_PREP_DISPATCH_EXCLUSIONS` | none | JSON: `{"titles": [...], "series_titles": [...], "series_ids": [...], "on_dates": [["2027-01-11", "mtg_..."]]}`; the last two are optional. Required by the step and the command. It names real Meetings: keep it in the owner-only env file. |

Name a series by its id (`meeting_series_id` in `meetings.list`) where it has one: a new title
does not change it. Otherwise write the name exactly as My PA stores it, prefix included. A name
that differs excludes nothing, and nothing is guessed. `on_dates` excludes one Meeting on one
local date and then no more.

`exclusions` says for each rule how many Meetings of the 14 days it finds and in how many
series. It gives no name: `position` is its place in the alphabetical order of its kind. A
dated rule is left out when its date has passed. `exclusions_unmatched` counts the rules that
find none: check them before trusting a report. `exclusions_ambiguous` counts the names that
several series carry: all of them are excluded, so use the id if only one is meant.

## 3. Use

Migration `9ec464fbffaa` first (one empty table). Then one report, printed as JSON:

```text
PYTHONPATH=src python -m my_pa.bootstrap.prep_dispatch_report
```

Exit `0`: the report adds up. `3`: it has `faults` and forecasts nothing. `1`: refused, with one
code: `settings`, `lock_held`, `ledger_in_use` or `run_failed`.

The report holds Meeting and job ids, times and counts. It holds no title, person or prep text.
The step logs one line of counts, `prep_dispatch_report.run`.

| Fault | Meaning |
| --- | --- |
| `roster_unavailable`, `roster_not_read_to_the_end` | The Meetings could not be read, or not all. Known jobs are kept. |
| `roster_moved_while_read` | A Meeting came back twice. The next report settles it. |
| `rows_do_not_add_up`, `jobs_do_not_match_the_roster`, `jobs_without_a_forecast`, `more_work_than_slots` | An internal check failed. Report it; do not use the numbers. |

`ledger_in_use` means that the table holds jobs that a real dispatcher has offered. The
report leaves them alone.

## 4. Stop and remove

Set the switch to `false` and recreate the scheduler. The table can stay.

The migration's downgrade refuses while the table holds a row, because a row of a real
dispatcher can be the only record of a prep write. If only reports have ever written to it,
delete the rows by hand and then downgrade.

Before a real dispatcher uses this table, decide whether to empty it. Jobs left by reports keep
the time at which a Meeting was first seen, and a Meeting that has started is closed with
`not_run_report_only`.
