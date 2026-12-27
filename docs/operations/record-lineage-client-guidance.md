# Record lineage: guidance for connected clients

**Status:** client guidance for record lineage S3.1
([contract](../architecture/record-lineage-s31-open-writes-contract.md) section 7.12,
[ADR-015](../decisions/ADR-015-record-lineage-and-issue-situations.md) decision 15). It
describes what a connected MCP client may do with lineage once an operator has turned it
on. It turns nothing on: `MY_PA_LINEAGE_ENABLED` is off by default, and every lineage
capability needs a grant the operator issues. Since the ChatLLM data profile
`chatllm-data-v10` (record lineage P1,
[contract](../architecture/record-lineage-client-exposure-contract.md), ADR-015 decision
16), the 34 client-usable lineage names are part of the ChatLLM profile whenever the
serving process composes them, and the same 34 are the grant set for the ChatGPT
connector; Issue close and reopen, the 3 `confirm` capabilities and `records.backfill.*`
stay withheld from every client. The operator's procedure is in
[`remote-mcp-cloudflare.md`](../../ops/runbooks/remote-mcp-cloudflare.md#record-lineage-client-exposure-p1).
The current profile is `chatllm-data-v40` (EIX-2: v39 plus `project_documents.facts` and `project_documents.document`, reads under `project_documents_read` with no switch; defined, not yet applied; v39 was BWFP WP7: v38 plus `files.publication.monitor`, under `file_publication_read`; defined, not yet applied; v38 was BWFP WP6: v37 plus the `files.publication.*` names of that package, conditional on `MY_PA_FILES_PUBLICATION_ENABLED` on top of the files workspace, `files.publication.status` under `file_publication_read` and the four writes under `file_publication_authoring`; defined, not yet applied; v37 was WP-NIX-2: v36 plus `project_documents.register` and `project_documents.corpus_search`, `DATA_REQUIRED` reads under `project_documents_read` with no switch, My PA's own register and corpus search over the owner's NAS corpus; v36 was WP-CITE: v35 plus `records.cite`, `DATA_REQUIRED` with no switch, a read under `record_lineage_read` that answers each of 1-50 record ids with its `[id | human]` citation or `unavailable`, in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`ops/runbooks/record-citations.md`](../../ops/runbooks/record-citations.md). v35 was WP-PDI-3: v34 plus the eight `project_documents.*` reads (`search`, `read`, `content_search`, `family`, `related`, `changes`, `coverage`, `status`), `DATA_REQUIRED` with no switch, reads under `project_documents_read`, in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`ops/runbooks/project-document-admission.md`](../../ops/runbooks/project-document-admission.md). v34 was WP-ELR-2a: v33 plus `knowledge.entity_links.read`, `DATA_REQUIRED` with no switch, a read under `entity_read`, in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`entity-links.md`](../../ops/runbooks/entity-links.md); it takes v34 because v33 shipped first. v33 was WP-RMNT-1: v30 plus `notebooks.transcription.pending` and `notebooks.transcription.pages` under `meeting_record_read` and `notebooks.transcription.submit`, a write under `meeting_authoring`, `DATA_REQUIRED` with no switch; see [`ops/runbooks/meeting-notebook-reads.md`](../../ops/runbooks/meeting-notebook-reads.md); v31 and v32 are reserved for WP-ELR-2 and WP-ELR-3 and were never issued. v30 was PREPLOOP WP5/WP6: v29 plus `prep.gaps.due`, `prep.gaps.search`, `prep.gaps.report`, `prep.lessons.list` and `prep.trends.read`, `DATA_REQUIRED` with no switch (the reads under `meeting_prep_review`, the gap report an additive remote write under `meeting_prep_review_authoring`); `prep.lesson.veto` is operator-only, attested to the local operator surface and excluded from every client; in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`prep-lessons.md`](../../ops/runbooks/prep-lessons.md)). v29 is PREPLOOP WP4: v28 plus `prep.reviews.due`, `prep.review.lease`, `prep.review.packet.read`, `prep.review.submit`, `prep.review.disputes` and `prep.review.read`, `DATA_REQUIRED` with no switch (reads under `meeting_prep_review`, the packet under `meeting_record_read`, the lease and the submit remote writes under `meeting_prep_review_authoring`); `prep.review.rule` is operator-only, attested to the local operator surface and excluded from every client; in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`../../ops/runbooks/prep-grading.md`](../../ops/runbooks/prep-grading.md). v28 is PREPLOOP WP2/WP3: v27 plus `prep.plan.read`, `prep.plan.refine`, `prep.run.submit` and `prep.run.read`, `DATA_REQUIRED` (no switch: the plan answers its semantic searches `not_composed` or `unavailable` while no local model is composed or reachable, and each source kind is searched only under the caller's own read grant for it; `prep.plan.read` and `prep.plan.refine` persist plan versions, so they are remote writes), in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`prep-runs-and-planner.md`](../../ops/runbooks/prep-runs-and-planner.md). v27 is WP-SUS-2: v26 plus `standup_signals.pack`, `standup_signals.list` and `standup_signals.review`, `DATA_REQUIRED` with no switch (the reads are empty while the standup signal pass is off), in the profile for ChatLLM, ChatGPT, Grok and Claude alike; see [`ops/runbooks/standup-signals.md`](../../ops/runbooks/standup-signals.md) sections 6-10. v26 was WP-LMR-2: v25 plus `knowledge.semantic_search`, `DATA_REQUIRED` (no switch: it answers `unavailable` while no local model is composed, and each source kind is searched only under the caller's own read grant for it), in the profile for ChatLLM, ChatGPT, Grok and Claude alike; see [`local-model-index.md`](../../ops/runbooks/local-model-index.md) section 7. v25 is PREPLOOP WP1: v24 plus `meetings.transcript.attach` and `meetings.record.read`, `DATA_REQUIRED` (no switch: the attach answers `unavailable` until `MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID` names a files workspace, and the record read serves notes and stored transcripts either way), in the profile for ChatLLM, ChatGPT and Grok alike; see [`ops/runbooks/meeting-record.md`](../../ops/runbooks/meeting-record.md). v24 is WP-CSIG: v23 plus `constraint_signals.list` and `constraint_signals.review`, `DATA_CONDITIONAL` on the Constraint Management plane (no switch of their own), granted to ChatLLM, ChatGPT and Grok alike; with the plane off it desires exactly v23. v23 is WP-CEREF: v22 plus `constraint_external_refs.list`, `.resolve`, `.bind` and `.unbind`, `DATA_CONDITIONAL` on the Constraint Management plane (no switch of their own), granted to ChatLLM, ChatGPT and Grok alike; with the plane off it desires exactly v22. v22 is WP-MS3: v21 plus `communications.status.set_override` and `communications.status.clear_override`, `DATA_CONDITIONAL` on `MY_PA_COMMUNICATIONS_ENABLED` (no switch of their own, ruling Q9), write grants under `communications_status_authoring` for ChatLLM, ChatGPT and Grok alike; with the switch off it desires exactly v21. v21 is meeting context WP5-S5: v20 plus `meetings.context.read`, `DATA_CONDITIONAL` on `MY_PA_COMMUNICATIONS_ENABLED` (no switch of its own, ruling D2), its grant to the operator profile only, purpose `communications_read`; v21 with that switch off desires exactly the v20 set; v20, project-report reads WP4P-S4: v19 plus the 5 `project_reports.*` reads, `DATA_CONDITIONAL` on `MY_PA_PROJECT_REPORTS_ENABLED`, their grants to the operator profile only, purpose `project_reports_read`; v20 with that switch off desires exactly the v19 set; v19, P6 XER import S7-4a: v17 plus the 7 P6 names, `schedule_publications.import_p6` and `schedule_p6_fields.set_captured` as write grants and the 5 `schedule_p6_*` reads, all `DATA_CONDITIONAL` on `MY_PA_SCHEDULE_P6_ENABLED` over `MY_PA_SCHEDULE_ENABLED`; v19 with that switch off desires exactly the v17 set; `chatllm-data-v18` was never issued; v17, communications intelligence WP4-S5: v16 plus the 3 `communications.*` reads, `DATA_CONDITIONAL` on `MY_PA_COMMUNICATIONS_ENABLED`, their grants to the operator profile only, purpose `communications_read`; v17 with that switch off desires exactly the v16 set; v16, WP3b-S4: v15 plus `meetings.provider.review` and `meetings.provider.reconcile`, both `DATA_REQUIRED` on the core plane, the profile to activate at the consolidated goal deploy instead of v15 (Manager ruling D13), their grants to the operator profile only (R-OP-2); v15, WP2-W3: v14 plus `meetings.provider.bind`, `DATA_REQUIRED` on the core plane; v14, files workspace WP5: the 17 `files.*` names, `DATA_CONDITIONAL` on `MY_PA_FILES_WORKSPACE_ROOT`; v14 with that root unset desires exactly the v13 set). `chatllm-data-v13` (Schedule Scenarios S6-3) adds the 22 client-usable Schedule
Scenarios names (6 writes under `schedule_analysis_authoring`, 16 reads under
`schedule_analysis_read`) as `DATA_CONDITIONAL` on `MY_PA_SCHEDULE_ENABLED` and
`MY_PA_SCHEDULE_SCENARIOS_ENABLED` together, and keeps the 4 operator baseline decisions
(`schedule_baselines.approve`, `.reject`, `.revoke`, `.set_governing`)
`CONTROL_PLANE_EXCLUDED`. v13 with `MY_PA_SCHEDULE_SCENARIOS_ENABLED` off desires exactly
the v12 set, so a pending Reports commissioning uses v13 after this build. Its schedule lineage guidance is the section
"Schedule scenarios and schedule lineage" below. `chatllm-data-v12` (Reports Modernization)
added only the 11 standalone Reports names (`reports.publish`, the 5 report management
names and the 5 `reports.transfer.*` names); `chatllm-data-v11` (CPM Workbench S5b-2)
added only the 6 Schedule reads on `MY_PA_SCHEDULE_ENABLED`. Neither changed anything for
lineage.

