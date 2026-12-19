"""WP-PDI-5: the pure family and relation rules (PDI-PLAT-10, PDI-PLAT-11).

Every name, id, path, URL and passage here is SYNTHETIC.
"""

from __future__ import annotations

import ast
import re
from dataclasses import replace
from pathlib import Path
from typing import Final

import pytest

from my_pa.application.citations import capability_admitted
from my_pa.application.project_document_reads import RELATION_STATUSES, RELATION_TYPES
from my_pa.application.project_document_relation_reads import native_kinds
from my_pa.application.project_document_relations import RelationSettings
from my_pa.bootstrap.settings import Settings
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import Capability
from my_pa.domain.project_documents.classification import KnownParty, Passage
from my_pa.domain.project_documents.relations import (
    DERIVED_TYPES,
    VERIFIABLE_METHODS,
    Coverage,
    Derivation,
    DocumentVersion,
    Endpoint,
    EndpointKind,
    Membership,
    NativeSource,
    Relation,
    RelationMethod,
    RelationStatus,
    RelationType,
    derive,
    family_id_for,
    name_identifiers,
    normalize_identifier,
    relation_id_for,
    status_for,
    stem_of,
)

PROJECT: Final = "prj_relationsunit0000000000000001"
TEAM: Final = "drive-team"
SHARED: Final = "drive-shared"


def doc(
    item: str,
    path: str,
    *passages: str,
    drive: str = TEAM,
    etag: str | None = None,
    digest: str | None = None,
    web_url: str | None = None,
) -> DocumentVersion:
    name = path.rsplit("/", 1)[-1]
    return DocumentVersion(
        drive_id=drive,
        item_id=item,
        source_etag=etag or f"etag-{item}",
        library="Team",
        name=name,
        path=path,
        web_url=web_url,
        digest=digest,
        digest_basis=None if digest is None else "mirror_binding",
        passages=tuple(
            Passage(ordinal, f"page:{ordinal + 1}", text) for ordinal, text in enumerate(passages)
        ),
    )


def members_of(result: Derivation, item: str) -> list[Membership]:
    return [m for m in result.members if m.item_id == item]


def relations(
    result: Derivation, kind: RelationType, *, source: str | None = None
) -> list[Relation]:
    return [
        r
        for r in result.relations
        if r.relation_type is kind and (source is None or r.source.item_id == source)
    ]


def between(result: Derivation, first: str, second: str) -> list[Relation]:
    pair = {first, second}
    return [
        r
        for r in result.relations
        if {r.source.item_id or r.source.record_id, r.target.item_id or r.target.record_id} == pair
    ]


# --- vocabulary and status rule -------------------------------------------------------


def test_the_vocabulary_is_the_published_filter_enum() -> None:
    assert tuple(t.value for t in RelationType) == RELATION_TYPES
    assert tuple(s.value for s in RelationStatus) == ("candidate", "verified", "rejected", "stale")
    assert set(RELATION_STATUSES) == {s.value for s in RelationStatus}
    assert RelationType.SUPERSEDES not in DERIVED_TYPES


def test_only_explicit_or_byte_methods_are_verifiable() -> None:
    assert {
        RelationMethod.BYTE_DIGEST_EQUAL,
        RelationMethod.EXPLICIT_WEB_URL,
        RelationMethod.EXPLICIT_DOCUMENT_CITATION,
        RelationMethod.EXPLICIT_RECORD_ID,
    } == VERIFIABLE_METHODS
    for method in RelationMethod:
        status = status_for(method, evidence_complete=True)
        expected = (
            RelationStatus.VERIFIED if method in VERIFIABLE_METHODS else RelationStatus.CANDIDATE
        )
        assert status is expected, method
        assert status_for(method, evidence_complete=False) is RelationStatus.CANDIDATE
    assert status_for(RelationMethod.MODEL_HINT, evidence_complete=True) is (
        RelationStatus.CANDIDATE
    )


