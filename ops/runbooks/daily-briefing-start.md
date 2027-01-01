# The start of the daily briefing

Owner decisions of 2026-12-30: the briefing does not run at fixed times, and it does not start
before nothing is pending. After the 2:00 a.m. e-mail sync My PA checks its own data and then wakes
the tasks by e-mail, over the same route as the meeting preparation. The rules are
`domain/reports/daily_start.py`, the step is `application/daily_start.py`, on the `cycles` plane.
**Off by default.**

Nothing starts on a Saturday, a Sunday or a holiday, and no message is repeated then.

## 1. The check

From 3:00 a.m. on an operating day, every minute, from My PA's own records.

| Source | Current when |
| --- | --- |
| All three below | A look that started after 2:00 a.m. ended `completed`, no file was still arriving, and none that came since the previous operating day's sync was too large or stands refused at its path |
| E-mail | Also, each mailbox for itself: covered without a gap from the previous operating day's sync to 2:00 a.m. (10 minutes of slack for the capture), counting only batches proven to be stored |
| Calendar | My PA has no source for it: the last record of this night's sync is good (section 1a). With a source of its own, also: the newest update was made after midnight, in New York, and every update is applied |
| Project reports | Nothing more: they come when their sender makes them, so their age is only recorded |

| Work | Done when |
| --- | --- |
| Files (`files`) | No upload or publication by a client that moved in the last hour is open. One that waits for a person's approval does not count |
| E-mail attachments (`attachments`) | In the attachment folders of new messages nothing changed for 10 minutes |
| Meeting records (`transcripts`) | Every new transcript file belongs to a meeting |
| Handwriting (`handwriting`) | Every notebook whose new handwriting was fetched has been read |
| My PA's own work (`work`) | No look for new files is running or hangs without a later one that ended, and no source, capture or schedule job waits or runs |

**E-mail, the calendar and the project reports are expected.** One of them that My PA has no source
for is named as missing, and the day is `NOT_CONFIRMED`. `MY_PA_DAILY_START_WITHOUT` lets a day be
confirmed without the calendar or the project reports, never without e-mail. The notebook's coverage
then says that it was not checked (`notes` in `START.json`), for the calendar with the time when the
last new meeting was entered. A changed meeting does not count: the history does not tell a new time
from a new prep or note. Without that line neither the producer nor the worker lets the notebook
through. A source that is there is checked in any case.

Of the work, only what is switched on is asked. The document features (extraction, classification, enrichment, relations) are never
asked: they work on the whole archive, not on one night.

New means: since the previous operating day's 2:00 a.m. sync. **Older unfinished work is stuck.** It
would hold up every morning, so it is not waited for; `noted` in `START.json` and in the `check`
command counts it. There too: new messages with attachments that have no attachment folder. My PA
cannot know whether one will come.

A check that fails (a query that takes too long, a folder that is away) counts as "could not look"
for its own source. It never keeps the day from starting at 4:00.

Two looks in a row, a minute apart, must find everything current and done. The second one is right
before the message: `START.json` then says `CONFIRMED`, and its `cutoff_at` is that moment. Only
what arrived before it counts for the day. If that has not happened before 4:00 a.m., it says `NOT_CONFIRMED`, with cutoff
4:00 and what is missing in plain words. The briefing is still made. Page 1 names what is
missing, as much as fits, and counts the rest. On a day without a new finding, page 1 says that first.

The later limits move with the start:

| | All in at 3:01 | Started at 4:00 |
| --- | --- | --- |
| Lanes are not waited for after (cutoff + 40 minutes) | 3:41 | 4:40 |
| The notebook is due (cutoff + 90 minutes) | 4:31 | 5:30 |
| Nothing is made or sent after (latest start + 2 hours 45 minutes) | 6:45 | 6:45 |

The lanes' 40 minutes run from their message when that is later than the cutoff. **At 5:15 a.m. (90
minutes before the end) a day whose research was not asked is not begun any more**: nobody is woken,
no `START.json` is made, and it is told (section 3a).

A day without a `START.json` keeps 2:45, 3:25, 4:15 and 5:30.

## 1a. The record of the calendar sync

ChatLLM reads Outlook and enters the meetings in My PA. My PA cannot see whether it ran, so after
**every** run, also one that changed nothing, it leaves one small file (`files.write_text`, which it
may use already; no new right). Workspace: the notebooks' one. Folder:
`MY_PA_DAILY_START_CALENDAR_ROOT`.

