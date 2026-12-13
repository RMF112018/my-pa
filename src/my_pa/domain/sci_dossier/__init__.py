"""Strategic Construction Intelligence (SCI-WP09 slice 1): frontier dossier and analysis contract.

Pure value types and decision functions for SCI-R047 to SCI-R049: the dossier
a client may be shown about one situation revision, its disclosure
classification and redaction per client class, and the contract a frontier
client's analysis must meet. Nothing here is stored, served, granted, enabled
or wired: no capability, table, service, switch, network or model call exists.
Normative text: SCI-PLAT v1.0.0 (SCI-R047 to SCI-R049) in the `mcp` feature
folder `SDCR/30-Features/Strategic Construction Intelligence/`. Design:
`docs/decisions/ADR-025-sci-native-fit.md` decision 9 (one shared typed read,
no client report kind) and the SCI-WP09 row of
`docs/plans/sci/SCI-WP01-integration-map.md`.

Modules:

* `vocabulary`: closed tokens, bounds, the refusal type;
* `document`: the dossier document, claim lines, evidence handles, receipts,
  gaps and the canonical digest;
* `disclosure`: client policies (one remote policy for ChatLLM, ChatGPT, Grok
  and Claude), section authorization and monotone redaction;
* `analysis`: the analysis request and the response validation.

Reuses, read-only: the WP-CITE citation builder and bare-id detector
(`my_pa.domain.common.citation`), the ADR-014 canonical JSON
(`my_pa.domain.lineage.canonical`), the SCI-WP03 situation types and
vocabulary helpers (`my_pa.domain.sci_situations`), the SCI-WP02
`HISTORICAL_VERSION_UNAVAILABLE` answer (`my_pa.domain.sci_sources.capabilities`)
and the SCI-WP04 calculation receipt (`my_pa.domain.sci.receipt`). No
database, IO, clock, randomness, environment, `float` or model call. Callers
import the submodules.
"""
