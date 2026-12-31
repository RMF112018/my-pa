# The daily briefing's decision: whole, with limitations, or none (R05D)

**UNEXECUTED / OPERATOR-GATED.** This tool is not installed. The scheduled synthesis and
producer tasks work without it today. Nothing here changes a schedule, a switch, a grant or a
table, and nothing here reads a source or writes a report.

The day has **one product: the notebook** in "TBR Daily Notes" on the reMarkable
(`daily-report-notebook.md`, contract R06; still off). It replaces the HTML and the two PDFs.
This tool makes and checks no HTML and no other PDF. Until the scheduled tasks are pointed at
the notebook, they go on writing the old files by their own prompts, without this tool.

## 1. The three answers

| Answer | When | READY |
| --- | --- | --- |
| `QUALIFIED` | All six lanes are complete and nothing that applies is missing. A quiet day, an open question and an unknown measure can all be part of it. | `READY` |
| `QUALIFIED_WITH_LIMITATIONS` | Something is missing, rests on an older source, or is of unknown arrival time; what is left was checked item by item, and says what is missing. | `READY_WITH_LIMITATIONS` |
| `BLOCKED` | A control, register, synthesis or cutoff cannot be trusted; an earlier open item is lost or closed without proof; or a bad item cannot be separated. | none |

**A limited day without a new finding still gets its notebook** (owner, December 30, 2026). Its
first limitation is "No new finding that needs attention could be verified today.", page 1 then
lists what is missing, and the open items of the register follow. `useful_because` may be null
on such a day. Before, such a day was `BLOCKED`; amendment CC-06 still says so, and its owner
records the exception.

A limited day is possible from January 4, 2027 on. No earlier day is judged again.

**The shared research packet does not change.** With one incomplete lane it stays refused:
`consumer_eligible` false, `result_kind` none, no `complete_through`. The limited answer is
in its own private file, `DAILY_LIMITED_QUALIFICATION.json`, for the same day's producer only.

## 2. The steps

The kit and the order of its four steps are in `daily-report-notebook.md`, section 4.

```text
python daily_brief_producer.py qualify DAY --case CASE.json --files FILES --out OUT
```

1. **Synthesis**, after its own receipt is published: write `CASE.json`, put every file it
   names into `FILES` as read back, and run `qualify`. Publish the private file in the day's
   research folder and read it back. On a complete day there is none.
2. **Producer**: `plan`, `body` (with the `PLAN.json` that `plan` wrote: a projection with
   other words is refused, `another_projection`), then save the report and the two registers with My PA, look at
   every page of `NOTEBOOK.pdf`, write `QA.json`, and run `ready`.

Save `REGISTER.json` as the action register's content of format `json`, unchanged. My PA then
answers the digest that `PREFLIGHT.json` holds as `register_content_sha256`. Any other one, or
none because nobody saved it, is refused (`register_not_saved`).

`ready` needs two things that only the producer can know:

* `commits` in `FACTS.json`, for `action_register` and `pulse_register`: `before`, the
  `version_id` and `version_number` that was read when the day was decided, and `answer`, the
  whole answer of `reports.update`, or `null` when there was nothing to save. A register that
  somebody saved in between is refused (`register_moved`): decide the day again from the new
  version. A lost answer is asked for again with the same key; My PA then repeats it.
* `--qa QA.json`, the published result of the look: `status` exactly `PASS`, `operating_date`,
  `run_id`, `notebook_sha256` as `body` printed it, and `pages_looked_at`, the number of every
  page. Its digest must be the one in `FACTS.json`.

A step writes all of its files or none, and never over an earlier one (`output_exists`): use a
new folder for each attempt.

Exit 0 is an answer that may be published; exit 1 is BLOCKED or refused, with closed codes
under `refused`.

## 3. The case

Schema `tbr-daily-qualification-case/1.0`; no field more or less. A file is always named by
`path`, `version`, `bytes` and `sha256`.

| Part | What it says |
| --- | --- |
| `policy`, `control` | The digests of the R05D overlay and amendment, and every control file read |
| `heads` | For `action_register`, `pulse_register`, `synthesis_register`: the version expected and the one found |
| `synthesis`, `prior` | The synthesis receipt, projection and placement list; the earlier action register's data, and exactly the items that are open in it. One of this day or later is refused; one older than the last working day is said first on page 1 |
| `lanes` | All six. Either the final receipt, or `missing`, `failed` or `late` with when it was looked for, why, what is not covered and the effect. `missing` and `late` not before 3:25 a.m. ET |
| lane `cells`, `review`, `debt` | The parts of the lane; today's items by outcome (not checked is not the same as still open); older work with its count and next step |
| `sources` | Each source by its own timetable |
| `meetings` | Whether a recording was expected, and why |
| `items` | Each finding, and **every action and free finding that the notebook shows**, by the same id: evidence file, exact record and version, when it was readable. Every one that is kept must stand in the notebook |
| `carried` | Every earlier open item: checked, not checked, or closed. Its `proof` is today's finding with the same id; one that closes it has `review` `changed` and is no `open_issue` |
| `metrics` | All 13, with a value or a reason |

Rules that are easy to get wrong:

