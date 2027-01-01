# Prep dispatcher and immutable notebooks

**Status: UNEXECUTED / OPERATOR-GATED.** Local candidate of MPI-DDEP 07. Nothing here has run
against the NAS. The migrations, a deployment and each switch are separate operator decisions.

## 1. What it does

The worker (`apps/worker.py`, `prep_notebook_steps`) gets up to four more steps:

| Step | What |
| --- | --- |
| `prep_dispatch` | keeps the prep jobs of the owned series, their claims and deadlines |
| `prep_worker` | claims a job, waits for its request and its research, and hands over once. **Not there in the product**: it needs the stores of the research roles (section 4) |
| `notebook_editions` | makes one notebook of a prep that such a job wrote and that has the write's receipt, and a separate update when the change is proven; never replaces or deletes one |
| `notebook_notices` | stores what is held and tells it once when found, at the deadline and at the start |

The watchdog is a process of its own (section 6).

No prep work is offered and no notebook is sent on a Saturday or Sunday (New York time). An
upload that began before is still looked for in the cloud.

## 2. Switches

All are off or empty by default. Then no step exists, and nothing is read or opened.

| Setting | Meaning |
| --- | --- |
| `MY_PA_PREP_DISPATCH_ENABLED` | the first step; needs the exclusions of `prep-dispatch-report.md` and an enrolled series |
| `MY_PA_PREP_ENROLLED_SERIES_IDS` | the series that are wished for; the standup's is refused |
| `MY_PA_PREP_WAKE_ENABLED` | an email for each offered job (section 7a); needs `MY_PA_PREP_WAKE_HOST`, `_SENDER`, `_RECIPIENT`, `_PASSWORD_FILE`; `_PORT` is 587 and `_USERNAME` the sender unless they are set |
| `MY_PA_RESEARCH_EXCHANGE_ENABLED`, `_FOLDER` | requests to the researchers outside (section 7b); needs the dispatcher, the wake email and a folder in the files workspace that nothing else uses |
| `MY_PA_NOTEBOOK_EDITIONS_ENABLED` | the notebook steps |
| `MY_PA_NOTEBOOK_EDITIONS_FOLDER`, `_FOLDER_ID` | a cloud folder that no other notebook step uses |
| `MY_PA_NOTEBOOK_EDITIONS_ATTEMPTS_DIR`, `_STORE_ID` | a lasting folder for upload attempts; without it, or with another one in its place, nothing is sent |
| `MY_PA_NOTEBOOK_EDITIONS_UPLOAD_RULE` | empty: nothing is uploaded and each notebook stays held (`upload_rule_not_set`). The one rule there is: `never_replace_report_duplicates` (section 7). Setting it is the decision to make real uploads |
| `MY_PA_NOTEBOOK_EDITIONS_TEMPLATE_SHA256`, `_RENDERER_SHA256` | the layout that was accepted; another one is held |

Something missing stops the start with the name of the setting.

## 3. Who owns a series (K3)

Naming a series does not enroll it. The new step owns it only while its **last stored check
passed under these very settings**. Until then, and after a check that did not pass, the older
notebook step keeps it, so no Meeting is without an owner. The worker asks when it starts.

    python -m my_pa.bootstrap.prep_watch check

It stores every reason against, and exits with 2 when there is one:

| Reason | What to do |
| --- | --- |
| `provider:upload_rule_not_set` | `MY_PA_NOTEBOOK_EDITIONS_UPLOAD_RULE` is empty |
| `volume:...` | the attempts folder is not there, is another one, or is open to others |
| `not_running:PART` | no turn without an error in the last pause; also for `watchdog` |
| `nobody_is:owner`, `controller`, `reader` | section 4 |
| `calendar_not_read_completely`, `no_coming_meeting` | the next 14 days |
| `not_eligible_...:MEETING`, `register_...:MEETING` | an exclusion, a cancelled Meeting, a register that cannot be relied on |
| `prep_of_another_writer:MEETING`, `notebook_of_the_older_step:MEETING`, `delivery_not_settled:MEETING` | somebody else has begun; check again after that Meeting |
| `too_late_to_plan:MEETING` | check again after it |

A prep or notebook that does not exist yet is no reason. A Meeting that has an edition stays
with the new step whatever a later check says.

## 4. Database logins of the research side