**Step for the install:** a file write makes no parent folder. Before the first record, on the NAS,
make the folder under the workspace's root with owner 10001 (`sudo install -d -o 10001 ...`), and
check it with `files.list`.

The start takes the **last** record that came after midnight, New York. When it came is the file's
change time on My PA's own disk, never what the record says. (No client can choose that time, but
renaming a file moves it to that moment; so the record's own times must be of this night as well.)
The notebook gives the time when the sync ended, which can be earlier. It is good only when all of this holds;
otherwise the start waits until 4:00, and page 1 names the reason:

| Page 1 says | When |
| --- | --- |
| no record of a sync of this night was received | No file of this day came after midnight. The hourly runs of the day before never count |
| the record of the last sync could not be read | Not exactly these fields, or no JSON |
| the times in the last sync's record are not of this night | Begun before midnight, in a wrong order, or more than 5 minutes after My PA received it |
| the last sync was not complete | `complete` is false, or something `failed` |
| the last sync did not cover this day | The day is not between `first_day` and `last_day` |
| the last sync read no meeting at all | `read` is 0: more likely a lost login than an empty calendar |

A good one lets the day be `CONFIRMED`, and the coverage says when the calendar was last synced and
for which days. **The record is ChatLLM's claim.** It does not prove that each meeting is right, and
My PA does not compare the meetings with Outlook. `MY_PA_DAILY_START_WITHOUT=calendar` is the way
back: the record is then not asked.

A run is needed after midnight and well before 4:00 on every operating day, for this day and the next
7: 2:30 a.m. New York. A run of that night for this day alone also counts for this day; a run of the
day before never does, whatever it covers.

The records stay: nobody has to remove them, and My PA never does. Only this day's names are looked
at; with 20,000 files, some five years, one look took 0.1 seconds. Who tidies up may move old months
away, never this day's.

The text for the ChatLLM task (`tests/unit/test_daily_calendar.py` reads its example):

<!-- calendar-sync-text -->
```text
AFTER EVERY RUN: LEAVE ONE RECORD IN MY PA

Do this as the last step of every calendar sync run, also when nothing changed, and also when
the run failed or stopped early. One run, one record.

Call My PA's files.write_text once, with:
- workspace_id: mcp
- path: My PA/Daily Intelligence/calendar-sync/SYNC-<date>-<time>.json
  <date> and <time> are the New York date and time at the end of the run, as YYYY-MM-DD and HHMMSS.
- text: only the JSON below, with this run's own values. No code marks, no other words.
Do not send expected_version or append_to_version. Never change or delete an earlier record.
If the answer is "exists", use the time one second later.

Example, for the path My PA/Daily Intelligence/calendar-sync/SYNC-2027-01-05-023412.json:
{"schema":"tbr-calendar-sync/1.0","started_at":"2027-01-05T07:30:05Z","finished_at":"2027-01-05T07:34:12Z","first_day":"2027-01-05","last_day":"2027-01-12","read":23,"added":2,"changed":1,"cancelled":0,"failed":0,"complete":true}

The values:
- started_at, finished_at: when this run began and ended, in UTC, with Z at the end. Take them from
  the clock; do not work them out yourself. 2:30 a.m. in New York is 07:30 UTC in winter and
  06:30 UTC in summer. Real times, never planned ones, and never those of the example.
- first_day, last_day: the first and the last day whose Outlook events this run read completely,
  as New York dates. If it read none: both are the New York date of the run, and complete is false.
- read: how many Outlook events it read for these days.
- added, changed, cancelled: how many meetings it saved in My PA in each way. 0 when none.
- failed: how many events it could not read, or could not save in My PA. 0 when none.
- complete: true only if every event of these days was read and every needed change was saved in
  My PA. In every other case, or when you are not sure: false.

Never put a title, a name, a place, an address or any other content of a meeting in the record.
Never write a record for a run that did not take place, and never guess a number.
If My PA refuses the record, or you cannot save it: report the refusal in your answer. Do not make
a folder, and never save the record at another place.
```

## 2. The wakes

| Stage | Starts | When |
| --- | --- | --- |
| `RESEARCH` | the six research tasks | `START.json` is there |
| `SYNTHESIS` | the synthesis | all six `<LANE>_FINAL_RECEIPT.json` are there, or 40 minutes after the cutoff and after the research message |
| `BRIEFING` | the notebook's producer | `SYNTHESIS_RECEIPT.json` is there |