* **Mail.** The 2 a.m. update is expected; the minutes from it to 2:45 are no gap. A failed,
  missing, late or partial update is one, and so is an update that nobody can prove. No other
  source has the 2 a.m. rule. Where a timetable is not known, say `unknown`.
* **Meetings.** Not every meeting is recorded or attended. Only an *expected* recording can be
  missing, and the case says why it was expected.
* **Not switched on is not empty.** Such a part has no count, not a count of 0.
* **Time of arrival.** What came at or after the cutoff waits for the next day. When nobody
  knows when an item arrived, it is **used**, marked "arrival time unknown" beside its title, and
  counted on page 1 (owner, December 29 and 30, 2026). Then write `available_at` `null`. A time
  that only the case gives, and the evidence record does not, is treated and marked the same way.
  So is evidence that itself says "unknown", nothing, a date alone or a time without its zone;
  only a date that is surely after the cutoff waits. The register keeps no time for such an item,
  whatever the synthesis claims, so the mark and the count stay on every later day until the item
  is checked again with a time.
  This differs from the consumer contract's CC-05, for this briefing only; its owner records it.
* **An earlier open item whose check fails today** stays in `items` with its reason; it is not
  sent to `plan`. The register carries it on as not checked again.
* **One passage, several duties.** Each is an item of its own, in its own words. The same words
  for another person are an item of their own as well. The same words for the same person with
  another duty or date are left out and counted.
* **Whose evidence.** The lane's final receipt names the evidence file's digest, or it pins its
  own `manifest` (or `output_manifest`) and that file lists the digest under `files`, `entries`
  or `artifacts`. The manifest must be the same lane's and run's, and stands with the files that
  the case names. What it says of earlier runs does not count. If the receipt itself names
  another version of a listed file, the receipt rules. What either of them rejects, a list with
  two versions of one file, a manifest of another cutoff or length, and the manifest itself are
  no evidence. Give every row its full `path`.
* **Proof.** One record of the evidence file must hold the record and the version together, in two
  fields of its own, and the same `locator` if it gives one. A field such as `supersedes`,
  `previous_version`, `base_version` or `in_reply_to` names another version or record. These are
  lists of words: compare them with the lanes' real field names before the first day. A record in a list or state such as `not_admitted`,
  `rejected`, `excluded` or `superseded`, or with `admitted` false, is no proof. If that record
  gives a moment as `available_at`, `available_by` or `readable_by`, it must be the case's. A later
  time in one of its parts, around it, or as `captured_at`, `first_seen_at` or `recorded_at`
  refuses it.
* **Who owes it.** `owed` `reply` or `action` needs a verified owner; else the item is left out.
* **Older sources.** `source_current` `older` or `unknown` is printed with the source's date.
* **A refused lane** opens for its checked items only when the case says `coverage` and its own
  status uses no other word than those for too little being read. `INTEGRITY`, an unknown word,
  or a receipt that calls itself initial or a draft keeps it closed.
* **Every lane names its work.** Without a required part it is not complete.
* **Reader's words.** Reasons and effects are printed. An ID or digest in them is refused.

## 4. What is compared, and what is not

| Step | Compared |
| --- | --- |
| `plan` | Every action and free finding of the synthesis with its decision: kept, title, lane, owner, what is owed, date, kind, closed or open. The earlier register with the case's |
| `body` | The projection with the one that `plan` wrote. Every id the page shows with the decision; every kept title; nothing left out; every limitation; the mark at each item of unknown arrival, and their count on page 1; no all-clear on a limited day in the briefing's own sentences (see below); no "Not complete" on a whole one; all 13 measures with value and day, or reason |
| `ready` | The files that `body` measured, both registers, the saved action register's content, the synthesis receipt, the lanes, and the QA result for this very notebook |
| My PA's worker | The private file with READY and the manifest: day, run, cutoff, synthesis, lanes, limitations, no field more or less; that what it calls of unknown arrival is in it, and that the limitations give exactly that number |

**Not compared, so do not claim it:**

* That a source *says* what the item says, and that a sentence beside a decided finding belongs
  to it. That is the synthesis's work, and the producer's when it reads the pages.
* `as_of` and `basis` are the case's word, and so are `locator` and the time of arrival when the
  evidence record gives none.
* The words that sound like an all-clear are a list. Other words for it need the reader. They
  are looked for on page 1, in the free findings, the measures and the coverage. What belongs to
  one action (its title, evidence, condition, reason, facts and history) is not searched: "permit
  closeout, no open items" is about that action. Whoever looks at the pages reads those. In a
  section of the synthesis every word is searched, and such a section cannot have the name of one
  that the tool writes.
* The worker does not look for the marks of unknown arrival on the page; `body` does.
* The worker does not see the case, so it does not judge the day again.
* An earlier item that nobody sent today is carried from the register as "Not checked again
  today". An action from the owner's handwriting has its own kind of id (`NB-`). Both may stand
  on the page without a finding of today.
* Findings that the synthesis itself left out are counted under "Coverage and qualifications";
  whether its reasons are right is not checked. Nor is what came after the cutoff counted.
* `PLAN.json` holds the two digests, and nobody signs it: it stops a slip, not a forger.
* That the earlier register is My PA's current version is the case's word (`heads`); its day is
  compared.
* The layout: the producer opens every page.
