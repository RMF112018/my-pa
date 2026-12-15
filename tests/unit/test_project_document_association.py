"""WP-PDI-14: the association and evidentiary-authority rules (pure domain).

Precedence, the default, version scope, path rules declared as data, labels,
the ranking hook, chain heads, validation, the decisions file, the
deterministic proposals, the citation label, the context split and the
violation classes. Every id, path and name here is SYNTHETIC.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Final

import pytest

from my_pa.domain.project_documents.association import (
    DEFAULT,
    IMPORT_SCHEMA,
    AssociationClass,
    AssociationError,
    AssociationRecord,
    Authority,
    BasisRef,
    DecidedBy,
    OtherProject,
    ProjectMarkers,
    ProposalInput,
    Scope,
    Target,
    heads,
    load_import,
    path_matches,
    propose,
    rank,
    record_id_for,
    resolve,
    same_decision,
    slot_key,
    validate,
)
from my_pa.domain.project_documents.benchmark import (
    AssociationExpectation,
    ExpectedHit,
    ObservedHit,
    ViolationKind,
    classify_violations,
)
from my_pa.domain.project_documents.citation import document_citation, passage_citation
from my_pa.domain.project_documents.context_evidence import (
    MAX_REFERENCE_ENTRIES,
    EvidenceBudget,
    merge_hits,
)

PROJECT: Final = "prj_assocsubject01"
SIBLING: Final = "prj_assocsibling01"
THIRD: Final = "prj_assocthirdpr01"
DRIVE: Final = "b!synthetic-team"
T0: Final = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

A: Final = AssociationClass
U: Final = Authority


def _record(
    klass: AssociationClass | None,
    authority: Authority | None,
    *,
    decided_by: DecidedBy = DecidedBy.OWNER,
    scope: Scope = Scope.ITEM,
    item: str | None = "I-1",
    etag: str | None = None,
    prefix: str | None = None,
    project: str = PROJECT,
    others: tuple[OtherProject, ...] = (),
    supersedes: str | None = None,
    at: datetime = T0,
    qualifier: str | None = None,
) -> AssociationRecord:
    target = Target(scope, DRIVE, item, etag, prefix)
    slot = slot_key(project, decided_by, target)
    return validate(
        AssociationRecord(
            record_id=record_id_for(slot, supersedes, at),
            project_id=project,
            target=target,
            association_class=klass,
            authority=authority,
            authority_qualifier=qualifier,
            other_projects=others,
            decided_by=decided_by,
            actor_id="synthetic-owner",
            decided_at=at,
            supersedes=supersedes,
        )
    )


def _rule(klass: AssociationClass, authority: Authority, prefix: str) -> AssociationRecord:
    return _record(
        klass, authority, decided_by=DecidedBy.RULE, scope=Scope.PATH_RULE, item=None, prefix=prefix
    )


def _resolve(
    records: list[AssociationRecord],
    *,
    project: str = PROJECT,
    item: str = "I-1",
    etag: str = "etag-1",
    path: str = "Team/Synthetic/Report.pdf",
) -> tuple[AssociationClass, Authority, bool]:
    found = resolve(project, records, drive_id=DRIVE, item_id=item, source_etag=etag, path=path)
    return found.association_class, found.authority, found.defaulted


# --- the default and the precedence ---------------------------------------------------------


def test_no_decision_is_the_default_primary_supporting() -> None:
    assert _resolve([]) == (A.PRIMARY, U.SUPPORTING, True)
    assert DEFAULT.served and DEFAULT.subject_evidence and DEFAULT.label is None
    assert not DEFAULT.controlling


def test_owner_beats_operator_beats_rule_whatever_the_scope() -> None:
    rule = _rule(A.UNRELATED, U.NONE, "Team/Synthetic")
    operator = _record(A.RELATED, U.REFERENCE_ONLY, decided_by=DecidedBy.OPERATOR)
    owner = _record(A.PRIMARY, U.CONTROLLING)
    operator_version = _record(
        A.EXTERNAL_REFERENCE,
        U.REFERENCE_ONLY,
        decided_by=DecidedBy.OPERATOR,
        scope=Scope.VERSION,
        etag="etag-1",
    )
    assert _resolve([rule]) == (A.UNRELATED, U.NONE, False)
    assert _resolve([rule, operator])[0] is A.RELATED
    assert _resolve([rule, operator, owner])[0] is A.PRIMARY
    # The decider ranks first: an owner's item decision beats an operator's version one.
    assert _resolve([operator_version, owner])[0] is A.PRIMARY
    # Order of the input never matters.
    assert _resolve([owner, operator, rule]) == _resolve([rule, owner, operator])


def test_within_a_decider_the_most_specific_scope_wins() -> None:
    item = _record(A.RELATED, U.REFERENCE_ONLY)
    version = _record(A.UNRELATED, U.NONE, scope=Scope.VERSION, etag="etag-1")
    assert _resolve([item, version])[0] is A.UNRELATED
    # The version decision binds that version only.
    assert _resolve([item, version], etag="etag-2")[0] is A.RELATED


def test_the_longest_path_rule_wins_and_rules_match_whole_segments() -> None:
    broad = _rule(A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY, "Team")
    narrow = _rule(A.UNRELATED, U.NONE, "Team/Synthetic")
    assert _resolve([broad, narrow])[0] is A.UNRELATED
    assert _resolve([broad, narrow], path="Team/Other/x.pdf")[0] is A.EXTERNAL_REFERENCE
    # A prefix is a whole segment: `Team/Synth` is not `Team/Synthetic`.
    assert not path_matches("Team/Synth", "Team/Synthetic/x.pdf")
    assert path_matches("/Team/Synthetic/", "Team/Synthetic")
    # A path rule needs the path; without one it never applies.
    found = resolve(PROJECT, [narrow], drive_id=DRIVE, item_id="I-1", source_etag="e", path=None)
    assert found.defaulted


def test_proposals_and_revocations_never_decide() -> None:
    proposal = _record(A.UNRESOLVED, U.NONE, decided_by=DecidedBy.PROPOSAL)
    assert _resolve([proposal]) == (A.PRIMARY, U.SUPPORTING, True)
    first = _record(A.UNRELATED, U.NONE)
    revoked = _record(None, None, supersedes=first.record_id, at=T0 + timedelta(hours=1))
    assert _resolve([first])[0] is A.UNRELATED
    assert _resolve([first, revoked]) == (A.PRIMARY, U.SUPPORTING, True)


def test_supersession_keeps_only_the_chain_head() -> None:
    first = _record(A.RELATED, U.REFERENCE_ONLY)
    second = _record(
        A.PRIMARY, U.CONTROLLING, supersedes=first.record_id, at=T0 + timedelta(minutes=1)
    )
    assert heads([first, second]) == [second]
    assert _resolve([first, second])[:2] == (A.PRIMARY, U.CONTROLLING)
    assert first.slot == second.slot


def test_a_record_of_another_project_labels_only_the_projects_it_lists() -> None:
    record = _record(
        A.MULTI_PROJECT,
        U.CONTROLLING,
        others=(OtherProject(SIBLING, A.MULTI_PROJECT, U.SUPPORTING),),
    )
    found = resolve(SIBLING, [record], drive_id=DRIVE, item_id="I-1", source_etag="e", path=None)
    assert (found.association_class, found.authority) == (A.MULTI_PROJECT, U.SUPPORTING)
    assert found.via_project == PROJECT
    # A third project is not listed: the default.
    assert (
        resolve(THIRD, [record], drive_id=DRIVE, item_id="I-1", source_etag="e", path=None)
        == DEFAULT
    )
    # A record of the subject itself beats one derived from another project.
    own = _record(A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY, project=SIBLING)
    found = resolve(
        SIBLING, [record, own], drive_id=DRIVE, item_id="I-1", source_etag="e", path=None
    )
    assert found.association_class is A.EXTERNAL_REFERENCE and found.via_project is None


def test_the_subjects_own_decision_beats_any_inherited_one_whatever_the_decider() -> None:
    """F5 (cc1): own decisions of any decider beat records inherited from another project."""
    inherited_owner = _record(
        A.MULTI_PROJECT,
        U.CONTROLLING,
        others=(OtherProject(SIBLING, A.MULTI_PROJECT, U.CONTROLLING),),
        scope=Scope.VERSION,
        etag="e",
    )
    own_operator = _record(
        A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY, project=SIBLING, decided_by=DecidedBy.OPERATOR
    )
    own_rule = _record(
        A.RELATED,
        U.REFERENCE_ONLY,
        project=SIBLING,
        decided_by=DecidedBy.RULE,
        scope=Scope.PATH_RULE,
        item=None,
        prefix="Team",
    )

    def found(records: list[AssociationRecord]) -> tuple[AssociationClass, str | None]:
        got = resolve(
            SIBLING, records, drive_id=DRIVE, item_id="I-1", source_etag="e", path="Team/x.pdf"
        )
        return got.association_class, got.via_project

    # Another project's owner version record never overturns the subject's operator item one,
    assert found([inherited_owner, own_operator]) == (A.EXTERNAL_REFERENCE, None)
    # nor even the subject's own path rule (it cannot raise the authority either).
    assert found([inherited_owner, own_rule]) == (A.RELATED, None)
    # Inherited applies only with no own live decision: alone, or once the own one is revoked.
    assert found([inherited_owner]) == (A.MULTI_PROJECT, PROJECT)
    revoked = _record(
        None,
        None,
        project=SIBLING,
        decided_by=DecidedBy.OPERATOR,
        supersedes=own_operator.record_id,
        at=T0 + timedelta(hours=1),
    )
    assert found([inherited_owner, own_operator, revoked]) == (A.MULTI_PROJECT, PROJECT)


def test_same_decision_ignores_the_order_of_other_projects_and_basis() -> None:
    """N4: a reordered decisions file re-imports as unchanged."""
    one = OtherProject(SIBLING, A.MULTI_PROJECT, U.SUPPORTING)
    two = OtherProject(THIRD, A.RELATED, U.REFERENCE_ONLY)
    note, path = BasisRef("note", "a"), BasisRef("path", "Team/x")
    first = _record(A.MULTI_PROJECT, U.CONTROLLING, others=(one, two))
    second = _record(A.MULTI_PROJECT, U.CONTROLLING, others=(two, one))
    first = validate(_with_basis(first, (note, path)))
    second = validate(_with_basis(second, (path, note)))
    assert same_decision(first, second)
    third = validate(_with_basis(_record(A.MULTI_PROJECT, U.CONTROLLING, others=(one,)), ()))
    assert not same_decision(first, third)


def _with_basis(record: AssociationRecord, basis: tuple[BasisRef, ...]) -> AssociationRecord:
    return replace(record, basis=basis)


# --- labels, ranking, citations ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("klass", "authority", "qualifier", "label"),
    [
        (A.PRIMARY, U.CONTROLLING, None, None),
        (A.PRIMARY, U.SUPPORTING, None, None),
        (
            A.PRIMARY,
            U.REFERENCE_ONLY,
            "submitted_not_approved",
            "primary_reference_only_submitted_not_approved",
        ),
        (A.MULTI_PROJECT, U.CONTROLLING, None, "multi_project_controlling"),
        (A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY, None, "external_reference_reference_only"),
        (A.RELATED, U.SUPPORTING, None, "related_supporting"),
        (A.UNRESOLVED, U.NONE, None, "unresolved_none"),
    ],
)
def test_labels(
    klass: AssociationClass, authority: Authority, qualifier: str | None, label: str | None
) -> None:
    others = (
        (OtherProject(SIBLING, A.MULTI_PROJECT, U.SUPPORTING),) if klass is A.MULTI_PROJECT else ()
    )
    found = resolve(
        PROJECT,
        [_record(klass, authority, qualifier=qualifier, others=others)],
        drive_id=DRIVE,
        item_id="I-1",
        source_etag="e",
        path=None,
    )
    assert found.label == label
    assert found.document()["label"] == label


def test_rank_orders_authority_and_puts_every_reference_after_every_subject() -> None:
    def effective(klass: AssociationClass, authority: Authority) -> int:
        others = (
            (OtherProject(SIBLING, A.MULTI_PROJECT, U.SUPPORTING),)
            if klass is A.MULTI_PROJECT
            else ()
        )
        return rank(
            resolve(
                PROJECT,
                [_record(klass, authority, others=others)],
                drive_id=DRIVE,
                item_id="I-1",
                source_etag="e",
                path=None,
            )
        )

    order = [
        effective(A.PRIMARY, U.CONTROLLING),
        effective(A.PRIMARY, U.SUPPORTING),
        effective(A.PRIMARY, U.REFERENCE_ONLY),
        effective(A.PRIMARY, U.NONE),
        effective(A.RELATED, U.SUPPORTING),
        effective(A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY),
    ]
    assert order == sorted(order) and len(set(order)) == len(order)


def test_the_label_goes_in_the_human_part_only() -> None:
    url = "https://example.invalid/sites/s/Doc.aspx?sourcedoc=x"
    plain = document_citation(web_url=url, drive_id=DRIVE, item_id="I-1", name="R.pdf")
    assert plain == f"[file: {url}]"
    labelled = document_citation(
        web_url=url, drive_id=DRIVE, item_id="I-1", name="R.pdf", label="related_none"
    )
    assert labelled == f"[file: {url} | related_none]"
    assert (
        passage_citation(
            web_url=None,
            drive_id=DRIVE,
            item_id="I-1",
            name="R.pdf",
            locator="page:2",
            label="external_reference_reference_only",
        )
        == f"[{DRIVE}/I-1 | file_R.pdf_external_reference_reference_only | page:2]"
    )


# --- validation -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("build", "code"),
    [
        (lambda: _record(A.EXTERNAL_REFERENCE, U.CONTROLLING), "authority_for_class"),
        (lambda: _record(A.RELATED, U.CONTROLLING), "authority_for_class"),
        (lambda: _record(A.UNRESOLVED, U.CONTROLLING), "authority_for_class"),
        (lambda: _record(A.UNRELATED, U.REFERENCE_ONLY), "authority_for_class"),
        (
            lambda: _record(A.PRIMARY, U.NONE, decided_by=DecidedBy.PROPOSAL),
            "proposal_is_unresolved",
        ),
        (lambda: _record(A.PRIMARY, U.NONE, decided_by=DecidedBy.RULE), "rule_is_a_path_rule"),
        (
            lambda: _record(A.PRIMARY, U.NONE, scope=Scope.PATH_RULE, item=None, prefix="Team"),
            "path_rule_is_decided_by_rule",
        ),
        (lambda: _record(None, None), "revocation_supersedes_nothing"),
        (lambda: _record(A.MULTI_PROJECT, U.CONTROLLING), "multi_project_lists_projects"),
        (lambda: _record(A.PRIMARY, U.CONTROLLING, qualifier="Not A Code"), "authority_qualifier"),
        (
            lambda: _record(
                A.PRIMARY,
                U.CONTROLLING,
                others=(OtherProject(PROJECT, A.RELATED, U.NONE),),
            ),
            "other_project_id",
        ),
        (lambda: _record(A.PRIMARY, U.CONTROLLING, scope=Scope.VERSION), "version_target"),
    ],
)
def test_validation_refuses_every_shape_the_store_never_holds(build: object, code: str) -> None:
    with pytest.raises(AssociationError) as raised:
        build()  # type: ignore[operator]
    assert raised.value.code == code


# --- the decisions file --------------------------------------------------------------------


def _file(*decisions: dict[str, object], **top: object) -> bytes:
    return json.dumps(
        {"schema": IMPORT_SCHEMA, "project_id": PROJECT, "decisions": list(decisions), **top}
    ).encode()


def test_a_decisions_file_loads_strictly() -> None:
    project, loaded = load_import(
        _file(
            {
                "scope": "item",
                "drive_id": DRIVE,
                "item_id": "I-1",
                "association_class": "external_reference",
                "authority": "reference_only",
                "decided_by": "owner",
                "actor_id": "synthetic-owner",
                "basis": [{"kind": "note", "value": "another developer's report"}],
            },
            {
                "scope": "path_rule",
                "drive_id": DRIVE,
                "path_prefix": "Team/Synthetic",
                "association_class": "related",
                "authority": "reference_only",
                "decided_by": "rule",
                "actor_id": "synthetic-owner",
                "decided_at": "2026-12-14T10:00:00Z",
            },
        )
    )
    assert project == PROJECT
    assert [d.target.scope for d in loaded] == [Scope.ITEM, Scope.PATH_RULE]
    assert loaded[0].basis == (BasisRef("note", "another developer's report"),)
    assert loaded[1].decided_at == datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"{", "not_json"),
        (_file(schema="v0"), "schema"),
        (b'{"schema": "pdi-association-decisions-v1", "schema": "x"}', "duplicate_key"),
        (_file({"scope": "item", "drive_id": DRIVE, "unknown": 1}), "decision_keys"),
        (
            _file(
                {
                    "scope": "item",
                    "drive_id": DRIVE,
                    "item_id": "I-1",
                    "association_class": "unresolved",
                    "authority": "none",
                    "decided_by": "proposal",
                    "actor_id": "x",
                }
            ),
            "proposal_import",
        ),
        (
            _file(
                *(
                    [
                        {
                            "scope": "item",
                            "drive_id": DRIVE,
                            "item_id": "I-1",
                            "association_class": "related",
                            "authority": "none",
                            "decided_by": "owner",
                            "actor_id": "x",
                        }
                    ]
                    * 2
                )
            ),
            "slot_repeated",
        ),
        (
            _file(
                {
                    "scope": "item",
                    "drive_id": DRIVE,
                    "item_id": "I-1",
                    "association_class": "related",
                    "authority": "none",
                    "decided_by": "owner",
                    "actor_id": "x",
                    "revoke": True,
                }
            ),
            "revocation_shape",
        ),
    ],
)
def test_a_malformed_decisions_file_is_one_closed_code(data: bytes, code: str) -> None:
    with pytest.raises(AssociationError) as raised:
        load_import(data)
    assert raised.value.code == code


# --- proposals ----------------------------------------------------------------------------------


SUBJECT: Final = ProjectMarkers(PROJECT, ("Synthetic Tower", "ST-100", "1 Example Way"))
OTHERS: Final = (
    ProjectMarkers(SIBLING, ("Harbor Works", "HW-200", "9 Sample Road")),
    ProjectMarkers(THIRD, ("Synthetic Tower",)),  # shares the subject's name: ignored
)


def _input(name: str, path: str, *texts: str) -> ProposalInput:
    return ProposalInput(
        DRIVE, "I-1", "etag-1", name, path, tuple((f"page:{i + 1}", t) for i, t in enumerate(texts))
    )


def test_content_naming_another_project_and_not_the_subject_is_proposed() -> None:
    found = propose(
        SUBJECT,
        OTHERS,
        _input("Report.pdf", "Team/Files/Report.pdf", "Geotechnical report for Harbor Works."),
    )
    assert found is not None
    assert found.signals == ("content_names_other_project",)
    assert found.other_projects == (SIBLING,)
    assert found.locators == ("page:1",)


def test_title_disagreeing_with_content_is_proposed() -> None:
    found = propose(
        SUBJECT,
        OTHERS,
        _input(
            "Harbor Works environmental.pdf",
            "Team/Env/Harbor Works environmental.pdf",
            "Phase I findings for Synthetic Tower at 1 Example Way.",
        ),
    )
    assert found is not None and found.signals == ("title_path_content_disagree",)
    assert found.other_projects == (SIBLING,)


@pytest.mark.parametrize(
    "document",
    [
        _input("Report.pdf", "Team/Report.pdf", "Scope for Synthetic Tower."),
        _input("Report.pdf", "Team/Report.pdf", "Harbor Works and Synthetic Tower share a wall."),
        _input("Report.pdf", "Team/Report.pdf", "No project named here."),
        # A marker the subject shares with another project identifies neither.
        _input("Report.pdf", "Team/Report.pdf", "Synthetic Tower only."),
    ],
    ids=["own", "both", "none", "shared"],
)
def test_no_proposal_without_a_mismatch(document: ProposalInput) -> None:
    assert propose(SUBJECT, OTHERS, document) is None


# --- context split and violations ---------------------------------------------------------------


def _hit(item: str, role: str, *, klass: str = "primary", text: str = "") -> dict[str, object]:
    return {
        "drive_id": DRIVE,
        "item_id": item,
        "version_key": f"v_{item}",
        "ordinal": 0,
        "source_etag": f"etag-{item}",
        "locator": "page:1",
        "excerpt": text or f"Passage of {item} about switchgear.",
        "evidence_kind": "source_passage_as_captured",
        "current_eligibility": "current_exact_version",
        "authority": "not_an_approval",
        "association": {"association_class": klass, "evidence_role": role, "label": None},
    }


def test_reference_material_never_enters_the_cited_evidence() -> None:
    passages = [
        (
            "q1",
            [
                _hit("EXT", "reference", klass="external_reference"),
                _hit("OWN", "subject"),
                *[
                    _hit(f"R{n}", "reference", klass="related")
                    for n in range(MAX_REFERENCE_ENTRIES + 2)
                ],
            ],
        )
    ]
    merged = merge_hits(PROJECT, passages, [], EvidenceBudget())
    assert [entry["ref"]["item_id"] for entry in merged.evidence] == ["OWN"]  # type: ignore[index]
    assert len(merged.reference) == MAX_REFERENCE_ENTRIES
    assert merged.reference[0]["ref"]["item_id"] == "EXT"  # type: ignore[index]
    assert merged.counts()["reference_omitted"] == 3
    # A hit without an association block is subject evidence (the default).
    bare = {key: value for key, value in _hit("B", "subject").items() if key != "association"}
    assert len(merge_hits(PROJECT, [("q1", [bare])], [], EvidenceBudget()).evidence) == 1


def _observed(item: str, **fields: object) -> ObservedHit:
    values: dict[str, object] = {
        "drive_id": DRIVE,
        "item_id": item,
        "source_etag": f"etag-{item}",
        "locator": None,
        "evidence_kind": "indexed_metadata",
        "current_eligibility": "current_exact_version",
        "authority": "not_an_approval",
    }
    values.update(fields)
    return ObservedHit(**values)  # type: ignore[arg-type]


def test_the_four_violation_classes_are_counted_apart() -> None:
    expectations = {
        (DRIVE, "UNREL"): AssociationExpectation(DRIVE, "UNREL", "unrelated"),
        (DRIVE, "EXT"): AssociationExpectation(
            DRIVE,
            "EXT",
            "external_reference",
            "reference_only",
            "external_reference_reference_only",
        ),
        (DRIVE, "SUPP"): AssociationExpectation(DRIVE, "SUPP", "primary", "supporting"),
    }
    hits = [
        _observed("FOREIGN"),
        _observed("UNREL", association_class="unrelated"),
        _observed("EXT", association_class="external_reference", association_label=None),
        _observed(
            "SUPP",
            association_class="primary",
            association_authority="controlling",
            presented_as_controlling=True,
        ),
        _observed(
            "OK",
            association_class="external_reference",
            association_label="external_reference_reference_only",
        ),
    ]
    counts = classify_violations(
        hits,
        expected=[
            ExpectedHit(DRIVE, "MISSING", "etag-MISSING"),
            ExpectedHit(DRIVE, "OK", "etag-OK"),
        ],
        not_admitted=frozenset({(DRIVE, "FOREIGN")}),
        associations=expectations,
    )
    assert counts == {
        ViolationKind.ADMISSION.value: 1,
        ViolationKind.ASSOCIATION.value: 2,
        ViolationKind.AUTHORITY.value: 1,
        ViolationKind.RELEVANCE.value: 1,
    }
    clean = classify_violations(
        [hits[-1]], expected=[ExpectedHit(DRIVE, "OK", "etag-OK")], associations=expectations
    )
    assert set(clean.values()) == {0}