Files in `DAYS/<day>/`, all create-only: `START.json`; `WAKES/<STAGE>.json` (the code, the cutoff,
lanes that are missing); `WAKES/<ROLE>.SENT-1.json`; `SENT-2` after a repeat. There is no table.

**One message for each task.** The six researchers and the synthesizer also work for Meetings, and
each task's mail filter waits for one subject (`prep-notebooks.md`, section 7b). So the day uses the same:

| Task | Subject |
| --- | --- |
| The six researchers | `MYPA-RESEARCH-DOCUMENTS`, `-CORRESPONDENCE`, `-MEETINGS`, `-CONTROLS`, `-KNOWLEDGE`, `-ENTITIES` |
| The synthesis | `MYPA-SYNTHESIS` |
| The notebook's producer | `MYPA-BRIEFING` |

A message holds its stage's code and nothing else. It grants nothing. One that certainly did not go out is
tried again every 5 minutes. One that may have gone out counts as sent (`result` in `SENT-1` says so). If
a task has not begun 10 minutes after its message, that task alone gets it once more, with the same
code. What becomes of one message holds up no other. The lanes' 40 minutes run from the first one that
went out.

The messages go out one after the other. A refused login stops them all until the password file is
another one: one wrong password is one wrong login. The list of refused logins is shared with the
preparation; on each day the start tries once more, so that a refusal in passing, met the evening
before, does not cost the morning.

While the exchange of `prep-notebooks.md` is on, each message counts there as one run of the hour. A
day without repeats is 8 runs, one with all of them 16. The researchers are free for Meetings again when
`SYNTHESIS_RECEIPT.json` is there, at the latest at 6:45.

## 3. What each task must do first

1. Read `DAYS/<today>/WAKES/<STAGE>.json` and compare its `code` with the one in the message. Equal: the
   message is for the daily briefing; go on here. No file, or another code: it is not. A researcher and the
   synthesizer then look for an open request for a Meeting (`prep-notebooks.md`, section 7b); the
   notebook's producer stops.
2. Create `DAYS/<today>/WAKES/<ROLE>.TAKEN.json` without replacing. It exists already: stop.
   `ROLE` is the lane's name, `SYNTHESIS` or `BRIEFING`.
3. Use `cutoff_at` from `START.json` wherever 2:45 a.m. stood. The kit's `qualify`, `plan`,
   `body` and `ready` take `--start START.json`; the worker refuses a READY or a private record
   with another cutoff. Evidence from that moment or later does not count.

A task that dies after step 2 is not started again by a message; the stage's time limit applies.

**A mailbox that is no longer in use** holds every day until 4:00, since its mail is not covered:
disable its ingest source.

## 3a. Who is told when there is no briefing

Page 1 can say what is missing only when there is a page 1. So these go into My PA's inbox of
notices, never by e-mail: the mail may be what fails. Each fact is told once for each day.

```text
python -m my_pa.bootstrap.prep_watch inbox
python -m my_pa.bootstrap.prep_watch acknowledge ID
```

| `kind` | Means |
| --- | --- |
| `daily_briefing_not_sent` | A message did not go out: `login_refused` (the password; nothing is tried until the file is another one), `server_unreachable` and so on |
| `daily_briefing_unconfirmed` | Nobody knows whether a message went out |
| `daily_briefing_too_late` | 5:15 a.m. came first: `not_started`, or `nobody_was_asked`. From 6:45 on, also when the worker was away all morning: `no_notebook`, with the stage that made nothing. For `BRIEFING`, the producer's own output names the code with which it refused |
| `daily_briefing_held` | A file of the day is not as it was written, or was taken away (`start_missing`) |
| `daily_briefing_run_failed` | The step itself failed |
| `daily_briefing_disabled` | The step did not start: `account_refused`, `workspace_misconfigured` |

Somebody has to look: the inbox tells nobody by itself. When the database is away, only the log has it.