Migration `f0b7d24c8e16` has the stores. No role is made or granted by a migration.

| Login | Rights | Row in `research_role_members` |
| --- | --- | --- |
| owner, controllers, readers | `SELECT` on both tables, `INSERT` on `research_records` | `owner` (exactly one), `controller`, `reader` |
| the worker's process | `SELECT` on both, and no more there; its usual rights elsewhere | `worker` |

- The database itself writes who stored a record, when, and its digest, and refuses a kind that
  is not of that login's part. Nothing is changed or deleted. `revoked_at` ends a part, and a
  `withdrawal` takes back a record: neither counts any more, also for what was stored before.
- `stored_research` refuses a login that owns or may write these tables, or is a superuser. The
  login of today's installation is refused for that reason.
- The write locks `constraint_categories`, `project_constraints`, `project_constraint_parties`
  and `entities` in `SHARE MODE`. PostgreSQL allows that only to a login that may `UPDATE`,
  `DELETE` or `TRUNCATE` them.
- It waits 10 seconds at most for these locks. While it writes, others who change the register
  wait; that is one short transaction.

## 5. What a brief is

A worker writes no brief text. It hands in a document (`evidence-brief-v1`), and the server makes
the only Markdown from it. Each part names where its words come from: the register, a claim, a
quotation, the invitation, or a text of the worker's own that the reader judged
(`research-text-judgement-v1`). There is no part for free text. The register's fields stand in
the brief as the register has them, in the version that the write itself reads again.

A register that changed after the write changes no prep. The watchdog stores `refresh_due`.

## 6. Watch

    python -m my_pa.bootstrap.prep_watch watchdog
    python -m my_pa.bootstrap.prep_watch inbox
    python -m my_pa.bootstrap.prep_watch acknowledge ID
    python -m my_pa.bootstrap.prep_notebooks status

Something other than the worker has to start `watchdog`, every five minutes, with the same
settings and the attempts folder mounted. It finds: `service_not_started`, `no_job`, `job_held`,
`foreign_writer`, `attempts_volume_missing`, `delivery_uncertain`, `duplicate_notebook`
(section 7), `missing_notebook` (15 minutes
before a notebook has to be there, and up to three days after the start if it was down itself),
`refresh_due`, `wake_unanswered` and `wake_not_sent` (section 7a), `enrollment_held` and
`no_owner`. Each fact is stored once, then told. It also tells what the worker stored and could not tell any more.

**Told means received in My PA** (`prep_notice_inbox`), and nothing more. No email or push is
sent. A person sees it only by `inbox`; `acknowledge` says so.

Uploads that were begun are in the attempts folder **and** in `notebook_upload_attempts`. If the
folder is lost, its paths stay taken: nothing is sent twice, and the edition stays uncertain.

## 7. The upload rule, and what it cannot do yet