def test_identifiers_normalize_and_names_state_them() -> None:
    assert normalize_identifier("rfi_number", "012") == "12"
    assert normalize_identifier("drawing_number", "e-101") == "E101"
    assert name_identifiers("RFI-012 Response.pdf") == {"rfi_number": {"12"}}
    assert name_identifiers("E-101 Lighting Plan Rev 2.pdf") == {"drawing_number": {"E101"}}
    assert name_identifiers("CO 3 Executed.pdf") == {"change_order_number": {"3"}}
    assert name_identifiers("Plan v2 R1.pdf") == {}
    assert stem_of("Bid Leveling Rev 3 FINAL (1).xlsx") == "bid leveling"
    assert stem_of("Bid Leveling 2026-12-01.pdf") == "bid leveling"


def test_ids_are_stable_and_scoped() -> None:
    first = family_id_for(PROJECT, "drawing_number", "E101")
    assert first == family_id_for(PROJECT, "drawing_number", "E101")
    assert first != family_id_for("prj_relationsunit0000000000000002", "drawing_number", "E101")
    result = derive(
        PROJECT, [doc("A", "T/x.pdf", digest="a" * 64), doc("B", "S/y.pdf", digest="a" * 64)]
    )
    again = derive(
        PROJECT, [doc("B", "S/y.pdf", digest="a" * 64), doc("A", "T/x.pdf", digest="a" * 64)]
    )
    assert result == again
    assert [relation_id_for(PROJECT, r) for r in result.relations] == [
        relation_id_for(PROJECT, r) for r in again.relations
    ]


# --- families (PLAT-10) -------------------------------------------------------------------


def test_a_title_alone_never_makes_a_family() -> None:
    """The same name in two folders, no identifier, distinct bytes: nothing."""
    result = derive(
        PROJECT,
        [
            doc("L1", "Team/Electrical/Letter to owner.docx"),
            doc("L2", "Team/Mechanical/Letter to owner.docx"),
        ],
    )
    assert result.members == ()
    assert result.relations == ()


def test_equal_bytes_are_duplicate_bytes_only_never_a_family_or_authority() -> None:
    digest = "b" * 64
    result = derive(
        PROJECT,
        [
            doc("SAME", "Team/Same Team Copy.pdf", digest=digest),
            doc("SAME", "Shared/Same Shared Copy.pdf", drive=SHARED, digest=digest),
        ],
    )
    assert result.members == ()
    found = relations(result, RelationType.DUPLICATE_BYTES)
    assert len(found) == 1
    assert found[0].status is RelationStatus.VERIFIED
    assert found[0].reason == "equal_sha256_not_same_authority"
    assert {r.relation_type for r in result.relations} == {RelationType.DUPLICATE_BYTES}


def test_a_digest_without_a_basis_is_only_a_candidate() -> None:
    first = doc("A", "T/a.pdf", digest="c" * 64)
    second = replace(doc("B", "T/b.pdf"), digest="c" * 64)
    result = derive(PROJECT, [first, second])
    (found,) = relations(result, RelationType.DUPLICATE_BYTES)
    assert found.status is RelationStatus.CANDIDATE