Lineage records **why** records belong together: an Issue and its members, a Commitment
and the exact note passage it came from, a Task that blocks another. A connected client
may **commit** such a link when it has identified the relationship, or when the user told
it to, and may **use** the recorded links to narrow searches, write reports and suggest
work. What the server records about a client's link, and what it never lets a client's
link do, is the subject of this page.

## When to commit a link

Commit a link only in one of these 2 situations:

1. **You identified the relationship from exact evidence.** You read the stored text
   (`meetings.notes.read_version`, or the Capture read surfaces) and a passage of it states
   the relationship: "Ana will send the façade survey by Friday" is the origin of the
   Commitment to send the survey. Cite that passage (below).
2. **The user instructed you to record it.** Then also send `"user_directed": true`. The
   server stores that flag as **your claim**, unverified: it changes no gate, no label and
   no total, and the operator sees it as "the user said they directed it (not verified)".
   Never send it when the user did not ask for this specific write.

## When not to commit a link

Similarity is not causation (OD-05). None of these is evidence of a relationship, alone
or together: a shared Project, Meeting Series, date, participant, name, place or similar
wording; 2 records discussed in the same Meeting; a search ranking them together. Never
infer that a record originated from a discussion because the discussion mentions it. If
you only suspect a relationship, say so in your own answer to the user and write nothing:
a committed link is a fact in the Principal's ledger, not a note.

