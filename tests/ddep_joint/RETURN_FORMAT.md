# What you write back

Two files, in the return folder that your assignment names (never in this folder):

- `PREP.md`: the complete brief, UTF-8 Markdown. Start with `## Purpose`. Use `##` headings and `-` lists; tables are allowed but short. For a refresh, write it only if the earlier prep has to change; then write the whole new brief, not only the change.
- `RETURN.json`: the object below. Every key must be there; use `null` or `[]` where you have nothing. Do not add keys. Do not fill a value that you did not find.

`"source"` is always `"<source_id>@<version>"` from PACKET.json. A `place` is one of the `locators` of that source, spelled as there.

```json
{
  "schema": "mpi-ddep-07-worker-return-v1",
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
             "set_aside": [{"source": "", "lane": "", "scope_id": "", "reason": ""}], "limitations": []}
}
```

- One `lanes` entry for each lane and scope in REQUEST.json, also for a lane that holds nothing (`found` 0, `current` "not_applicable"). `found` counts the sources that were available before the cutoff.
- A claim belongs to one lane. If it needs sources of two lanes, write one claim in each lane, or cite the main source and name the other one in `limitations`.
- `confirmed_primary` needs an original source that you read. `derived` needs `numeric_basis`: the calculation or the reasoning.
- `owner` and `owner_basis` are both given or both `null`. `due_at` is a UTC time only when the source gives a time; otherwise `null`, with the date in `assertion`.
- A material new topic gets a `topics` entry and claims under its own `id`.
- `kind`: `initial` for a first prep. For a refresh: `material_delta` when something changed that matters to a fact, decision, risk, obligation, person, date or the standing of a source; `verified_no_change` when every source was read again and the earlier prep still stands. `held` when the work cannot be finished as asked; then say why in `limitations`. `basis` is needed for a refresh.
- `set_aside`: new sources of a refresh that you read and judged not relevant.