def test_family_membership_never_verifies_even_when_content_and_name_agree() -> None:
    result = derive(
        PROJECT,
        [
            doc(
                "A",
                "Team/Drawings/E-101 Lighting Plan Rev 2.pdf",
                "Sheet E-101 Lighting plan. Revision 2",
            ),
            doc(
                "B",
                "Team/Old/E-101 Lighting Plan Rev 3.pdf",
                "Sheet E-101 Lighting plan. Revision 3",
            ),
            doc("C", "Team/Drawings/Lighting.pdf", "Sheet E-101 Lighting plan"),
            doc("N", "Team/Drawings/E-101 copy.pdf"),
        ],
    )
    family = family_id_for(PROJECT, "drawing_number", "E101")
    statuses = {m.item_id: m.status for m in result.members if m.family_id == family}
    assert statuses == dict.fromkeys("ABCN", RelationStatus.CANDIDATE)
    reasons = {m.item_id: m.reason for m in result.members if m.family_id == family}
    assert reasons["A"] == reasons["B"] == "content_and_name_agree"
    (revision,) = relations(result, RelationType.REVISION_OF)
    assert (revision.source.item_id, revision.target.item_id) == ("B", "A")
    assert revision.status is RelationStatus.CANDIDATE
    assert all(
        r.status is RelationStatus.CANDIDATE
        for r in relations(result, RelationType.POSSIBLE_SAME_FAMILY)
    )
    assert not relations(result, RelationType.SUPERSEDES)


def test_a_name_contradicted_by_its_content_is_rejected_with_provenance() -> None:
    result = derive(PROJECT, [doc("E", "Team/E-102 Plan.pdf", "Sheet E-103 Power plan")])
    found = {(m.key_value, m.status, m.reason) for m in members_of(result, "E")}
    assert found == {
        ("E103", RelationStatus.CANDIDATE, "content_identifier"),
        ("E102", RelationStatus.REJECTED, "contradicted_by_content_identifier"),
    }


def test_competing_own_identifiers_keep_every_candidate_marked_conflict() -> None:
    result = derive(PROJECT, [doc("F", "Team/Combined.pdf", "Sheet E-201 and Sheet E-202 power")])
    found = members_of(result, "F")
    assert {m.key_value for m in found} == {"E201", "E202"}
    assert all(m.conflict for m in found)


def test_a_head_listing_many_sheets_is_a_list_not_an_identity() -> None:
    index = " ".join(f"Sheet E-{n}" for n in range(101, 106))
    result = derive(PROJECT, [doc("IDX", "Team/Sheet Index.pdf", index)])
    assert members_of(result, "IDX") == []
    assert result.counts["identifier_list"] == 1


def test_a_workbook_and_its_pdf_in_one_folder_are_alternate_representations() -> None:
    result = derive(
        PROJECT,
        [
            doc("X", "Team/Bids/Bid Leveling.xlsx"),
            doc("P", "Team/Bids/Bid Leveling FINAL.pdf"),
            doc("Q", "Team/Other/Bid Leveling.pdf"),
        ],
    )
    assert {m.item_id for m in result.members} == {"X", "P"}
    (alternate,) = relations(result, RelationType.ALTERNATE_REPRESENTATION)
    assert (alternate.source.item_id, alternate.target.item_id) == ("P", "X")
    assert alternate.status is RelationStatus.CANDIDATE
    assert alternate.reason == "pdf_of_xlsx"


def test_two_roles_inside_one_document_are_roles_not_files() -> None:
    text = "Scope of work: conduit. Attendees: none. Product data attached."
    result = derive(PROJECT, [doc("PKG", "Team/Package.pdf", text)])
    found = relations(result, RelationType.PACKAGE_CONTAINS_ROLE)
    assert {r.target.record_id for r in found} >= {"scope_of_work", "product_data"}
    assert all(r.target.kind is EndpointKind.ROLE for r in found)
    assert all(r.status is RelationStatus.CANDIDATE for r in found)


# --- references -----------------------------------------------------------------------------


def test_explicit_urls_verify_and_body_identifiers_stay_candidates() -> None:
    url = "https://example.invalid/sites/p/E101.pdf"
    result = derive(
        PROJECT,
        [
            doc("A", "Team/E-101 Plan.pdf", "Sheet E-101", web_url=url),
            doc("H", "Team/Spec.pdf", "Title", "Intro", "General", "See Sheet E-101 for details."),
            doc("I", "Team/Memo.pdf", f"Refer to {url} now."),
        ],
    )
    (body,) = relations(result, RelationType.REFERENCES_DOCUMENT, source="H")
    assert body.target.item_id == "A"
    assert body.method is RelationMethod.IDENTIFIER_REFERENCE
    assert body.status is RelationStatus.CANDIDATE
    (link,) = relations(result, RelationType.REFERENCES_DOCUMENT, source="I")
    assert link.method is RelationMethod.EXPLICIT_WEB_URL
    assert link.status is RelationStatus.VERIFIED
    assert link.evidence[0]["locator"] == "page:1"
    assert "quote" not in link.evidence[0]