## How to cite evidence

- Cite the **exact stored version**: a Meeting note version (`mnote_…`) or a Capture
  version (`capver_…`), never "the latest notes".
- Give the passage as **code-point offsets of the stored, unnormalized body**
  (`passage_start_cp`, `passage_end_cp`), read with `meetings.notes.read_version` and
  `include_body: true` first.
- Bind the anchor to the bytes you read: `source_sha256` is the version's
  `content_sha256` from that read (required on every exact-version anchor), and
  `passage_sha256` is the SHA-256 of the passage's UTF-8 text (required with a passage).
  The server refuses an anchor whose digests do not match the stored body and passage.
- Use the relation's own evidence role: `origin` for `originated_from`, `discussion` for
  `discusses`, `corroborates` for `blocks` and `related_context`, `contradicts` to contest,
  `resolution` on a work member's evidence, `handoff` for a handoff.

## How to read provenance labels

Every lineage read labels every fact with `acceptance_basis`:

| Label | Meaning |
| --- | --- |
| `user_confirmed` | Recorded or confirmed by the human channel (the local operator, through the CLI or the HTTP gateway). Accepted. |
| `client_identified` | Recorded by a connected client. **Unreviewed and never accepted-grade.** It is shown, traversed and usable for search, suggestions and reports, but it holds the Issue's close until the user reviews it, and a Project total that depends on it is not reportable. |