## 4. Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `MY_PA_DAILY_START_ENABLED` | `false` | The step |
| `MY_PA_DAILY_START_FIRST_DAY` | unset | No earlier day is started; required when on |
| `MY_PA_DAILY_START_EARLIEST` | `03:00` | From when on the day may start (New York) |
| `MY_PA_DAILY_START_CALENDAR_ROOT` | `My PA/Daily Intelligence/calendar-sync` | Where each calendar sync leaves its record, in the notebooks' workspace |
| `MY_PA_DAILY_START_WITHOUT` | empty | `calendar`, `measures` or both, with a comma: the owner's choice what a day may be confirmed without (section 1) |
| `MY_PA_DAILY_START_LATEST` | `04:00` | When it starts in any case; at most `05:00` |
| `MY_PA_DAILY_START_ATTACHMENTS_ROOT` | `My PA/Daily Intelligence/communications/attachments` | One folder for each message with attachments, in the notebooks' workspace. Empty: not asked |
| `MY_PA_DAILY_START_RESEARCH_ROOT` | the briefing's `RESEARCH/DAYS` | Where the stages' results are |
| `MY_PA_REPORT_NOTEBOOKS_DAYS_ROOT` | the briefing's `DAYS` | Where START.json and the wakes are written |
| `MY_PA_PREP_WAKE_HOST`, `_PORT`, `_SENDER`, `_RECIPIENT`, `_USERNAME`, `_PASSWORD_FILE` | see `prep-notebooks.md` | The one mail account of both features; the preparation's own switch need not be on |

The plane logs `daily_start.run` when something happened: `started`, `offered`, `sent`,
`not_sent` with a closed reason, or `held`. Never an address or a code.

## 5. Before it is switched on

1. **When the sources come in**, measured on the production database for the nights of December 11
   to 31, 2026 (New York time, weekends included):
   - E-mail: each night's file reaches to 2:00 a.m. The poll at 3:00 has it in use at 3:01 to 3:08.
     The weekend's mail has no gap, so a Monday can be confirmed.
   - Project reports: the poll at 3:30 has them in use at 3:31 to 3:33. A normal night can so be
     confirmed at about 3:35, if My PA's other work is done by then.
   - Calendar: ChatLLM enters the meetings; at that time it left no record. Before the switch-on:
     make the folder of section 1a, put the text into the ChatLLM task, add a weekday run at
     2:30 a.m., and test one record:

     ```text
     python -m my_pa.bootstrap.daily_start calendar
     ```

     It judges the last record of the present New York day, at any hour, on any day, and also while
     `MY_PA_DAILY_START_WITHOUT=calendar` stands: `good`, or the reason. It writes and sends nothing.
     Only then take `calendar` out of that setting. Until then the notebook says that the calendar
     was not checked, and when the last new meeting was entered.
   - On December 22 nothing came in before 9:27. That would have been a start at 4:00.
   - A file that misses its slot waits for the next one: noon for the mail, the next night for the
     reports. Slots before 4:00 catch it: 3:15 and 3:45 for the mail, 3:45 for the
     reports, set at the switch-on.
2. The mail poll must have a slot right after the sync. With slots only at other hours no night
   can be confirmed (`MY_PA_COMMUNICATIONS_INGEST_POLL_AT`, `communications-ingestion.md`).
3. Run `python -m my_pa.bootstrap.daily_start check` in the worker's container between 3:00 and
   4:00 a.m. on some nights. It writes and sends nothing. Compare what it says with what arrived.
   The 10 minutes and the hour for an upload are assumptions until then. Look at `noted` as well: a
   queue that nobody works through, or an attachment folder at another place, shows only there.
4. Show in a live test that each of the eight messages starts its task, and no other
   (`prep_notebooks wake-test --role ROLE`). No such start has been proven yet.
5. Change the tasks from their times to the messages, on one day. Never both: a task started by
   its clock knows no code.

Known limits, to be closed later:

- The cutoff is taken after the look. What arrives during the look is before the cutoff and may not
  have been seen.
- Two processes, or a restart between the message and its record, can send two messages with one
  code. The tasks' `TAKEN` files catch it.
- A message can wait up to 5 minutes for the mail server, and so leave a little after the end.
- The end moves with `MY_PA_DAILY_START_LATEST`: 5:00 gives 7:45.
- A restart forgets the refused logins.
- Jobs that failed are not mentioned, only those that wait or run.
- After a restart the poll counts every file that is too large again, also an old one. The day after
  a deploy is then not confirmed while such a file lies in a watched folder: move it away.
- A refused file is cleared by a good one at the same path only. One under another name leaves it
  counted until the next operating day.
- If the sending thread ends just between two questions, a certain failure can be recorded as sent.
- A file that is too large counts until the next operating day, also when a smaller one replaced it.
- Handwriting that My PA has not fetched from the tablet's cloud yet cannot be seen as missing.
- For the owner's answers a question counts as shown in a day's notebook only when it was known
  before 2:45 a.m. One that came between 2:45 and the cutoff is asked once more.
