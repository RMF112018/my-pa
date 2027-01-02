# Prep dispatcher and immutable notebooks

**Status: UNEXECUTED / OPERATOR-GATED.** Local candidate of MPI-DDEP 07. Nothing here has run
against the NAS. The migrations, a deployment and each switch are separate operator decisions.

## 1. What it does

The worker (`apps/worker.py`, `prep_notebook_steps`) gets up to four more steps:

| Step | What |
| --- | --- |
| `prep_dispatch` | keeps the prep jobs of the owned series, their claims and deadlines |
| `prep_worker` | claims a job, waits for its request and its research, and hands over once. Only there with the logins of section 4 |
| `notebook_editions` | makes one notebook of a prep that such a job wrote and that has the write's receipt, and a separate update when the change is proven; never replaces or deletes one |
| `notebook_notices` | stores what is held and tells it once when found, at the deadline and at the start |

The watchdog is a process of its own (section 6).

No prep work is offered and no notebook is sent on a Saturday or Sunday (New York time), but for the
work of Sunday evenings (section 2a). An
upload that began before is still looked for in the cloud.

## 2. Switches

All are off or empty by default. Then no step exists, and nothing is read or opened.

| Setting | Meaning |
| --- | --- |
| `MY_PA_PREP_DISPATCH_ENABLED` | the first step; needs the exclusions of `prep-dispatch-report.md` and an enrolled series |
| `MY_PA_PREP_ENROLLED_SERIES_IDS` | the series that are wished for, or `all`: every series with a coming Meeting that the exclusions do not leave out, later ones too. The standup is one of them (section 3) |
| `MY_PA_PREP_RESEARCH_LOGINS_DIR` | the private folder with the passwords of the separate database logins (section 4); empty: nobody is asked for research about a Meeting |
| `MY_PA_PREP_WAKE_ENABLED` | an email for each offered job (section 7a); needs `MY_PA_PREP_WAKE_HOST`, `_SENDER`, `_RECIPIENT`, `_PASSWORD_FILE`; `_PORT` is 587 and `_USERNAME` the sender unless they are set |
| `MY_PA_RESEARCH_EXCHANGE_ENABLED`, `_FOLDER` | requests to the researchers outside (section 7b); needs the dispatcher, the wake email and a folder in the files workspace that nothing else uses |
| `MY_PA_NOTEBOOK_EDITIONS_ENABLED` | the notebook steps |
| `MY_PA_NOTEBOOK_EDITIONS_FOLDER`, `_FOLDER_ID` | a cloud folder that no other notebook step uses |
| `MY_PA_NOTEBOOK_EDITIONS_ATTEMPTS_DIR`, `_STORE_ID` | a lasting folder for upload attempts; without it, or with another one in its place, nothing is sent |
| `MY_PA_NOTEBOOK_EDITIONS_UPLOAD_RULE` | empty: nothing is uploaded and each notebook stays held (`upload_rule_not_set`). The one rule there is: `never_replace_report_duplicates` (section 7). Setting it is the decision to make real uploads |
| `MY_PA_NOTEBOOK_EDITIONS_TEMPLATE_SHA256`, `_RENDERER_SHA256` | the layout that was accepted; another one is held |

Something missing stops the start with the name of the setting.

## 2a. When the work begins

A first prep is due 3 hours before the start, its notebook 2 hours before, and its work begins 4 hours
15 minutes before. For a Meeting before 11:00 a.m. New York that would be in the hours of the daily
briefing. So (the owner, 2027-01-02) its work begins at **10:00 p.m. on the evening before**, for a
Monday on the Sunday. That evening is the one exception to the quiet weekend: it is for preps only, and
no notebook is sent then. Before a closed Monday it stays quiet, and the work for the Tuesday begins
on the last business day. What is not done by midnight goes on after it. Between 1:45 and 6:30 a.m. nothing new is offered while the briefing needs its
researchers (section 7b), also for a Meeting that is first seen then: it loses no attempt, and starts at
6:30. If that is too late for its deadline, nobody is asked, the job takes no slot
from another Meeting, and the watchdog says `initial_prep_missed` as soon as an hour of work does not
fit any more. The forecast of the report-only step does not know these hours and can name an earlier
start.

The update of a Monday Meeting that starts soon after midnight may also run on the Sunday evening.

Nothing is due earlier, and a request still gives the researchers 45 minutes. What came in the
night is brought by the update, whose work begins 80 minutes before the start. A delivered notebook
of the standup gets no update (section 3), so there the night is only in the prep in My PA. The
watchdog looks at such a Meeting from that evening on, and says `no_job` then and not in the morning.

`request:meeting_not_read` in the log: the Meeting was changed in that moment, and the next turn tries
again. If it stays, its invitation cannot be read in full, and nobody is asked.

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
| `real_research_not_approved` | the logins are set up, and the owner's approval is not there or was withdrawn (section 4a) |
| `calendar_not_read_completely`, `no_coming_meeting` | the next 14 days |
| `not_eligible_...:MEETING`, `register_...:MEETING` | an exclusion, a cancelled Meeting, a register that cannot be relied on |
| `prep_of_another_writer:MEETING`, `notebook_of_the_older_step:MEETING`, `delivery_not_settled:MEETING` | somebody else has begun; check again after that Meeting |
| `too_late_to_plan:MEETING` | check again after it |