def test_a_response_responds_to_the_rfi_family_and_is_not_its_member() -> None:
    result = derive(
        PROJECT,
        [
            doc("R", "Team/RFIs/RFI-012.pdf", "RFI 12 Conduit routing question"),
            doc("RR", "Team/RFIs/RFI-012 Response.pdf", "RFI 12 Answer: reroute"),
        ],
    )
    assert {m.item_id for m in result.members} == {"R"}
    (response,) = relations(result, RelationType.RESPONSE_TO)
    assert (response.source.item_id, response.target.item_id) == ("RR", "R")
    assert response.status is RelationStatus.CANDIDATE


CONSTRAINT: Final = "cst_" + "1" * 32
OTHER_CONSTRAINT: Final = "cst_" + "2" * 32
MEETING: Final = "mtg_" + "3" * 32


def test_record_ids_in_content_link_only_to_this_projects_records() -> None:
    native = NativeSource(EndpointKind.CONSTRAINT, CONSTRAINT, "4", "Long lead switchgear")
    result = derive(
        PROJECT,
        [doc("D", "Team/Log.pdf", f"Tracks {CONSTRAINT} and {OTHER_CONSTRAINT}.")],
        [native],
    )
    found = relations(result, RelationType.REFERENCES_DOCUMENT, source="D")
    assert [(r.target.record_id, r.status) for r in found] == [
        (CONSTRAINT, RelationStatus.VERIFIED)
    ]
    assert result.counts["out_of_scope_reference"] == 1
    assert OTHER_CONSTRAINT not in repr(result.relations)


def test_native_records_reference_documents_by_url_citation_name_or_identifier() -> None:
    url = "https://example.invalid/sites/p/RFI-012.pdf"
    documents = [
        doc("R", "Team/RFIs/RFI-012 Conduit.pdf", "RFI 12 conduit", web_url=url),
        doc("Z", "Team/Zone Map Phase 2.pdf"),
        doc("Y", "Team/Yard Plan.pdf"),
    ]
    natives = [
        NativeSource(EndpointKind.MEETING, MEETING, "7", f"Review {url} today"),
        NativeSource(EndpointKind.TASK, "tsk_" + "4" * 32, "1", "Update zone map phase 2.pdf"),
        NativeSource(EndpointKind.CONSTRAINT, CONSTRAINT, "2", "Waiting on RFI 12"),
        NativeSource(
            EndpointKind.COMMUNICATION_MESSAGE,
            "cmsg_" + "5" * 32,
            "v",
            f"See [{TEAM}/Y | file_Yard Plan.pdf]",
        ),
    ]
    result = derive(PROJECT, documents, natives)
    found = {
        (r.source.record_id, r.target.item_id, r.method, r.status)
        for r in relations(result, RelationType.REFERENCES_DOCUMENT)
    }
    assert found == {
        (MEETING, "R", RelationMethod.EXPLICIT_WEB_URL, RelationStatus.VERIFIED),
        ("tsk_" + "4" * 32, "Z", RelationMethod.EXACT_FILE_NAME, RelationStatus.CANDIDATE),
        (CONSTRAINT, "R", RelationMethod.IDENTIFIER_REFERENCE, RelationStatus.CANDIDATE),
        (
            "cmsg_" + "5" * 32,
            "Y",
            RelationMethod.EXPLICIT_DOCUMENT_CITATION,
            RelationStatus.VERIFIED,
        ),
    }