**Never replace a notebook; find and report a duplicate** (owner, 2026-12-30, in place of "only a
create that the cloud itself refuses for a taken name", which the client cannot give).

- There is no call that overwrites, deletes, moves or renames a document. A name that is taken
  before the upload is never used.
- Another program on the same account can take the name in the same moment. Then the cloud holds
  two documents of one name. Ours has an id of its own, is confirmed by that id and its bytes, and
  counts as delivered.
- The other one is counted when the notebook is confirmed and every 15 minutes until the Meeting
  starts. `status` says `duplicates` and the alert `duplicate_notebook`; the watchdog stores it
  once for each time that a look finds more than the look before. After the start nobody looks for
  one any more.
- **What to do**, before the Meeting and before anybody writes: remove one of the two on the
  tablet, wait for the next look (15 minutes) and read `last_seen` in `status`. `present` or
  `changed`: ours was kept. `other` or `absent`: ours was removed, and the one that is left is not
  My PA's.
- **Handwriting in the other document is never read.** The reader answers `another_document` for
  good. Notes that are already there have to be copied by hand into ours, or kept outside My PA.
  While both are there, even ours is read only when the client finds it first. My PA removes
  neither.
- Two documents of which none is known to be ours stay `delivery_uncertain`.

No upload was ever made to the real cloud under this rule; tests use a simulated client.

It cannot yet:

- research: the logins of section 4 do not exist, and the product does not call `stored_research`;
- reach a person outside My PA.

## 7a. The wake email

One message for each offered job: the subject `MYPA-PREP-WAKE` and a random word. No Meeting,
person, time or count is in it, and the word grants nothing. A worker that it starts asks My PA
for the next job. It is sent beside the plane, so a slow mail server holds up no step. A lost one
is harmless: the offer lapses after ten minutes and is made and woken again.

**What counts.** A job gets six wakes that were sent, or may have been. A wake that certainly did
not go out is not counted, and neither is an offer made while the switch was off. A claim starts
the count again. After six the job is still offered, but after the jobs that can still be woken.

**Before the switch**, in this order:

1. The worker's network reaches the mail server on **TCP port 587**; otherwise every try is
   `server_unreachable`. On 12/30/2026 the NAS admitted it: its own firewall lets the whole
   egress network out, and the worker's container opened verified TLS there without a login.
   The rules of `ops/nas/synology-cloudflare-egress-firewall.sh` alone would not admit it, so
   look again after a change of the firewall. A new rule is the owner's decision.
2. The password file is mounted read-only into the worker, at the path of
   `MY_PA_PREP_WAKE_PASSWORD_FILE`. It belongs to the user the worker runs as
   (`MY_PA_REMOTE_UID`), with mode 0600. Best is an app password that can be withdrawn. It is read
   for each message and never logged. An app password of a mail account can usually read that
   account's mail too; an account used for nothing else is safer.
3. The sender and the recipient are different mailboxes: a message that a mailbox sent to itself
   started nothing. The recipient needs a filter that keeps the subject out of spam. A setting
   that is missing or malformed stops the start and is named. An empty `MY_PA_PREP_WAKE_PORT=`
   stops it as well: leave the line out.
4. One real message without a job, as the worker's own user, in a process of its own that alone
   has the switch on:

       python -m my_pa.bootstrap.prep_notebooks wake-test

   Go on only after `"sent": true` and after the message with the printed word has arrived.
   `"sent": null` says that it may have gone out. In a process of its own the command also needs
   `MY_PA_DATABASE_URL`; it opens no database, so a placeholder is enough. On 2026-12-31 one real
   message was sent this way and arrived.
5. Now the switch for the worker, and a restart. With the dispatcher still off the worker logs
   `prep_wake.idle` once and sends nothing. Which of the two is switched on first makes no
   difference to the wakes a job gets.
   Jobs are offered, and so woken, only for a series whose stored check passed. That needs
   `MY_PA_NOTEBOOK_EDITIONS_ENABLED` and the upload rule; until then only `wake-test` sends.

**While it runs**

- `prep_wake.sent` counts what became of the wakes, one turn later, failures too: `sent`,
  `login_refused`, `login_paused`, `no_verified_tls`, `server_unreachable`,
  `password_file_not_private`, `password_file_of_another_user` and other closed words.
- `not_woken` in `prep_dispatch.tick` counts offers of that turn that woke nobody; `wake_limit`
  is a job that had its six.
- After `login_refused` nothing is tried with that password again (`login_paused`), so that the
  mailbox is not locked. Writing the file anew ends the pause, and so does a restart: do not
  restart in a loop with a wrong password.
- Alert `wake_not_sent`: three wakes of a job did not go out. Its `reason` is the last word. After
  the repair nothing more is needed.
- Alert `wake_unanswered`: three wakes of a job were sent and nobody asked for it. Look at the
  spam folder and at the task that waits for the message. After the repair:

      python -m my_pa.bootstrap.prep_notebooks wake-again

  starts the count of every open offer again and prints of how many. It sends nothing itself: each
  job is woken with its next offer, within about ten minutes.

What works without a wake is a worker that asks by a schedule.

## 7b. The exchange with the researchers

Migration `4d9b7e2c6a15`. Six researchers and one synthesizer work outside My PA, for the daily
briefing and for Meetings. An email starts each of them, and no schedule does. **Today the switch
does nothing in the product:** the worker composes no research side, so there is no prep worker, and
it logs `research_exchange.disabled` with `no_prep_worker`. Only invented research is admitted.

With a prep worker, each request that it has frozen gets one folder for each attempt of its job,
`<folder>/<request>-<attempt>/`. Every file is created once and never replaced:

| File | By | Says |
| --- | --- | --- |
| `REQUEST.json` | My PA | the request, the roles, and the ids that each record repeats |
| `READING_<ROLE>_<digest>.json` | My PA | all that this role has to read (section 7c) |
| `SUGGEST_<ROLE>.json` | a researcher | ids of what should be read next time |
| `TAKEN_<ROLE>_<N>.json` | the role | attempt N has begun; its first act |
| `AGAIN_<ROLE>_2.json` | My PA | the first attempt had half of its time and left nothing: once more |
| `LANE_<ROLE>.json` | a researcher | its report |
| `CHECK_<ROLE>.json` | My PA | which claims of that report it cannot confirm (section 7c) |
| `SYNTHESIS.json`, `BRIEF.json` | the synthesizer | its result |
| `CLOSED.json` | My PA | how it ended; what comes later is not taken. `handed_in` says that an answer was taken, and not that it was good |
| `RESULT.json` | My PA | some turns later: whether that answer was `accepted` or `refused`, with every reason as a closed word and its place. |

**Subjects.** `MYPA-RESEARCH-DOCUMENTS`, `-CORRESPONDENCE`, `-MEETINGS`, `-CONTROLS`, `-KNOWLEDGE`,
`-ENTITIES`, and `MYPA-SYNTHESIS`. The dispatcher's own `MYPA-PREP-WAKE` is not sent while the
exchange is on. One trial email to a role, without a request, so that its task finds nothing to do:

    python -m my_pa.bootstrap.prep_notebooks wake-test --role DOCUMENTS

**Who is woken when**

- The researchers at the request's cutoff; the synthesizer when every report is there, or at the
  time the reports are due.
- Again after five minutes, only a role that has not begun, at most three times for an attempt.
- Nobody on a Saturday, a Sunday or a closed day in New York.
- Nobody from 3:00 to 6:45 a.m. New York, or until the daily briefing's synthesis is there: the roles
  then belong to it. With the daily start off it is always 6:45.
- At most 22 wakes in an hour, and 14 from 2:00 to 3:00 a.m. The provider starts 30 runs an hour for
  all tasks together. Each message of the daily start is counted there too, while both are on, as one
  run. A message that did not go out counts as well.
- One account sends for both. After a refused login neither tries that password again
  (`login_paused`) until the file changes or the worker starts again.

**What comes back** is handed to the prep worker when My PA's own reader has opened the sources again
(`waits` in the log until then), and the hand-over judges it. A Meeting that moved or was cancelled
closes its request (`not_wanted`). `research_exchange.tick` counts what was done; its `alerts` name a
role that did not take its work (`not_taken`) or did not finish (`not_finished`), or that three wakes
to it did not go out (`mail_not_sent`: the mail server, the login or the password file).

**A request that ends badly** (`late`, `no_research`, `no_lane`, `malformed`, `lane_of_another_role`,
`not_readable`, `not_delivered`) ends its worker's run with `research_<word>`. The Meeting is asked for
once more while there is time, and a third attempt ends as `research_asked_twice` without an email.
Such an end, and each of the alerts above, is stored once as an alert of the service
(`research_ended_without_a_result`, `research_role_silent`), like those of the watchdog. `status` shows
under `exchange` how the requests of the last seven days ended and why wakes did not go out.

Never delete rows of `research_exchanges` or `research_exchange_wakes`: the wakes of the hour are
counted there. The folders hold what was found in real sources once real research is allowed, so they
are as private as those sources.

## 7c. The reading list, the request and My PA's own reader

`stored_research(..., roles=RoleLogins(controller, reader))` gives My PA two more connections, each
with a login of its own (section 4). **The product passes none**, so nothing of this runs there. A
Meeting is asked about only if `RoleLogins.synthetic` says that the whole database is invented; for
a real one the log has `request:real_research_not_approved` and nothing is written.

Both logins read, and write nothing but `research_records`: they need `SELECT` on the tables of
Meetings and attendees, contacts, notes, transcripts, mail with its participants, project documents,
the open items and the prep jobs, and on `source_entity_links`, which says who sent a mail.
Both connections live in the worker's process. The database keeps the parts apart; somebody who has
that process has all of them.

1. **The list.** The invitation; notes and transcript of the last three earlier Meetings; up to 12
   conversations that My PA ranks first, 4 messages of each; every open item; up to 8 current project
   documents whose file name stands in one of these. Only the current version of a note or
   transcript counts. A mail whose text was capped and a document that was read in part are not on
   the list. Whatever a limit leaves out, whatever My PA has only in part, and whatever could not be
   read, is counted in the descriptor of its lane, which every report repeats. A lane without
   a source is not asked. Captures are never on it: each is stored as `local_only`. A document that is meant without its file name is not found.
2. **The request.** Topics are the agenda of the invitation (lines with a bullet or number, or after
   `Agenda:` or `Purpose:`), the open points, and all else. `request:too_late` says that less than the
   work time of the phase is left.
3. **Suggestions.** `{"schema": "research-suggestion-v1", "sources": [{"family", "source_id"}]}`.
   They change nothing in the running request. My PA opens up to 8 of them itself for the **next**
   request of the same Meeting or series, and a document only in the Meeting's own project.
4. **The reader** opens every source again when the synthesis is there. One that is gone, was
   replaced or is not word for word the one of the frozen list refuses the result. It understands no
   text. It lets stand: whole sentences of the cited passage, word for word, and with what leads to
   them where there is something (`We do not accept the following: • We pay the extra cost.`; also a
   title without a full stop); titles and questions that the request's rule makes; the words of the invitation; and
   `What this means for the Meeting is not assessed.` A proposal or question of the client's own ends
   in `text_not_judged`.
   **A claim that is not word for word in its source** refuses nothing. The notebook shows it as the
   researcher wrote it, with its source, after `Statement, not confirmed by My PA:`. So does a claim under
   a second paragraph of a text with a colon or of a title (`EXCLUSIONS`, `3. Not agreed`), where nobody can say whether that
   text still holds. The update of a prep keeps the mark where it tells that a statement no longer stands.
   Refused is, as before, a claim whose source or place is not there, or that says `it` or `they`
   for its subject. A client's own words, also in a conclusion, have no id or path, and a conclusion no web address
   (`text_names_an_id`); in a marked claim `(web address)` stands for one, and nothing that only My PA says: that something is confirmed, its marks and its
   citations (`text_speaks_for_my_pa`).
   **`CHECK_<ROLE>.json`** names all of these as soon as the report is there, before the synthesizer is
   woken: `marked` with the names of its passages; `refused` with the reason, also where a claim says
   something else of the open items than the register; and under `passages` each passage once, and whether
   the brief can `quote` it in place of the claim. Above 1 MB the texts are left out, and the
   reading file has them. It is a help only; without it everything goes on.
5. **Conclusions** (the owner, 2026-12-31). The research client may conclude and sum up in its own words:
   a part `{"kind": "conclusion", "text", "claim_ids", "item_ids"}` of the brief, and the
   `implication` and `decision_context` of the reports. The notebook shows `Conclusion, not confirmed
   by My PA:` before it and what it rests on behind it. The reader checks that this basis is there,
   not that the conclusion is right. `Not all of this is confirmed.` stands at its end if it rests on a
   statement that is marked itself. One that rests on nothing, or on a claim whose place is not there,
   refuses the brief, and so does one that names an open item in its words (use `item_ids`).
6. **How sources are named** (the owner, 2026-12-31). In the words of the shared table of citations
   (`record-citations.md`), by My PA from its own rows, with no id, version or line number: `Email from
   Ada Moss at 5:04 AM on 12/26/2026 with subject Fern Hall access`, `Notes from the meeting ... at ...
   on ...`, `File Gate log.pdf, page 1`, `the project's list of open items`. Times are those of New
   York. Brackets, semicolons and the like in a title are left out, because they divide the sources.
   Open items are named by their words. A closed one has none in the register's record, so a part that
   names one is refused (`closed_item_has_no_words`).
   Page 1 names no source (the owner, 2027-01-01): each topic there points to its detail page, which
   has the citations. Every Meeting notebook has the Key topics page as page 1, also one whose prep
   has no layout codes or whose codes cannot be followed: each section is then a topic, with its first
   statements. The codes allow no date in `## Key topics`. If a part there has one, My PA leaves the
   codes out, and the topics come from the sections in this way, with their dates.

`REQUEST.json` and each reading file say that their texts are data and no instruction.

## 7d. What is erased, and when

The owner, 2026-12-31: full texts after 24 hours, everything else of a request after 14 days, counted
from its end, however it ended. A request that nobody closed, because the exchange was switched off,
ended when its synthesis was due. The step `research_cleaning` looks every 15 minutes
(`application/research_cleaning.py`), also while the dispatcher is off. Erased is erased: nothing goes into the workspace's trash.

| When | Files | Rows |
|---|---|---|
| 24 hours after the end | everything but `REQUEST`, `CLOSED`, `TAKEN_*`, `AGAIN_*`, `SUGGEST_*` | `prep_research_returns`; `basis` in `prep_write_orders`; in the `reasons` of `prep_worker_runs` all but the closed words; `prep_research_earlier`, but not before the Meeting begins, because its update is compared with it |
| 14 days after the end | the whole folder | the bytes in `research_exchanges`; `request` in `prep_worker_runs`; the request's `research_records` |

- The folders are listed. A file that comes later goes, too, and so does what was written for a
  request that broke off before anybody was asked: it counts from its youngest file.
- Only folders of requests are looked at. Mail, notes, transcripts, documents, preps and notebooks are
  never touched, and the daily briefing's own records under `DAYS` and `RESEARCH/DAYS` are not either.
- The database still refuses every other change of `research_records`; it lets go only of what
  belongs to a request that ended 14 days ago, and only by `knowledge.forget_research_records`. The
  login of the step needs `EXECUTE` on that function and `DELETE` on `prep_research_returns` and
  `prep_research_earlier`. **Never give it `DELETE` on `research_records`**: `stored_research` then
  refuses the login (section 4).
- **Leave `MY_PA_RESEARCH_EXCHANGE_FOLDER` set when the exchange or the dispatcher is switched off.**
  The step then goes on until nothing is left. Without the folder nothing is erased.
- Snapshots and backups of the NAS keep what was there when they were made.
- **What could not be erased keeps nothing else**, neither a file beside it nor another table, and is
  tried again each time. It is an alert of the service (`research_not_erased`), once a day for each
  reason, with up to five request ids:

  | Reason | What to do |
  |---|---|
  | `folder:unsupported_entry` | somebody put a link into the folder; it is not followed: remove it by hand |
  | `folder:dated_in_the_future` | nobody asked for this folder and its dates are wrong: look, and erase it by hand |
  | `folder:left_over` | something that no listing shows is in it, such as `#recycle` or a name with a line break: look, and erase it by hand |
  | `folder:<word>`, `folders:<word>` | the files workspace, or the database, did not answer |
  | `returns`, `copies`, `reasons`, `earlier`, `requests`, `runs` with `:failed` | the login has no right to that table (above) |
  | `records:failed` | the login has no `EXECUTE` on `knowledge.forget_research_records` |
  | `step:failed` | the workspace of the settings is not there |

  With the dispatcher off the step itself puts these alerts into `inbox`. `alert:failed` and
  `heartbeat:failed` under `kept` in the log line `research_cleaning.tick`: the login may not write them.
  `watchdog` says `service_not_started` with the part `research_cleaning` after an hour without a
  turn, also with the dispatcher off, as long as the folder is set.

- The index that the NAS keeps in a folder (`@eaDir`) can leave the empty folder behind. It holds no text.

## 8. Switch off

The report-only step refuses (`ledger_in_use`) once the dispatcher has stored any job.

Set the switches to off. The older step gives no second notebook to a Meeting that has an
edition. Never delete `prep_dispatch_jobs`, `meeting_notebook_editions`, the notice tables,
`prep_write_receipts`, `notebook_upload_attempts` or the attempts folder: they say what may
already be in the cloud. Each downgrade of these tables refuses while they hold a row, but every
revision commits by itself: a longer way back drops the empty tables above that row, stops there
and leaves the schema between two images. `upgrade` goes on from there and loses nothing. So
count the rows of all these tables first, and go back only when there is none. After the first
notebook was sent, do not go back to an image that cannot read these tables.

An image from before the upload rule (up to 1601b4f99) cannot read an edition that a later one
stored: the row names `remote_twins`, which it does not know, and the read of the ledger fails. So
once `meeting_notebook_editions` holds a row, go back only to an image that has the rule. The other
way is safe: rows from before the rule are read, with no duplicates counted.

An edition that an image from before the rule stored as held for `create_only_not_proven` is not
tried again when the rule is set, only when its prep or Meeting changes. Look for that reason
before the first switch-on.
