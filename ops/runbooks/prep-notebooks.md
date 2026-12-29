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

## 2. Switches

All are off or empty by default. Then no step exists, and nothing is read or opened.

| Setting | Meaning |
| --- | --- |
| `MY_PA_PREP_DISPATCH_ENABLED` | the first step; needs the exclusions of `prep-dispatch-report.md` and an enrolled series |
| `MY_PA_PREP_ENROLLED_SERIES_IDS` | the series that are wished for; the standup's is refused |
| `MY_PA_NOTEBOOK_EDITIONS_ENABLED` | the notebook steps |
| `MY_PA_NOTEBOOK_EDITIONS_FOLDER`, `_FOLDER_ID` | a cloud folder that no other notebook step uses |
| `MY_PA_NOTEBOOK_EDITIONS_ATTEMPTS_DIR`, `_STORE_ID` | a lasting folder for upload attempts; without it, or with another one in its place, nothing is sent |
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
| `provider:create_only_not_proven` | the vendor question is open; **today no check can pass** |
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
`foreign_writer`, `attempts_volume_missing`, `delivery_uncertain`, `missing_notebook` (15 minutes
before a notebook has to be there, and up to three days after the start if it was down itself),
`refresh_due`, `enrollment_held` and `no_owner`. Each fact is
stored once, then told. It also tells what the worker stored and could not tell any more.

**Told means received in My PA** (`prep_notice_inbox`), and nothing more. No email or push is
sent. A person sees it only by `inbox`; `acknowledge` says so.

Uploads that were begun are in the attempts folder **and** in `notebook_upload_attempts`. If the
folder is lost, its paths stay taken: nothing is sent twice, and the edition stays uncertain.

## 7. What it cannot do yet

- send a notebook: the cloud's create is not proven (`create_only_not_proven`);
- research: the logins of section 4 do not exist, and the product does not call `stored_research`;
- wake anybody, or reach a person outside My PA.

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