`all` needs `MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID`: the step must know which series gets one
notebook only. With `all`, nobody has to run `check` for a new series: the watchdog checks each one that is not
owned in every turn, and it is owned from the first check that passes. A named series still waits for `check`.

A cancelled Meeting, one on a weekend, an all-day one and one that an exclusion leaves out do not
hold their series while another Meeting of it is prepared. To leave out a series, put it into
`series_ids` of the exclusions; one Meeting, into `on_dates`. That leaves out the prep and its research, not the notebook: like every
Meeting without a prep, it gets its plain notebook shortly before the start.

**The standup** (`MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID`) gets its prep and its notebook like
every series. While `MY_PA_MEETING_NOTEBOOKS_KEEP_STANDUP` is on, a notebook of it that was
delivered, or may have been, is never followed by a second one or an update, whatever changes. A later
prep is then in My PA only.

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
  login of today's installation is refused for that reason, so the preparation has logins of its own.
- The write locks `constraint_categories`, `project_constraints`, `project_constraint_parties`
  and `entities` in `SHARE MODE`. PostgreSQL allows that only to a login that may `UPDATE`,
  `DELETE` or `TRUNCATE` them.
- It waits 10 seconds at most for these locks. While it writes, others who change the register
  wait; that is one short transaction.

### Set up the logins

Each step on a real installation needs the owner's yes. Nothing here runs by itself.

1. `python -m my_pa.bootstrap.prep_logins roles` **prints** the statements for the four logins
   `my_pa_prep_owner`, `_controller`, `_reader` and `_worker`, their rights and their parts, as one transaction.
   Read them, and run them as the login that owns the schema. They can be run twice. Each login gets the
   tables that `prep_roles.RIGHTS` names and no others, and what it had beside them is taken back.
2. Set a password for each by hand (`\password`): four different ones of 32 or more characters.
3. Put those of `worker`, `controller` and `reader` into files of these names in the folder of
   `MY_PA_PREP_RESEARCH_LOGINS_DIR`: folder `700`, files `600`, of the user that the worker
   process runs as. **The owner's password never goes there**: with a file in it that has
   `owner` in its name, or any other file, such as an editor's copy, none of the logins is used.
4. `python -m my_pa.bootstrap.prep_logins ready` says what is missing and changes nothing. Exit 0:
   the logins are right and the approval stands.

The `cycles` plane composes the research side from that folder when it starts. One fault, and it
logs `prep_research.disabled` with the reasons and asks nobody for research; the rest of the
plane runs on. Reasons: `folder_unusable`, `folder_not_private`,
`another_file_in_the_folder`, `owner_password_in_reach`, `password_file_unusable:PART`,
`password_file_not_private:PART`, `one_password_for_two_logins`, `database_refused`,
`login_is_no_PART`, `rights_missing:PART` (run the statements again), and those of a login that may
too much, such as `controller_may_change_the_parts_or_records`, `reader_owns_a_guard_of_the_records` or
`login_may_create_in_the_schema`. Not looked for: a foreign `SECURITY DEFINER` function that changes the
parts, `pg_execute_server_program`, and `REFERENCES`. Each needs a wrong grant that is made on purpose.
Rights that come through `PUBLIC` or another role are reported, and running the statements again does
not take them away.

A table of a later migration is closed to these logins. If a step needs it, it is named in
`prep_roles.RIGHTS` with that change, and the statements are run again after the install. Until then
`rights_missing:PART` keeps the research off.

## 4a. The approval of real research

Research about a real Meeting needs one record that only the owner's login can store
(`application/real_research.py`). It covers every series, later ones too, and has no end date.
A deployer stores it once, after the owner's yes, and types the password of `my_pa_prep_owner`:

    python -m my_pa.bootstrap.prep_logins approve --yes
    python -m my_pa.bootstrap.prep_logins withdraw --yes

- No setting stands for it. It is read again before the request is written, when the exchange asks or
  wakes somebody, at the hand-in, at the hand-over, and inside the transaction that writes the prep.
  A withdrawal that is stored in the same moment as that write can come too late for this one prep.
- `withdraw` ends it at once for all. Nobody is woken any more, open requests are closed
  (`not_wanted`), runs end with `research_not_approved`, no prep is written, and the new step owns
  no series. A prep that was written before stays, and a Meeting that was begun stays with the new
  step. An older approval does not come back; a new `approve` does.
- The cleaning (section 7d) removes neither an approval nor a withdrawal.
- A record that calls itself invented (`synthetic: true`) is refused on a real installation.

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

- research: the logins of section 4 are not made by an install, and without them nobody researches;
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
briefing and for Meetings. An email starts each of them, and no schedule does. Without the
logins of section 4 the switch does nothing: the worker composes no research side, so there is no prep
worker, and it logs `research_exchange.disabled` with `no_prep_worker`. A real Meeting needs the approval (section 4a).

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
- Nobody on a Saturday, a Sunday before 10:00 p.m. or a closed day in New York.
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
with a login of its own (section 4). The product does so only
with `MY_PA_PREP_RESEARCH_LOGINS_DIR`. A real Meeting is asked about only while the owner's approval
stands (section 4a); without it the log has `request:real_research_not_approved` and nothing is
written. `RoleLogins.synthetic` says that a whole database is invented; only tests pass it.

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
