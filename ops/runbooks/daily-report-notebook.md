# The daily report notebook to the reMarkable (SCI-EB, delivery contract R06)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run: no migration, no release, no
real cloud call, no schedule change. The step is off by default.

## 1. What it is

On each operating day one report, "TBR Daily Executive Briefing", goes as one enriched
notebook to one reMarkable folder. It replaces the e-mail with two PDFs. Nothing in this
path can send mail.

| Who | What |
| --- | --- |
| Synthesis (scheduled task) | writes the day's accountability document (`tbr-daily-accountability/1.0`): obligations, candidate inventory, threads, answers to notes, 13 Pulse measures, detail sections |
| Producer (scheduled task) | runs the kit (section 4): `plan` makes the next action register and the projection, `body` the report, `ready` the manifest and `READY.json` |
| `cycles` plane, step `report_notebooks` | admits, draws, uploads, reads back, writes `DELIVERY.json` |

The step admits a day only when every one of these holds; anything else is a **hold** with a
closed reason, and nothing is sent:

* `READY.json` is `schema_version` `1.5`, `delivery_contract_revision` `R06`, of that day, and
  published between 02:45 and 05:30 New York time. When My PA started
  the day itself, the cutoff in its `START.json` and 06:45 stand for these two times, here and
  below (`daily-briefing-start.md`). Contract R05 is refused.
* The manifest has the exact digest READY names, accounts for all six research lanes, places
  every item, and states a limitation where a lane or the correspondence is not complete.
* A day with a limitation names its private file, `DAILY_LIMITED_QUALIFICATION.json`
  (`daily-briefing-qualification.md`), and that file says the same day, run, lanes and
  limitations. Only then may a lane be `ABSENT`: a missing lane no longer stops the notebook.
* The report is read by its **report ID and version ID**, never "the latest". Title, type,
  date and digests match, and no newer version exists.
* The body, composed again from the projection, is the published body letter for letter.
* The notebook drawn here has the layout digest and page count of the producer's preflight.
* The cloud folder exists once, with the configured document ID.

There is no fallback: no plain layout, no dropped chart, no other folder, no e-mail.

### The opening

The notebook opens with one or two pages: **My day** (what the owner must do, and whom the
owner owes a response) and **Team and issues requiring intervention** (what each named
person owes, issues, waiting and what to verify). There is no cover and no index before them.
Page 1 is always the owner's own; a quiet day needs only that page.

| Tier | Meaning | Place |
| --- | --- | --- |
| P0 | needs a decision or a check now, with the evidence for "now" | opening, never grouped |
| P1 | overdue, due today, or "Act today (recommended)" with its reason | opening; past two pages, grouped with exact counts and numbers |
| P2 | due within 3 working days | detail and register |
| P3 | everything else | register |

Each action has one printed number for the whole edition and one home. What is grouped
stands row by row in **Today's additional actions**, directly after the opening. If even
the P0 rows do not fit, `plan` refuses with `opening_does_not_fit`; text is never made
smaller and nothing is left out.

## 2. What it never does

* Replace, move or delete a cloud document. The upload has no `--force`. A document of the
  same name that is not byte for byte ours is held, ink or no ink.
* Make a folder.
* Send a day before `MY_PA_REPORT_NOTEBOOKS_FIRST_DAY`, a past day, or after 05:30 (06:45 on a day with `START.json`).
* Change a delivered notebook. If the report is revised later, `status` says so.

rmapi has no atomic create-only upload. Between "the name is free" and the upload another
writer could make the same name, and the cloud would then hold two documents. The ledger
makes that impossible for our own workers, not for another program on the same account.

## 3. Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `MY_PA_REPORT_NOTEBOOKS_ENABLED` | `false` | The switch. |
| `MY_PA_REPORT_NOTEBOOKS_FIRST_DAY` | none | The first operating day of this contract. Required. |
| `MY_PA_REPORT_NOTEBOOKS_REMOTE_FOLDER` | empty | The cloud path of "TBR Daily Notes". Required. |
| `MY_PA_REPORT_NOTEBOOKS_REMOTE_FOLDER_ID` | empty | That folder's document ID. Required. |
| `MY_PA_REPORT_NOTEBOOKS_DAYS_ROOT` | the briefing's `DAYS` folder | Workspace-relative. |

Reading the handwriting on it is another switch, `MY_PA_REPORT_NOTEBOOK_READS_ENABLED`
(`meeting-notebook-reads.md` section 10), also `false` by default.