def test_known_parties_and_activity_codes_are_related_scope_candidates() -> None:
    party = KnownParty("ent_" + "6" * 32, "Acme Electric Supply")
    activity = NativeSource(
        EndpointKind.SCHEDULE_ACTIVITY, "sact_" + "7" * 32, "p1", "EL1010 Rough-in"
    )
    result = derive(
        PROJECT,
        [doc("Q", "Team/Quote.pdf", "Quote from Acme Electric Supply for EL1010 rough-in")],
        [activity],
        [party],
    )
    found = {
        (r.target.kind, r.method, r.status) for r in relations(result, RelationType.RELATED_SCOPE)
    }
    assert found == {
        (EndpointKind.ENTITY, RelationMethod.KNOWN_PARTY_NAME, RelationStatus.CANDIDATE),
        (EndpointKind.SCHEDULE_ACTIVITY, RelationMethod.ACTIVITY_CODE, RelationStatus.CANDIDATE),
    }


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("Team/RFIs/RFI 12 E-101 conduit clash.pdf", "Sheet E-101 RFI 12 conduit clash"),
        ("Team/Transmittals/Transmittal E-101.pdf", "Transmittal of Sheet E-101"),
        ("Team/Markups/E-101 markup.pdf", "Sheet E-101 redline markup"),
    ],
    ids=["rfi", "transmittal", "markup"],
)
def test_a_document_stating_a_drawing_number_is_never_a_verified_member(
    path: str, text: str
) -> None:
    """Review cycle 2 probe: an RFI, a transmittal or a markup states the number too."""
    result = derive(
        PROJECT,
        [
            doc("DWG", "Team/Drawings/E-101 Lighting Plan.pdf", "Sheet E-101 Lighting"),
            doc("X", path, text),
        ],
    )
    assert all(m.status is not RelationStatus.VERIFIED for m in result.members)
    family = family_id_for(PROJECT, "drawing_number", "E101")
    assert {m.item_id for m in result.members if m.family_id == family} >= {"DWG", "X"}


def test_a_meeting_id_resolves_to_the_meeting_even_when_it_has_notes() -> None:
    """Review cycle 2: a note shares its meeting's id; the explicit citation still links."""
    natives = [
        NativeSource(EndpointKind.MEETING, MEETING, "2", "Coordination meeting"),
        NativeSource(EndpointKind.MEETING_NOTE, MEETING, "2:n1", "Notes of the meeting"),
    ]
    result = derive(PROJECT, [doc("M", "Team/Minutes.pdf", f"Minutes of {MEETING}.")], natives)
    found = relations(result, RelationType.REFERENCES_DOCUMENT, source="M")
    assert [(r.target.kind, r.target.record_id, r.status) for r in found] == [
        (EndpointKind.MEETING, MEETING, RelationStatus.VERIFIED)
    ]
    assert result.counts.get("out_of_scope_reference", 0) == 0


def test_a_commitment_id_in_content_links_to_this_projects_commitment() -> None:
    commitment = "cmt_" + "9" * 32
    natives = [NativeSource(EndpointKind.COMMITMENT, commitment, "3", "Send Sheet E-101 revised")]
    result = derive(
        PROJECT,
        [
            doc("C", "Team/Letter.pdf", f"As promised in {commitment}."),
            doc("E", "Team/E-101 Plan.pdf", "Sheet E-101"),
        ],
        natives,
    )
    linked = {
        (r.source.record_id or r.source.item_id, r.target.record_id or r.target.item_id, r.status)
        for r in relations(result, RelationType.REFERENCES_DOCUMENT)
    }
    assert ("C", commitment, RelationStatus.VERIFIED) in linked
    assert (commitment, "E", RelationStatus.CANDIDATE) in linked


