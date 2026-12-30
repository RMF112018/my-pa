# What each daily worker writes back

One file, `RETURN.json`, in the return folder that your assignment names. The day has six lane workers and, after them, one synthesis worker. Every key below must be there; do not add keys. Do not fill a value that you did not find.

- `"source"` is always `"<source_id>@<version>"` of a record. A `place` is a JSON pointer into your lane's file, from `/records/<n>/payload` on, for example `/records/0/payload/rows/0/C`.
- `sha256` of a record is its `payload_sha256`: of the payload as canonical JSON (sorted keys, no spaces, UTF-8) and one line end.
- Go through every page of every partition that REQUEST.json gives your lane. An empty partition is an answer: `found` 0, `current` "not_applicable".
- A record counts only when its `available_at` is earlier than `cutoff_at` in REQUEST.json.

```json
{
  "schema": "mpi-ddep-07-worker-return-v1",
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
  "result": {"kind": "daily | held", "basis": null, "set_aside": [], "limitations": []}
}
```

**A lane worker** answers one lane: one `lanes` entry for each scope that REQUEST.json gives that lane, its claims, and new topics if a source shows one (`id`, `title`, `decision_question`, `reason`, `sources`, `lane`, `scope_id`, `material`). It gives `"topics": []` and `"result": null`. In `times`, `synthesis_started` equals `last_source_read` when nothing was synthesized.

**The synthesis worker** gets the six returns. It gives `"lanes": []`, one `topics` entry for each topic (also for material new ones), and `result`. It adds a claim only when a source supports it.