`user_directed_claim: true` is the writing client's word that the user directed the
write, nothing more. `asserting_client_id` names the writing OAuth client to a local
reader only; a remote client always reads `null` there. Only the operator confirms a
client fact (`records.associations.confirm`, `issues.memberships.confirm`,
`issues.project_links.confirm`): no client, flag or field can.

## What a client may revise

A client may end, correct, contest, reinstate, void or retime facts the user has never
confirmed, its own or another client's. A fact the user confirmed at any revision is
closed to clients, with 1 exception: a client may contest an active confirmed semantic
link once, with an exact `contradicts` passage; after that only the user writes it. A
client that disagrees with a confirmed membership reports it to the user.

## Bounds and replays

- Each OAuth client may commit at most 120 lineage writes an hour and 1000 a day, and all
  clients of the Principal together 2000 a day; past a bound the write answers
  `rate_limited` / `lineage_write_budget` and writes nothing. Refused writes and replays
  cost nothing.
- Through the remote MCP surface you never send an `idempotency_key`: the server derives
  one from your client and the payload, so resending the same request replays its first
  answer (`replayed: true`). To record a new fact after ending an identical one, change
  the payload (for example its evidence).

## The compact facade: call shape

A client connected through the compact facade sees 4 tools at most: `my_pa.describe`,
`my_pa.read`, `my_pa.write` and `my_pa.operator`. Lineage writes are `write` kind,
lineage reads `read` kind, and the operator-only names (close, reopen, the 3 confirms,
backfill) are never published to a remote client.

1. Call `my_pa.describe` to find a capability and read its exact remote input schema.
2. Call `my_pa.read` or `my_pa.write` with `{"capability": <name>, "arguments": <document>}`,
   where the document is `{"payload": {...}}` as that schema states: **no**
   `idempotency_key`, purpose or provenance field (the server derives the key, the purpose
   and the provenance).

Each line below is the params of one MCP `tools/call`.

Committing a link with evidence: find the writes, read the assert schema, then commit
that the Commitment originated from an exact passage of a note version the user told you
about:

```json
{"name": "my_pa.describe", "arguments": {"feature": "lineage", "kind": "write"}}
{"name": "my_pa.describe", "arguments": {"capability": "records.associations.assert"}}
{"name": "my_pa.write", "arguments": {"capability": "records.associations.assert", "arguments": {"payload": {"relation_type": "originated_from", "from_record": {"family": "commitment", "record_id": "cmt_EXAMPLE0001"}, "to_record": {"family": "meeting_note_version", "record_id": "mnote_EXAMPLE0001"}, "evidence_anchors": [{"family": "meeting_note_version", "root_id": "mtg_EXAMPLE0001", "version_kind": "immutable_version", "version_id": "mnote_EXAMPLE0001", "source_sha256": "76882f6bd444bba13fb8da1a52a98fe551eb82ad1c49738bb60077e4dea86f59", "passage_start_cp": 120, "passage_end_cp": 184, "passage_sha256": "2f700a1e53741668269d27af061342fbb1ee756ff93670c800ddbda5de8e0ba1", "role": "origin"}], "user_directed": true}}}}
```

A lineage-aware search: search Tasks, then read what recorded lineage relates to the
hits, mapping each hit's `task_id` to a seed `{"family": "task", "record_id": <task_id>}`:

```json
{"name": "my_pa.read", "arguments": {"capability": "tasks.search", "arguments": {"payload": {"query": "crane permit"}}}}
{"name": "my_pa.read", "arguments": {"capability": "records.lineage.related", "arguments": {"payload": {"seeds": [{"family": "task", "record_id": "tsk_EXAMPLE0001"}, {"family": "task", "record_id": "tsk_EXAMPLE0002"}], "max_depth": 2, "acceptance_bases": ["user_confirmed", "client_identified"]}}}}
```

`records.lineage.related` answers each related record with its depth, the seeds that
reached it and the Issues it was reached under, each link with its exact evidence and
label, `complete_state` and `qualifiers` (what the answer can claim), and
`related_sha256`. Pass `acceptance_bases: ["client_identified"]` to list unreviewed client
facts around the seeds; `issues.closure_readiness` lists an Issue's gaps (blocked members,
stale evidence, contested links and `unreviewed_links`).