def test_a_pass_answers_for_its_layout_and_its_window_only() -> None:
    """WP-PDI-24: a row is moved or made stale only when the pass derived its source
    in full (the layout always; content only inside the window) or an endpoint of
    it is gone; nothing is ever read in part."""
    task = "tsk_" + "1" * 32
    coverage = Coverage(
        documents=frozenset({(TEAM, "A"), (TEAM, "B")}),
        natives=frozenset({(EndpointKind.TASK, task)}),
        scanned_documents=frozenset({(TEAM, "A")}),
    )
    a = Endpoint(EndpointKind.DOCUMENT, TEAM, "A", "e")
    b = Endpoint(EndpointKind.DOCUMENT, TEAM, "B", "e")
    assert coverage.answers_for(a, RelationMethod.IDENTIFIER_REFERENCE)
    assert not coverage.answers_for(b, RelationMethod.IDENTIFIER_REFERENCE)
    assert coverage.answers_for(b, RelationMethod.SHARED_IDENTIFIER)  # the layout
    assert coverage.answers_for(b, "revision_label_order")
    native = Endpoint(EndpointKind.TASK, record_id=task)
    assert not coverage.answers_for(native, RelationMethod.EXACT_FILE_NAME)
    assert replace(coverage, scanned_natives=frozenset({(EndpointKind.TASK, task)})).answers_for(
        native, RelationMethod.EXACT_FILE_NAME
    )
    assert coverage.current(a) and coverage.current(native)
    assert not coverage.current(Endpoint(EndpointKind.DOCUMENT, TEAM, "Z", "e"))  # gone
    assert not coverage.current(Endpoint(EndpointKind.CONSTRAINT, record_id=CONSTRAINT))
    assert coverage.current(Endpoint(EndpointKind.ROLE, record_id="scope_of_work"))
    assert not coverage.answers_for(Endpoint(EndpointKind.ENTITY, record_id="ent_x"), "x")


def test_meeting_notes_need_the_notes_read() -> None:
    admitted = frozenset({IdKind.MEETING, IdKind.TASK})
    assert native_kinds(admitted, notes_readable=False) == {
        EndpointKind.MEETING,
        EndpointKind.TASK,
    }
    assert EndpointKind.MEETING_NOTE in native_kinds(admitted, notes_readable=True)
    assert native_kinds(frozenset(), notes_readable=True) == frozenset()
    assert EndpointKind.COMMITMENT in native_kinds(
        frozenset({IdKind.COMMITMENT}), notes_readable=False
    )


def test_the_notes_read_is_admitted_only_when_served_and_granted() -> None:
    """MINOR 7: the service admits meeting notes through `capability_admitted`."""
    notes, meetings = Capability.MEETINGS_NOTES_VERSIONS, Capability.MEETINGS_READ
    served = frozenset({notes, meetings})
    assert capability_admitted(notes, served=served, grants=None, remote=False)
    assert not capability_admitted(notes, served=served, grants=None, remote=True)
    assert not capability_admitted(notes, served=frozenset({meetings}), grants=None, remote=False)
    assert not capability_admitted(
        notes, served=served, grants=frozenset({(meetings, None)}), remote=True
    )
    assert capability_admitted(notes, served=served, grants=frozenset({(notes, None)}), remote=True)


def test_the_switch_defaults_off() -> None:
    assert Settings.model_fields["pdi_relations_enabled"].default is False
    assert RelationSettings().enabled is False


# --- no native-domain write (PLAT-11) ---------------------------------------------------------