A handwritten hold that also holds a word such as "approved", "released" or "ok" is taken as a hold
only in a few plain wordings; any other is asked about in the next notebook, and nothing is lost.
Some that are clear to a reader are asked about too: a name of two words ("Dana Cole to have it
released"), a day such as "next week", or a thing that is not a paper ("no approved steel").

It uses the rmapi credential, workspace, fonts, tick budget and call timeout of
`meeting-notebooks.md`, and `MY_PA_REPORT_CONTENT_ROOT` for a report above the inline limit.
A bad value refuses the process at startup; missing fonts or a misconfigured workspace
disable only this step (`report_notebooks.disabled`).

Read the folder's path and ID in the cycle-scheduler container. Both are reads:

```text
docker exec -it <cycle-scheduler-container> sh -c 'RMAPI_CONFIG=/run/my-pa/rmapi/rmapi.conf rmapi -ni find / "TBR Daily Notes"'
docker exec -it <cycle-scheduler-container> sh -c 'RMAPI_CONFIG=/run/my-pa/rmapi/rmapi.conf rmapi -ni stat "/PATH/TBR Daily Notes"'
```

Zero or more than one folder of that name: stop, and settle it on the tablet first.

## 4. The producer's kit

```text
python scripts/build_daily_brief_kit.py --out kit.zip --fonts FONT_DIR --revision COMMIT
```

Each morning, in this order:

```text
python daily_brief_producer.py qualify DAY --case CASE.json --files FILES --out DIR
python daily_brief_producer.py plan DAY --accountability SYNTHESIS.json --register PRIOR_REGISTER.json --ledger PRIOR_LEDGER.json --feedback FILE --case CASE.json --files FILES --out DIR
python daily_brief_producer.py body DAY --projection DIR/PROJECTION.json --plan DIR/PLAN.json --case CASE.json --files FILES --out DIR
python daily_brief_producer.py ready DAY --facts FACTS.json --preflight DIR/PREFLIGHT.json --qa QA.json --root DAYS/DAY --out DIR
```

`qualify` decides whether the day is whole, limited or blocked; on exit 1 there is no
notebook. `plan` puts its limitations first on page 1 and in full under "Coverage and
qualifications". `plan` and `body` each decide again from the same files. `plan` refuses an action
or finding of the synthesis that the decision does not hold, or holds otherwise (title, lane,
owner, what is owed, date, kind, closed or open), and an earlier register that is not the case's.
`body` refuses a projection that is not the one `plan` wrote, and a page that shows an item without a decision, a measure with another value or day, "Not
complete" on a day decided as whole, or that lacks a limitation. In `FACTS.json`
a lane that gave nothing usable is `{"status": "ABSENT", "receipt": null}`, and `qualification`
is the published private file (`path`, `bytes`, `sha256`), or `null` on a whole day. `commits`
and `--qa` are in `daily-briefing-qualification.md`, section 2.

`--register` is the data of the action register's **current** version; `REGISTER.json` is
saved with My PA's own update from exactly that version, so a register changed in between is
a conflict and not overwritten. Give `--feedback` once for **every** `feedback-*.json` under
`My PA/Notebooks/Annotated/*/TBR Daily Executive Briefing*/`, of all days: a note already used is known
by its key and does nothing twice. The accountability document must answer each new note
(`confirms`, `contradicts` or `no_evidence`); an unanswered one refuses the day.

**The first day's previous register.** The action list of the pipeline before R06 has another
form, and the day would be refused with `prior_register_not_verified`. Once, before the first day:

```
python daily_brief_producer.py carry-over DAY --earlier LIST.json --projects PROJECTS.json --owner NAME --out DIR
```

`LIST.json` is the data of the list's **current** version, `PROJECTS.json` the name of each project id
in it, `NAME` the owner as the list writes it. It stops at the first action that it cannot carry
over, and names it. `REGISTER.json` is then the first day's `--register` and the file that the case
pins under `prior`; `CARRY_OVER.json` says what each action lacked, and from which number new ids go
on. The case's `heads` still name the list's own version, and the first `reports.update` replaces
exactly that one. My PA keeps the list as an earlier version: going back to the old tasks also means
saving that version again. Do it again if the list changes before the first day.

Nothing is guessed: an action whose owner the list does not call exactly `verified` stands under "To verify"; no
date counts as promised, so nothing is overdue by it, and page 1 counts the owner's own ones with a past or
unreadable date as "date not confirmed"; and one that is closed without a proof (or with words that say there is none), or superseded without
naming its replacement in the same list outright (`by`, `superseded_by`, `replaced_by`, or the words "replaced by" and its id), is open again as unclear. `not_stated` in `CARRY_OVER.json` also
names whatever was shortened or had no words, and `not_carried` the fields that only the old list keeps. The day's research replaces each entry as it checks it.

`--ledger` is the candidate ledger of the day before. Leave it out only on the first day.
`plan` compares the two, so that no candidate goes missing unseen; a day made on an earlier
ledger that `plan` was not given, or was given another one, is delivered as "Not complete".
So is a day whose ledger was begun afresh although the register already holds something. With
an empty register nobody can tell the first day from a later one: the page then says "Not
complete" and that the list of items begins with this day. Expect that on the first day; on a
later one `--ledger` was left out, or the day before had no candidate at all. The case must
state every such gap too, as a part of a lane that is not complete; otherwise `body` answers
`gap_not_in_the_case`.
So is a day with a lane not read to its end, with candidates not settled, or with a candidate
used although nobody knows when it arrived; each is named on the page. The page also names
the candidates read again because nobody knows which of their two versions is the newer.
A ledger of schema 1.0 is refused (`another_ledger`): begin again without `--ledger`.

The zip is reproducible and holds only the composer, gate, layout, renderer, two fonts and
`daily_brief_producer.py`. **Build it from the commit that is deployed**: another composer or
layout is held as `another_renderer` or `not_the_preflight`. The producer's sandbox needs
Python 3.12, `reportlab` and `pypdfium2`; that must be shown on a trial before activation.

## 5. Migration

`5f0c8d2b7a61` (down `8b3d5f1e9c27`) creates `knowledge.report_notebook_deliveries`, one row
per operating day. Its downgrade refuses while a row exists.

`c7e2a94d1f36` lets a notebook read belong to a delivered day (`meeting-notebook-reads.md`
section 10). Its parent and identifier are provisional until integration.

## 6. Operator CLI

```text
docker exec -it <cycle-scheduler-container> python -m my_pa.bootstrap.report_notebooks preview YYYY-MM-DD --out /run/my-pa-notebooks/n.pdf
docker exec -it <cycle-scheduler-container> python -m my_pa.bootstrap.report_notebooks status
```

`preview` admits and draws a day exactly as the step would, into a new local file: no ledger
row, no workspace file, no cloud call. `status` lists the newest days. No command sends one.

## 7. Activation order

Each step is the operator's, after the owner has seen a real notebook PDF.

1. Deploy the image and apply `5f0c8d2b7a61`, switch off.
2. Disable the external two-PDF e-mail sender. **Confirm in its own scheduler that it is
   off** before going on. It takes only contract R05 and this step only R06, so no READY can
   serve both, but a day must not have two producers either.
3. Point synthesis and producer at contract R06 from the first day, the same one as
   `MY_PA_REPORT_NOTEBOOKS_FIRST_DAY`.
4. Set the folder path and ID, add the overlay
   (`compose.report-notebooks.remote.example.yml`) after the notebooks overlay, switch on.
5. On the first day: `preview`, then watch `report_notebooks.run`, then `status`, then the
   tablet. The cloud readback proves the upload, not that the tablet has synchronized.

## 8. A held day

| Reason | What to do |
| --- | --- |
| `another_delivery_contract` | The producer published R05. Correct the producer. |
| `qualification`, `qualification_mismatch`, `another_qualification` | The private file of a limited day is not named, not there, changed, or says something else than READY. The producer publishes the one that `qualify` wrote, then a new manifest and READY. |
| `folder_missing`, `folder_ambiguous`, `folder_identity` | Compare the folder with section 3. |
| `document_already_there`, `another_document` | Look at the document on the tablet. Never delete it to make room without the owner. |
| `day_has_a_delivery` | `DELIVERY.json` exists from another sender. The day is done. |
| `report_revised_after_ready` | The producer must publish a new manifest and READY for the head. |
| `body_is_not_its_projection`, `not_the_preflight`, `another_renderer` | Kit and image are of different commits, or the body was edited by hand. |
| `projection_markup_in_text` | A text holds a mark that the drawing would eat, such as a lone backtick, `2**3` or a backslash. Synthesis rewrites that text. |
| `coverage`, `limitation_not_said`, `text_changed` | The manifest does not agree with the body: another count of placed items, a limitation that the body does not state word for word, or text lost on the way. |
| `report_store_unreadable` | The stored report cannot be read whole. Check `MY_PA_REPORT_CONTENT_ROOT` and its mount. |
| `recovery_is_over` | 05:30 New York time passed while the notebook was made. Nothing was sent. |
| `another_version_began` | An upload of an earlier version began and may still arrive. Look in the cloud folder. |
| log line `report_notebooks.disabled`, `composition_failed` | The report store or a font could not be opened at startup. The other steps run. |
| `unconfirmed` outcome | The upload may have arrived. The step looks again every 2 minutes, also after 05:30, and sends again only if the cloud says it is not there. |

A hold is looked at again every 2 minutes until 05:30 New York time.

## 9. Rollback

Set `MY_PA_REPORT_NOTEBOOKS_ENABLED=false` and recreate the service. Delivered notebooks,
ledger rows and `DELIVERY.json` files stay. Their handwriting is read until
`MY_PA_REPORT_NOTEBOOK_READS_ENABLED` is `false` too. To go back to e-mail, restore the R05 producer
instructions first and the sender second, for the next operating day, never the same one.
Leave the table in place; the downgrade is only for an empty ledger.