## Reproducible report references

A read at an explicit `known_at` (an instant no later than the answer's `known_at`)
reproduces the same facts and the same `related_sha256` while visibility, native records
and evidence availability are unchanged. To cite lineage in a report, pin `known_at` from
the answer you used and record the seeds, filters and `related_sha256` with it; the server
recomputes and records whether they still agree when the report is committed. A report
should say plainly that `client_identified` links are client-identified and unreviewed,
and that `user_directed_claim` is a claim.

Concretely, a synthesizer, reporter or morning-brief artifact cites the read under the
reserved `structured_content` key `lineage_context_ref` with exactly these keys:
`block_schema_version` (the integer 1), `seeds`, `max_depth`, `acceptance_bases` and
`relation_types` as the read was made (list every relation when the read used the
default), `known_at` (the answer's, `YYYY-MM-DDTHH:MM:SS.ffffffZ`) and `related_sha256`.
A collector or researcher artifact may not carry it, and a malformed block is refused as
`invalid_request` / `structured_content`. The `reports.commit` answer is unchanged: what
the server found (`verified_at_commit`, `changed_since_read`, `recompute_failed` or
`not_attempted`), its own digest and its counts of links by label and of claims are in the
artifact's `reports.manifest`, which a remote reader can read in full only while it holds
a `records.lineage.related` grant and sees the seeds' families and every family the
committer could see when the server recomputed the read (all 7 lineage families for a
report committed locally); a downstream report inherits that requirement.

## Schedule scenarios and schedule lineage

Schedule Scenarios S6-3 ([contract](../architecture/schedule-scenarios-contract.md)
sections 9.4 and 15.12.5; `chatllm-data-v13`) is served only while both
`MY_PA_SCHEDULE_ENABLED` and `MY_PA_SCHEDULE_SCENARIOS_ENABLED` are on; otherwise every
scenario name is `unsupported` and the 6 schedule lineage families are withheld.

- **Scenarios.** Create a scenario version for a what-if, an updated forecast or a
  simulation input (`schedule_scenarios.create`, `schedule_scenario_versions.create`);
  run the server CPM on a version (`schedule_cpm_runs.create`); record a Monte Carlo or
  sensitivity result **you** computed as a client-asserted output
  (`schedule_scenario_outputs.record`). The server never runs a simulation for you.
- **Commit schedule lineage.** Commit scenario and schedule lineage records when you
  identify a relationship (a scenario `concerns` an Issue, a Constraint `delays` an
  activity, a Task `mitigates` a Constraint) or when the user instructs you, citing exact
  evidence for `delays` and `mitigates` (at least one exact-version `corroborates`
  anchor). Use those records when you search, report and suggest. Lineage needs no
  operator attestation, but a `client_identified` link holds an Issue's close until the
  operator confirms it.
- **Labels.** Never present `MODEL_PROPOSED` (`trust: "model_proposed"`) as
  "AI-generated": it means the server did not verify the logic. Scenario, CPM and output
  data are non-authoritative and never reportable (`reportable: false`); they never enter
  certified Program reporting.
- **Baselines.** A baseline proposal (`schedule_baselines.propose`) is not a baseline.
  Only the operator approves, rejects, revokes or sets the governing baseline, and
  revocation is final for its publication. Use `schedule_series.current` (not
  `latest_update`) for the current standard update.
- **Lineage reads.** A schedule node of `records.lineage` or `records.lineage.related`
  carries a `schedule` summary (its labels and a few fields, never a name or client text).
  A lineage or related read never expands through a schedule virtual edge (they are
  emitted only between records already in the answer), unlike `meeting_note_version_of`,
  which is traversed and emitted when either endpoint is reached — reach a Scenario's
  versions or a Baseline's publication through the plane reads
  (`schedule_scenarios.read`, `schedule_baselines.read`).
- **Size.** A request is limited to 762,288 bytes in all (`MAX_REQUEST_BYTES`), so a change
  set is split across versions and an output document must stay under about 740 KiB (a
  criticality or Monte Carlo output of a network above roughly 10,000 activities may not
  fit).