_ROOT: Final = Path(__file__).resolve().parents[2]
_PERSISTENCE: Final = "src/my_pa/infrastructure/persistence/project_document_relations.py"
_RELATION_MODULES: Final = (
    _PERSISTENCE,
    "src/my_pa/application/project_document_relations.py",
    "src/my_pa/application/project_document_relation_reads.py",
    "src/my_pa/domain/project_documents/relations.py",
    "src/my_pa/bootstrap/project_document_relations.py",
)
_ALLOWED_WRITES: Final = {
    "project_document_relations",
    "project_document_family_members",
    "project_document_relation_states",
}
_STATEMENTS: Final = {"insert", "pg_insert", "update", "delete"}
#: A method call that would write through another repository (`x.insert_commitment`,
#: `x.update_task`, `x.close_constraint`, ...), or a table's own `.insert()`.
_WRITING_METHOD: Final = re.compile(
    r"^((insert|update|delete|upsert|create|close|write|record|set)_\w+|apply)$"
)
#: The only writing methods the relation modules may call: their own store's.
_OWN_WRITES: Final = {"apply", "record_pass"}


def _tables_named(tree: ast.AST) -> dict[str, str]:
    """Every name bound to a table (imported from `tables`, or an alias of one) and
    the table it names."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("persistence.tables"):
            names |= {alias.asname or alias.name: alias.name for alias in node.names}
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Name)
                and node.value.id in names
            ):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id not in names:
                        names[target.id] = names[node.value.id]
                        changed = True
    return names


def _writes(source: str) -> tuple[set[str], set[str]]:
    """`(tables written by a statement, writing method calls)` of one module."""
    tree = ast.parse(source)
    tables = _tables_named(tree)
    written: set[str] = set()
    methods: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in _STATEMENTS and node.args:
            target = ast.unparse(node.args[0])
            written.add(tables.get(target, target))
        elif isinstance(func, ast.Attribute):
            receiver = ast.unparse(func.value)
            if receiver in tables and func.attr in {"insert", "update", "delete"}:
                written.add(tables[receiver])
            elif _WRITING_METHOD.match(func.attr):
                methods.add(f"{receiver}.{func.attr}")
    return written, methods


def test_the_relation_store_writes_only_the_relation_tables() -> None:
    """A document never creates, updates or closes a native record."""
    source = (_ROOT / _PERSISTENCE).read_text(encoding="utf-8")
    written, methods = _writes(source)
    assert written, "the guard must see the store's writes"
    assert written <= _ALLOWED_WRITES, written
    assert {m.rsplit(".", 1)[1] for m in methods} <= _OWN_WRITES, methods
    raw = {
        node.func.id
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"text", "literal_column"}
    }
    assert raw == set()  # no raw SQL that a walk cannot see


@pytest.mark.parametrize("module", _RELATION_MODULES[1:])
def test_the_other_relation_modules_hold_no_write(module: str) -> None:
    written, methods = _writes((_ROOT / module).read_text(encoding="utf-8"))
    assert written == set()
    assert {m.rsplit(".", 1)[1] for m in methods} <= _OWN_WRITES, methods


@pytest.mark.parametrize(
    "snippet",
    [
        "from x.persistence.tables import tasks\nupdate(tasks)",
        "from x.persistence.tables import tasks\ntasks.update()",
        "from x.persistence.tables import tasks\nt = tasks\nt.delete()",
        "repository.insert_commitment(c)",
        "SqlTasks(connection).close_task(t)",
    ],
)
def test_the_write_guard_sees_every_shape(snippet: str) -> None:
    written, methods = _writes(snippet)
    assert written - _ALLOWED_WRITES or {m.rsplit(".", 1)[1] for m in methods} - _OWN_WRITES


def test_a_model_hint_relation_never_verifies() -> None:
    relation = Relation(
        relation_type=RelationType.RELATED_SCOPE,
        source=Endpoint(EndpointKind.DOCUMENT, "d", "i", "e"),
        target=Endpoint(EndpointKind.ENTITY, record_id="ent_" + "8" * 32),
        method=RelationMethod.MODEL_HINT,
        status=status_for(RelationMethod.MODEL_HINT, evidence_complete=True),
        reason="model_hint",
        confidence=0.9,
        evidence=(),
        content_basis=False,
    )
    assert relation.status is RelationStatus.CANDIDATE
