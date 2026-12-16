"""WP-PDI-14: the one association and evidentiary-authority policy point.

Every surface that serves a project document -- `project_documents.search`,
`.read`, `.content_search` (lexical, semantic, hybrid), `.family`, `.related`,
`.changes`, the mirrored-original reference each of them carries, and through
them `knowledge.semantic_search`'s project document kind, `context.prepare`'s
project document plane, the meeting prep planner and any SCI consumer --
reaches documents only through `application.project_document_reads.ProjectDocumentReads`,
and `ProjectDocumentReads` builds exactly one `AssociationPolicy` per call and
passes every document it is about to serve through it. Nothing else decides
association; an architecture guard
(`tests/architecture/test_pdi_association_policy_point.py`) fails if a PDI read
surface serves documents without this module, or if any module outside the
reads re-implements the decision.

The rules are `domain.project_documents.association` (record, precedence,
serving, labels, ranking hook). This module only loads the live decisions for
the documents at hand -- through the read repository, partitioned by the
Principal and the subject project like every catalog read -- resolves them, and
counts what it excluded.

**Never widens.** The policy is applied to documents the subject project's own
scoped, guarded reads already produced. It can drop (`unrelated`) or label a
document; it never adds one, never reads another project's catalog and never
consults another project's grants. A record of another project that lists the
subject in `other_projects` only labels a document the subject's own catalog
already serves.

Logs are counts only (`log_counts`): the surface, how many documents were
resolved, excluded and labelled. Never an id, path, name or text.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Final

from my_pa.contracts.ports import ProjectDocumentReadRepository
from my_pa.domain.project_documents.association import (
    DEFAULT,
    POLICY_VERSION,
    AssociationClass,
    AssociationRecord,
    Authority,
    DecidedBy,
    Effective,
    ProposalInput,
    Scope,
    heads,
    path_matches,
    path_rule_excludes,
    path_rule_grants_control,
    rank,
    resolve,
)
from my_pa.domain.project_documents.authority_scope import (
    NOTHING,
    SCOPE_AREAS,
    SCOPE_VOCABULARY_VERSION,
    ScopeResolution,
    passage_scope,
)

__all__ = [
    "AssociationPolicy",
    "association_fields",
    "association_status",
    "excluded_document",
    "under_prefix",
]

_LOGGER: Final = logging.getLogger("my_pa.pdi.association")

type _Key = tuple[str, str]


class AssociationPolicy:
    """One subject project's association decisions for one read call."""

    def __init__(
        self,
        repository: ProjectDocumentReadRepository,
        *,
        principal_id: str,
        project_id: str,
        request: ScopeResolution | None = None,
    ) -> None:
        self._repository = repository
        #: WP-PDI-18: the call's request scope (`None`: no request text, `unknown`).
        self._request = request
        self._principal = principal_id
        self._project = project_id
        self._records: dict[_Key, list[AssociationRecord]] = {}
        self._rules: list[AssociationRecord] | None = None
        self._paths: dict[_Key, str | None] = {}
        #: WP-PDI-16 (N3): each version's own path, so a version is judged by a
        #: path rule at the path it had, not the item's current one.
        self._version_paths: dict[tuple[str, str, str], str | None] = {}
        self._resolved: dict[tuple[str, str, str | None], Effective] = {}
        self._excluded: set[tuple[str, str, str | None]] = set()
        self._labelled: set[tuple[str, str, str | None]] = set()
        self._may_exclude: bool | None = None

    @property
    def project_id(self) -> str:
        return self._project

    @property
    def request(self) -> ScopeResolution | None:
        """WP-PDI-18: the request scope every association of this call is served under."""
        return self._request

    def in_passage(
        self, effective: Effective, text: str | None, *, name: str | None, path: str | None
    ) -> Effective:
        """WP-PDI-18: `effective` served with one passage (its terms and its
        document's role narrow a scoped record further; `authority_scope`)."""
        if not effective.authority_scope:
            return effective
        return effective.in_context(self._request, passage_scope(text, name=name, path=path))

    # --- loading -------------------------------------------------------------------

    def _load(self, keys: Iterable[_Key]) -> None:
        wanted = sorted({key for key in keys if key not in self._records})
        if not wanted and self._rules is not None:
            return
        found = self._repository.association_heads(self._principal, self._project, wanted)
        rules: list[AssociationRecord] = []
        for key in wanted:
            self._records[key] = []
        for record in found:
            target = record.target
            if target.scope is Scope.PATH_RULE:
                if record.project_id == self._project:
                    rules.append(record)
                continue
            key = (target.drive_id, target.item_id or "")
            if key in self._records:
                self._records[key].append(record)
        if self._rules is None:
            self._rules = rules

    def _path(self, key: _Key, path: str | None, source_etag: str | None = None) -> str | None:
        if path is not None:
            return path
        if source_etag is not None:
            version = (key[0], key[1], source_etag)
            if version not in self._version_paths:
                found_version = self._repository.version_paths(
                    self._principal, self._project, [version]
                )
                self._version_paths[version] = found_version.get(version)
            if self._version_paths[version] is not None:
                return self._version_paths[version]
        if key not in self._paths:
            found = self._repository.item_paths(self._principal, self._project, [key])
            self._paths[key] = found.get(key)
        return self._paths[key]

    def prepare(self, refs: Iterable[tuple[str, str, str | None, str | None]]) -> None:
        """Load the decisions (and, only when a path rule exists, the paths) of `refs`."""
        listed = list(refs)
        self._load((drive, item) for drive, item, _, _ in listed)
        if self._rules:
            versions = sorted(
                {
                    (drive, item, etag)
                    for drive, item, etag, path in listed
                    if path is None
                    and etag is not None
                    and (drive, item, etag) not in self._version_paths
                }
            )
            if versions:
                found_versions = self._repository.version_paths(
                    self._principal, self._project, versions
                )
                for version in versions:
                    self._version_paths[version] = found_versions.get(version)
            missing = sorted(
                {
                    (drive, item)
                    for drive, item, etag, path in listed
                    if path is None
                    and (drive, item) not in self._paths
                    and (etag is None or self._version_paths.get((drive, item, etag)) is None)
                }
            )
            if missing:
                found = self._repository.item_paths(self._principal, self._project, missing)
                for key in missing:
                    self._paths[key] = found.get(key)
        for drive, item, _, path in listed:
            if path is not None:
                self._paths.setdefault((drive, item), path)

    # --- deciding --------------------------------------------------------------------

    def effective(
        self, drive_id: str, item_id: str, source_etag: str | None, path: str | None = None
    ) -> Effective:
        """The effective association of one item version (`resolve`)."""
        cached = self._resolved.get((drive_id, item_id, source_etag))
        if cached is not None:
            return cached.in_context(self._request)
        key = (drive_id, item_id)
        if key not in self._records or self._rules is None:
            self.prepare([(drive_id, item_id, source_etag, path)])
        rules = self._rules or []
        live = [*self._records.get(key, []), *rules]
        found = (
            DEFAULT
            if not live
            else resolve(
                self._project,
                live,
                drive_id=drive_id,
                item_id=item_id,
                source_etag=source_etag,
                path=self._path(key, path, source_etag) if rules else path,
            )
        )
        self._resolved[(drive_id, item_id, source_etag)] = found
        return found.in_context(self._request)

    def screen[T](
        self,
        found: Sequence[T],
        ref: Callable[[T], tuple[str, str, str | None, str | None]],
    ) -> list[tuple[T, Effective]]:
        """`found` without its `unrelated` documents, each with its association.

        The order is kept (`order` applies the ranking hook). Every excluded
        document version is counted once (`excluded`), never raised.
        """
        refs = [ref(entry) for entry in found]
        self.prepare(refs)
        kept: list[tuple[T, Effective]] = []
        for entry, (drive, item, etag, path) in zip(found, refs, strict=True):
            effective = self.effective(drive, item, etag, path)
            if not effective.served:
                self._excluded.add((drive, item, etag))
                continue
            if effective.label is not None:
                self._labelled.add((drive, item, etag))
            kept.append((entry, effective))
        return kept

    def hides(
        self, drive_id: str, item_id: str, source_etag: str | None, path: str | None = None
    ) -> bool:
        """Whether one document version is withheld from this project (`unrelated`).

        For the aggregates and summaries a read computes over documents it does
        not itself list (family summaries, relation endpoints): a hidden
        version is counted as excluded, never labelled.
        """
        effective = self.effective(drive_id, item_id, source_etag, path)
        if effective.served:
            return False
        self._excluded.add((drive_id, item_id, source_etag))
        return True

    def may_exclude(self) -> bool:
        """Whether any live decision could exclude a document of this project.

        `False` (the common case) lets a read keep a SQL aggregate as it is: no
        document is `unrelated`, so the visible rows are all the rows.
        """
        if self._may_exclude is None:
            self._may_exclude = any(
                _excludes(record, self._project)
                for record in heads(
                    self._repository.association_heads(self._principal, self._project, None)
                )
            )
        return self._may_exclude

    def exclusion_candidates(self) -> list[tuple[str, str]] | None:
        """WP-PDI-16 (R4): the only items a live decision could make `unrelated`.

        The (drive, item) targets of the live item and version heads that could
        exclude (this project's own, or another project's naming this one).
        `None` when an excluding path rule exists: it can reach any item.
        """
        found: set[tuple[str, str]] = set()
        for record in heads(
            self._repository.association_heads(self._principal, self._project, None)
        ):
            if not _excludes(record, self._project):
                continue
            if record.target.scope is Scope.PATH_RULE:
                return None
            found.add((record.target.drive_id, record.target.item_id or ""))
        return sorted(found)

    def admit(
        self, drive_id: str, item_id: str, source_etag: str | None, path: str | None = None
    ) -> Effective | None:
        """One document's association, or `None` (counted) when it is not served."""
        kept = self.screen([(drive_id, item_id, source_etag, path)], lambda ref: ref)
        return kept[0][1] if kept else None

    @staticmethod
    def order[T](
        kept: Sequence[tuple[T, Effective]], score: Callable[[T], float]
    ) -> list[tuple[T, Effective]]:
        """The ranking hook: authority breaks score ties (`association.rank`).

        Stable, and only within one page: a cursor is always the page's last
        *read* position, so the hook never loses or repeats a row.
        """
        return sorted(kept, key=lambda pair: (-score(pair[0]), rank(pair[1])))

    @property
    def excluded(self) -> int:
        """Distinct document versions this call did not serve (`unrelated`)."""
        return len(self._excluded)

    @property
    def labelled(self) -> int:
        """Distinct document versions this call served with a label."""
        return len(self._labelled)

    def block(self) -> dict[str, object]:
        """The `association_policy` block of an answer: version and counts only."""
        return {
            "version": POLICY_VERSION,
            "excluded_unrelated": self.excluded,
            "labelled": self.labelled,
            # WP-PDI-18: the resolved request scope and its basis (vocabulary words only).
            "request_scope": (NOTHING if self._request is None else self._request).document(),
        }

    def log_counts(self, surface: str) -> None:
        """One sanitized counts-only log line (module doc)."""
        if self.excluded or self.labelled:
            _LOGGER.info(
                "pdi association policy surface=%s resolved=%d excluded=%d labelled=%d",
                surface,
                len(self._resolved),
                self.excluded,
                self.labelled,
            )


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def association_status(
    repository: ProjectDocumentReadRepository, *, principal_id: str, project_id: str
) -> dict[str, object]:
    """PLAT-18: the project's association layer, counts and one instant only.

    * `decisions`: the live decisions recorded for this project, by class and
      by decider (revocations and proposals apart), and the last decision time;
    * `proposals_pending`: live proposals for items no owner or operator
      decision covers;
    * `current_items`: every current item by its effective class, with the
      default counted as `defaulted` (it is also `primary`);
    * `policy_exclusions`: current items the policy blocks from serving
      (`unrelated`): exclusions, never errors;
    * `inherited`: live records of *other* projects that list this project in
      `other_projects` (by class, as they apply here), and how many current
      items are decided by one (`current_items.inherited`). The subject's own
      decisions always win over them (`association.resolve`).
    """
    live = repository.association_heads(principal_id, project_id, None)
    direct = [record for record in heads(live) if record.project_id == project_id]
    inherited: Counter[str] = Counter()
    for record in heads(live):
        if record.project_id == project_id or record.revoked:
            continue
        if record.decided_by is DecidedBy.PROPOSAL:
            continue
        for other in record.other_projects:
            if other.project_id == project_id:
                inherited[other.association_class.value] += 1
    by_class: Counter[str] = Counter()
    by_decider: Counter[str] = Counter()
    by_area: Counter[str] = Counter()
    controlling = Counter({"scoped": 0, "unscoped": 0})
    revoked = 0
    pending = 0
    decided_items = {
        (record.target.drive_id, record.target.item_id)
        for record in direct
        if record.decided_by in (DecidedBy.OWNER, DecidedBy.OPERATOR) and not record.revoked
    }
    # Corrective cycle 1 (B-5) and 2: the rollback checklist. A release before
    # WP-PDI-18 ignores `authority_scope`, so every live scoped record granting
    # `controlling` (to this project, or to another through `other_projects`)
    # would be controlling for every question. Records of other projects that
    # grant this project controlling are listed too.
    checklist = [
        record
        for record in heads(live)
        if record.authority_scope
        and not record.revoked
        and record.decided_by is not DecidedBy.PROPOSAL
        and (
            (record.project_id == project_id and record.authority is Authority.CONTROLLING)
            or any(
                other.authority is Authority.CONTROLLING
                and (record.project_id == project_id or other.project_id == project_id)
                for other in record.other_projects
            )
        )
    ]
    exclusions = [
        record
        for record in direct
        if record.target.scope is Scope.PATH_RULE
        and not record.revoked
        and path_rule_excludes(record.association_class, record.authority)
    ]
    controlling_rules = [
        record
        for record in direct
        if record.target.scope is Scope.PATH_RULE
        and not record.revoked
        and path_rule_grants_control(record.authority, record.other_projects)
    ]
    last: datetime | None = None
    for record in direct:
        last = record.decided_at if last is None else max(last, record.decided_at)
        if record.decided_by is DecidedBy.PROPOSAL:
            if (record.target.drive_id, record.target.item_id) not in decided_items:
                pending += 1
            continue
        if record.revoked:
            revoked += 1
            continue
        assert record.association_class is not None  # noqa: S101
        by_class[record.association_class.value] += 1
        by_decider[record.decided_by.value] += 1
        for area in record.authority_scope:
            by_area[area] += 1
        if record.authority is Authority.CONTROLLING:
            controlling["scoped" if record.authority_scope else "unscoped"] += 1
    effective: Counter[str] = Counter()
    defaulted = 0
    via_inherited = 0
    total = repository.current_item_count(principal_id, project_id)
    if live:
        policy = AssociationPolicy(repository, principal_id=principal_id, project_id=project_id)
        rules = any(
            record.target.scope is Scope.PATH_RULE and record.project_id == project_id
            for record in live
        )
        # WP-PDI-16 (N6): without a path rule only the items a record names can
        # differ from the default; every other current item is counted in bulk
        # from one indexed count. A path rule can reach any item: all are read.
        decided = (
            None
            if rules
            else sorted(
                {
                    (record.target.drive_id, record.target.item_id or "")
                    for record in live
                    if record.target.scope is not Scope.PATH_RULE
                }
            )
        )
        current = repository.current_item_versions(principal_id, project_id, decided)
        policy.prepare((d, i, e, p) for d, i, e, p in current)
        for drive, item, etag, path in current:
            found = policy.effective(drive, item, etag, path)
            effective[found.association_class.value] += 1
            defaulted += 1 if found.defaulted else 0
            via_inherited += 1 if found.via_project is not None else 0
        rest = total - len(current)
        if rest > 0:
            effective[DEFAULT.association_class.value] += rest
            defaulted += rest
    else:
        effective[DEFAULT.association_class.value] = total
        defaulted = total
    return {
        "policy_version": POLICY_VERSION,
        "decisions": {
            "live_by_class": dict(sorted(by_class.items())),
            "live_by_decided_by": dict(sorted(by_decider.items())),
            "revoked_slots": revoked,
            "last_decision_utc": _iso(last),
        },
        "proposals_pending": pending,
        # WP-PDI-18: live decisions by scope area, and how many controlling
        # decisions are scoped (controlling only within their areas) or not.
        "scopes": {
            "vocabulary": SCOPE_VOCABULARY_VERSION,
            "live_by_area": {area: by_area[area] for area in SCOPE_AREAS if by_area[area]},
            "scoped_records": sum(
                1 for record in direct if record.authority_scope and not record.revoked
            ),
            "controlling": dict(controlling),
            # Corrective cycle 1 (B-5): the rollback checklist. A release before
            # WP-PDI-18 ignores `authority_scope` and would serve each of these as
            # controlling for every question: supersede each to `supporting`
            # (runbook section 17, Rollback) before redeploying one.
            "scoped_controlling_records": [
                {
                    "record_id": record.record_id,
                    "project_id": record.project_id,
                    "scope": record.target.scope.value,
                    "drive_id": record.target.drive_id,
                    "item_id": record.target.item_id,
                    "source_etag": record.target.source_etag,
                    "decided_by": record.decided_by.value,
                    "authority_scope": list(record.authority_scope),
                }
                for record in checklist
            ],
            "warnings": ["scoped_controlling_records_widen_on_rollback"] if checklist else [],
        },
        # Corrective cycle 2 (owner decision D1): no new path rule may hide or
        # downgrade documents; one stored before is still served and reported.
        "path_rules": {
            "live": sum(1 for r in direct if r.target.scope is Scope.PATH_RULE and not r.revoked),
            "live_exclusions": [r.record_id for r in exclusions],
            "live_controlling": [r.record_id for r in controlling_rules],
            "warnings": [
                *(["path_rule_exclusions_live"] if exclusions else []),
                *(["path_rule_controlling_live"] if controlling_rules else []),
            ],
        },
        "current_items": {
            "total": total,
            "by_class": dict(sorted(effective.items())),
            "defaulted": defaulted,
            "inherited": via_inherited,
        },
        "inherited": {
            "live_records": sum(inherited.values()),
            "live_by_class": dict(sorted(inherited.items())),
        },
        "policy_exclusions": {"served_blocked_items": effective.get("unrelated", 0)},
    }


def _excludes(record: AssociationRecord, project_id: str) -> bool:
    """Whether a live head could make a document `unrelated` for `project_id`."""
    if record.revoked or record.decided_by is DecidedBy.PROPOSAL:
        return False
    if record.project_id == project_id:
        return record.association_class is AssociationClass.UNRELATED
    return any(
        other.project_id == project_id and other.association_class is AssociationClass.UNRELATED
        for other in record.other_projects
    )


def excluded_document(effective: Effective) -> dict[str, object]:
    """The minimal association an excluded read discloses (its class only)."""
    return {
        "association_class": effective.association_class.value,
        "policy_version": POLICY_VERSION,
    }


def association_fields(effective: Effective) -> Mapping[str, object]:
    """The fields every served PDI result carries (`association` block)."""
    return {"association": effective.document()}


def under_prefix[T: ProposalInput](entries: Iterable[T], drive_id: str, prefix: str) -> list[T]:
    """Corrective cycle 2 (owner decision D1): the entries on `drive_id` whose path
    lies under `prefix`, matched exactly as a path rule matches (`path_matches`),
    for `propose --path-prefix`, which only proposes per document."""
    return [
        entry
        for entry in entries
        if entry.drive_id == drive_id and path_matches(prefix, entry.path)
    ]
