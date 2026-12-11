# Project Document Intelligence admission (WP-PDI-1)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. Applying migration `02b6d8252972`, registering a project and
turning the step on are operator steps; this document authorizes none of them.

## 1. What it does

The producer publishes immutable INDEX and ENRICHMENT generations (PDI-PUB
v1.0.0) into the `mcp` files workspace under a registered project root, then
commits one small current pointer per kind (`<KIND>/CURRENT/publication.json`).
With `MY_PA_PDI_ADMISSION_ENABLED=true`, every `MY_PA_PDI_ADMISSION_POLL_SECONDS`
the `cycles` plane runs one bounded, **model-free** pass. For each enabled
(registration, kind) unit, INDEX first, the pass:

* `stat`s the pointer. If no pointer exists, the unit is `not_published`, which is
  never a deletion. If the pointer's version and publication are the ones already
  admitted, the unit is a no-op and reads nothing.
* needs two polls that see the same pointer size and version token. A unit whose
  last failure was on this same pointer version (an internal error included)
  waits out its exponential backoff. A new pointer version is attempted at once.
  A pointer that is a symlink or under one is `pointer_unsafe`; one over 64 KiB is
  `pointer_too_large`.
* reads the root registry, the pointer, the envelope, the generation's registry
  copy and every artifact. Each read is version-pinned, size-bounded and hashed
  outside the database, and the contract's checks are applied in full. An
  artifact whose length differs from its envelope is `artifact_corrupt` before it
  is read, and one unit reads at most 512 MiB in all (`publication_too_large`).
  A field longer than the catalog stores is `field_too_long`; a NUL is
  `invalid_field`.
* handles a missing dependency (an empty database). An ENRICHMENT names its exact
  INDEX dependency. If that INDEX is not yet admitted, it is validated and admitted
  `dependency_only`: it moves no head, no presence and no projection.
* promotes in one transaction:
  * the head is moved by compare-and-swap;
  * a generation older than the active one is refused;
  * the pointer is rechecked just before the flip;
  * item presence moves;
  * the active ENRICHMENT is re-joined against the active INDEX;
  * the current projection is rebuilt.

  After commit, the pointer is `stat`ed again. If it moved, the unit is recorded
  `pending_reason = pointer_advanced`.

Tables live in schema `knowledge`:

* `project_document_registrations`
* `project_document_kind_states`
* `project_document_admissions`
* `project_document_heads`
* `project_document_observations`
* `project_document_items`
* `project_document_enrichment_rows`
* `project_document_current`

Only `current_content` and `current_path_fallback` enrichment rows reach
`project_document_current`. WP-PDI-1 exposes no MCP capability: WP-PDI-3 does that.

## 2. Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `MY_PA_PDI_ADMISSION_ENABLED` | `false` | the step's switch; needs no model |
| `MY_PA_PDI_ADMISSION_POLL_SECONDS` | `900` | poll interval (60..86400); also the backoff base |
| `MY_PA_PDI_ADMISSION_MAX_UNITS` | `20` | (project, kind) units per pass |
| `MY_PA_PDI_ADMISSION_MAX_ARTIFACT_BYTES` | `134217728` | the largest single artifact read |
| `MY_PA_PDI_ADMISSION_MAX_UNIT_BYTES` | `536870912` | bytes one unit reads per pass (1 MiB..8 GiB); a CONTENT chain over it is admitted as its oldest prefix that fits |
| `MY_PA_PDI_ADMISSION_MAX_CHAIN_DEPTH` | `1024` | unadmitted CONTENT generations one chain walk resolves (1..100000) |
| `MY_PA_PDI_ADMISSION_CONTENT_GENERATIONS_PER_PASS` | `16` | CONTENT generations one pass admits (1..1000); a longer pending chain converges over several passes (`content_advanced`) |

The step uses the same files workspace settings as the other cycles steps. A
misconfigured root disables only this step and logs `pdi_admission.disabled`.

## 3. Operator CLI

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_documents register \
    --project-id prj_... --root <project root>/DOCUMENT_INTELLIGENCE --expected-database my_pa
PYTHONPATH=src python -m my_pa.bootstrap.project_documents enable  --project-id prj_... --kind index --expected-database my_pa
PYTHONPATH=src python -m my_pa.bootstrap.project_documents enable  --project-id prj_... --kind enrichment --expected-database my_pa
PYTHONPATH=src python -m my_pa.bootstrap.project_documents run     --expected-database my_pa
PYTHONPATH=src python -m my_pa.bootstrap.project_documents status  --project-id prj_...
PYTHONPATH=src python -m my_pa.bootstrap.project_documents retry   --project-id prj_... --kind enrichment --expected-database my_pa
PYTHONPATH=src python -m my_pa.bootstrap.project_documents disable --project-id prj_... --kind enrichment --expected-database my_pa
```

* `register` refuses with `not_found` (not the operator's project) or
  `invalid_root`. It also refuses `registry_project_mismatch` or
  `registry_root_mismatch` when the registry names another project or root.
* After a producer registry revision, admission fails with `registry_changed`.
  Re-run `register` to accept the new registry.
* `run` prints counts only. It refuses `lock_held` while the cycle step holds the
  lock.
* Every write refuses `target_mismatch` unless `--expected-database` names the
  configured database.

## 4. Enable

1. Apply migration `02b6d8252972`. It is additive only.
2. Stage or confirm the producer's publication under the project root in the
   `mcp` workspace.
3. `register`, then `enable` both kinds.
4. Run `run` twice, a poll interval apart. The first run is the stability
   observation; the second admits.
5. Check that `status` shows both kinds `ready`.
6. Set `MY_PA_PDI_ADMISSION_ENABLED=true` on the cycle scheduler and recreate it.

## 5. Rollback

* To stop polling, set `MY_PA_PDI_ADMISSION_ENABLED=false` and recreate the
  scheduler. To stop one kind, run `disable`.
* Admissions are append-only. A bad generation is replaced by the producer
  committing a newer pointer. There is no operator rollback path. A pointer
  naming a generation older than the active one is history only (PDI-PUB
  section 9): that generation is stored `dependency_only`, no head moves, and
  `status` reports the kind `superseded` until the producer commits a new
  pointer version. Nothing is retried or re-read for that pointer version.
* Migration downgrade refuses (`restrict_violation`) while any registration
  exists. Deleting the registrations is an explicit operator decision that
  discards the catalog.
