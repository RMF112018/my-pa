# What you write back

Two files, in the return folder that your assignment names (never in this folder):

- `PREP.md`: the complete brief, UTF-8 Markdown. Start with `## Purpose`. Use `##` headings and `-` lists; tables are allowed but short. For a refresh, write it only if the earlier prep has to change; then write the whole new brief, not only the change.
- `RETURN.json`: the object below. Every key must be there; use `null` or `[]` where you have nothing. Do not add keys. Do not fill a value that you did not find.

`"source"` is always `"<source_id>@<version>"` from PACKET.json. A `place` is one of the `locators` of that source, spelled as there.

```json
{
  "schema": "mpi-ddep-07-worker-return-v2",
  "packet_id": "", "request_sha256": "the value in REQUEST.sha256", "attempt_id": "the id in your assignment",
  "worker": {"model": null, "effort": null, "tools": [], "skill_version": null},
  "times": {"started": "2026-12-27T00:00:00Z", "first_source_opened": "", "last_source_read": "", "synthesis_started": "", "finished": ""},
  "lanes": [
    {"lane": "DOCUMENTS", "scope_id": "", "found": 0,
     "read": [{"source": "", "sha256": "as you computed it, else as listed"}],
     "read_to_the_end": true,
     "current": "verified | unknown | stale | not_applicable",
     "gaps": [{"cause": "missing | stale | unavailable | denied | partial | ambiguous | conflict", "description": "", "material": true, "next_probe": null}]}
  ],
  "claims": [
    {"claim_id": "C1", "topic_id": "T1", "lane": "the lane of its sources",
     "assertion": "", "classification": "confirmed_primary | reported | derived | assumption | unresolved | recommendation",
     "sources": [{"source": "", "place": "", "readable": "title, date, place"}],
     "contrary": [{"source": "", "place": "", "readable": ""}],
     "authority_basis": "", "chronology": "", "owner": null, "owner_basis": null,
     "due_at": null, "date_class": "actual | reported_actual | forecast | target | unknown | not_applicable",
     "numeric_basis": null, "material": true, "implication": "", "limitations": [], "next_question": null}
  ],
  "new_topics": [
    {"id": "X1", "title": "", "decision_question": "", "reason": "", "sources": [{"source": "", "place": ""}], "lane": "", "scope_id": "", "material": true}
  ],
  "topics": [
    {"topic_id": "T1", "complete": true, "decision_context": "", "chronology": "", "changes": "", "conflicts": [], "options": [], "questions": [], "ownership_and_dates": "", "implications": ""}
  ],
  "result": {"kind": "initial | material_delta | verified_no_change | held", "basis": null,
             "set_aside": [{"source": "", "lane": "", "scope_id": "", "reason": ""}], "set_aside_notes": [], "limitations": []},
  "restatement": null
}
```

`restatement` stays `null` in a first return.

Each `""` above is a place to fill. Every text needs words: where there is nothing to say, write "none" or "not known", never `""`. Only a value that the example shows as `null` may be `null`.

## Two things that are easy to mix up

**A gap is about reading.** `lanes[].gaps` holds what kept you from reading everything that you were given: a source, page, sheet, body or version that is listed and that you could not open or finish; a source whose version, authority or identity you could not establish; a source that has to be there and is not. With `"material": true` it holds back the whole result. That is right: say it whenever it is so. `"material": false` is for a remark on the reading that changes nothing.

**An open question is about the subject.** You read everything, and no source says whether the release is signed, who decides, or which of two totals holds. That is a finding and no gap. Write it as a claim:
- `classification`: `unresolved` when the sources leave it open; `reported` or `derived` when a source supports a part of it.
- `sources` and `contrary`: what bears on it, also both sides of a conflict. If nothing does, leave `sources` empty and say in `authority_basis` that the lane was read to its end and holds nothing on it.
- `limitations`: what is not known, bounded to these sources. "No approval is in the sources" is right. "It is not approved" and "0" are not: absence proves neither.
- `next_question`: what to ask, and whom, if known. `implication`: what depends on it.
- Put the question into the `questions` of its topic too.

A topic is `"complete": true` when its research is finished, also when such questions stay open. It is `false` when a gap of reading touches it.

If you are not sure which of the two it is, call it a gap.

## The rest
- One `lanes` entry for each lane and scope in REQUEST.json, also for a lane that holds nothing (`found` 0, `current` "not_applicable"). `found` counts the sources that were available before the cutoff, every version of them, and `read` lists each one.
- A source under `excluded` in PACKET.json is shut out by the scope. It is not supplied. Do not look for it, count it or cite it, and do not call it a gap.
- **`current`** says whether you read the newest version that was there before the cutoff: `verified`, `stale` or `unknown`, and `not_applicable` only for a lane that holds nothing. It does not say how old the data are. When the newest version holds old data, `current` is `verified`, and each claim that uses the data names their date and says "stale" in `limitations`. An old value never becomes a new one.
- A claim belongs to one lane, and all its `sources` and `contrary` are sources of that lane. When a statement rests on two lanes, write one claim in each, and join them in the text of the topic.
- `confirmed_primary` needs an original source that you read. `derived` needs `numeric_basis`: the calculation or the reasoning, as one text. If you cannot give it, use another classification.
- `owner` and `owner_basis` are both given or both `null`. `due_at` is a UTC time only when the source gives a time; otherwise `null`, with the date in `assertion`.
- A new topic names in `sources` only sources of its own `lane`. If a source of another lane supports it too, write a claim in that lane under the id of the new topic.
- A material new topic gets a `topics` entry and claims under its own `id`.
- `kind`: `initial` for a first prep. For a refresh: `material_delta` when something changed that matters to a fact, decision, risk, obligation, person, date or the standing of a source; `verified_no_change` when every source was read again and the earlier prep still stands. An open question that is still as open as before is no change; say that it is still open. `held` when the work cannot be finished as asked; then say why in `limitations`. `basis` is needed for a refresh.
- In a refresh, every source that is new or changed since the earlier prep is cited by a claim, or has a row in `set_aside`.
- `set_aside`: new sources of a refresh that you read and judged not relevant, with all four keys. `set_aside_notes`: anything else that you want to remark, as plain texts. They decide nothing.
