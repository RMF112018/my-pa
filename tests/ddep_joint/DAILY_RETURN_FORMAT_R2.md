# What each daily worker writes back

One file, `RETURN.json`, in the return folder that your assignment names. The day has six lane workers and, after them, one synthesis worker. Every key below must be there; do not add keys. Do not fill a value that you did not find.

- `"source"` is always `"<source_id>@<version>"` of a record. A `place` is a JSON pointer into your lane's file, from `/records/<n>/payload` on, for example `/records/0/payload/rows/0/C`.
- `sha256` of a record is its `payload_sha256`: of the payload as canonical JSON (sorted keys, no spaces, UTF-8) and one line end.
- Go through every page of every partition that REQUEST.json gives your lane. An empty partition is an answer: `found` 0, `current` "not_applicable".
- A record counts only when its `available_at` is earlier than `cutoff_at` in REQUEST.json.

```json
{
  "schema": "mpi-ddep-07-worker-return-v2",
  "packet_id": "the pipeline_run_id in REQUEST.json", "request_sha256": "the value in REQUEST.sha256", "attempt_id": "the id in your assignment",
  "worker": {"model": null, "effort": null, "tools": [], "skill_version": null},
  "times": {"started": "2026-12-27T00:00:00Z", "first_source_opened": "", "last_source_read": "", "synthesis_started": "", "finished": ""},
  "lanes": [
    {"lane": "", "scope_id": "", "found": 0, "read": [{"source": "", "sha256": ""}], "read_to_the_end": true,
     "current": "verified | unknown | stale | not_applicable",
     "gaps": [{"cause": "missing | stale | unavailable | denied | partial | ambiguous | conflict", "description": "", "material": true, "next_probe": null}]}
  ],
  "claims": [
    {"claim_id": "unique in the whole day, for example DOCUMENTS-1", "topic_id": "D1", "lane": "",
     "assertion": "", "classification": "confirmed_primary | reported | derived | assumption | unresolved | recommendation",
     "sources": [{"source": "", "place": "", "readable": "title, date, place"}], "contrary": [],
     "authority_basis": "", "chronology": "", "owner": null, "owner_basis": null, "due_at": null,
     "date_class": "actual | reported_actual | forecast | target | unknown | not_applicable",
     "numeric_basis": null, "material": true, "implication": "", "limitations": [], "next_question": null}
  ],
  "new_topics": [],
  "topics": [
    {"topic_id": "D1", "complete": true, "decision_context": "", "chronology": "", "changes": "", "conflicts": [], "options": [], "questions": [], "ownership_and_dates": "", "implications": ""}
  ],
  "result": {"kind": "daily | held", "basis": null, "set_aside": [{"source": "", "lane": "", "scope_id": "", "reason": ""}], "set_aside_notes": [], "limitations": []},
  "restatement": null
}
```

**A lane worker** answers one lane: one `lanes` entry for each scope that REQUEST.json gives that lane, its claims, and new topics if a source shows one (`id`, `title`, `decision_question`, `reason`, `sources`, `lane`, `scope_id`, `material`). It gives `"topics": []` and `"result": null`. In `times`, `synthesis_started` equals `last_source_read` when nothing was synthesized.

**The synthesis worker** gets the six returns. It gives `"lanes": []`, one `topics` entry for each topic (also for material new ones), and `result`. It adds a claim only when a source supports it. A lane's new topic keeps its id and gets its own `topics` entry. If you list it again in `new_topics`, copy it from the lane's return word for word. When two topics are one matter, keep both and say so in each.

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

## Claims
- `lane` is one of the six lanes, and one that REQUEST.json asks about this topic. There is no lane "SYNTHESIS": a claim of the synthesis worker stands in the lane of its sources, and its `claim_id` begins with `SYNTHESIS-`.
- When a source belongs to a lane that is not asked about the topic, it cannot stand in a claim there. Put its claim under a topic that the lane is asked about, and join the two in the text of the topic, with a readable citation and the other claim's id. Lose no support that way.
- A claim belongs to one lane, and all its `sources` and `contrary` are sources of that lane. When a statement rests on two lanes, write one claim in each, and join them in the text of the topic.
- `confirmed_primary` needs an original source that you read. `derived` needs `numeric_basis`: the calculation or the reasoning, as one text. If you cannot give it, use another classification.
- `owner` and `owner_basis` are both given or both `null`. `due_at` is a UTC time only when the source gives a time; otherwise `null`, with the date in `assertion`.
- A new topic names in `sources` only sources of its own `lane`. If a source of another lane supports it too, write a claim in that lane under the id of the new topic.
- A material new topic gets a `topics` entry and claims under its own `id`.
- `numeric_basis` is one text or `null`, never an object. For a metric, write the object as JSON inside the text, with every key that the source gives: metric key, value, unit, data date, definition and its version, the rows it counts. A value that is not reported stays `null` in it, with the reason; it is not 0.

**`current`** says whether you read the newest version that was there before the cutoff: `verified`, `stale` or `unknown`, and `not_applicable` only for a lane that holds nothing. It does not say how old the data are. When the newest version holds old data, `current` is `verified`, and each claim that uses the data names their date and says "stale" in `limitations`. An old value never becomes a new one.

## Set aside
`set_aside` holds one row with all four keys for each record that was read and judged not relevant. A sentence goes into `set_aside_notes`. Notes are kept and decide nothing: they are no receipt and set nothing aside.
