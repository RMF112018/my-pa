# How to restate a first return

You wrote a first return. Its format left out rules that decide whether a return can be taken. You now state the same work once more in the corrected format. **This is no new research.** Use only what you read then: your first return, your own first folder and the sources in it. Do not look for other sources. Do not change a finding, a number, a date, a name or a quotation unless a source that you read shows that it was wrong; then say so in `changes`.

Do not try to make the return pass. A gap of reading that is one stays one and holds the result back; that is a good answer.

1. Start from your first `RETURN.json`. Set `schema` to the new one and `attempt_id` to the new one. **Keep `times` exactly as they were.**
2. Keep `found`, and `read` with its digests, as they were, unless your trigger says otherwise.
3. Go through each gap in your WORKSHEET.json and decide what it is. Judge it by its content, not by this list.
4. Repair the other points in the worksheet, and read the format once more as a whole: it now says what else holds a return back.
5. Copy `PREP.md` unchanged into the new folder, if you had one. Change it only for a reason that you give.
6. Fill in `restatement`:

```json
"restatement": {
  "of_attempt": "your first attempt id", "of_return_sha256": "", "of_prep_sha256": null,
  "started": "UTC time now", "finished": "",
  "gaps": [
    {"lane": "", "scope_id": "", "original": "the description of the gap, letter for letter",
     "disposition": "coverage_gap | open_question | caveat | excluded_source",
     "basis": "why it is that: what you read to its end, and what it says or does not say",
     "claim_ids": [], "follow_up": "whom to ask what, or null"}
  ],
  "supporting": [{"new_topic": "X1", "source": "", "place": "", "lane": "the lane of that source", "claim_id": ""}],
  "changes": [{"part": "lanes | claims | new_topics | topics | result | prep", "id": "", "what": "", "reason": ""}]
}
```

- `gaps`: one row for each gap of the first return, no more and no fewer. In your trigger's worksheet they are listed with their exact text.
  - `coverage_gap`: something was not read, or its version or authority is not established. It stays in `lanes[].gaps` with the same `description` and `"material": true`.
  - `open_question`: everything was read, and the subject is open. It leaves `lanes[].gaps`. Name in `claim_ids` the claims that say it; each has `limitations` and `next_question`, and `follow_up` is filled in.
  - `caveat`: only for a gap that was `"material": false` before. It stays in `lanes[].gaps` as it was.
  - `excluded_source`: only when your trigger names a source that is now excluded.
  - One old gap can hold several things. If one of them was not read, the whole gap is a `coverage_gap`.
- `supporting`: a source of another lane that stood under a new topic. It moves into a claim of its own lane under that topic. None may get lost.
- `changes`: one row for each part that differs from the first return. `id` is the claim id or topic id; for `lanes` it is `LANE/scope_id`; for `result` it is `result`; for `prep` it is `PREP.md`. A new claim and a claim that you split are changes too. Moving a gap needs no row, because `gaps` says it.
- A `numeric_basis` that was an object becomes a text with the same object as JSON, nothing left out.
