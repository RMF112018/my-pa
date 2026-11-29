"""WP-MS1: parser v2 gives every existing record exactly the outcome parser v1 gave it.

Two proofs, over synthetic fixtures only:

1. **Against v1 itself.** `parser_v1_outcomes.json` holds, per committed
   2.0.0 fixture, the digest of parser v1's whole answer (status, rejection,
   every diagnostic entry and code count, every record outcome and normalized
   message, every mailbox item), taken at `origin/main@1a32c3353` before v2
   existed. Parser v2's answer, with only its new `signals` attribute left
   out, digests to the same value -- and on those files `signals` is `None`
   everywhere.
2. **Signals change nothing.** Every record of every accepted fixture is given
   the collector 2.1 keys (well-formed and malformed in turn) and the file is
   re-parsed: the classification, the reasons, the normalized messages, the
   items and every non-signal diagnostic are unchanged.

A failure here is a WP-MS1 STOP condition, not a test to adjust.
"""

from __future__ import annotations

import copy
import json
from collections import Counter
from typing import Any, Final

import pytest

from my_pa.domain.communications.diagnostics import DiagnosticCode
from my_pa.infrastructure.communications.evidence_v2 import (
    PARSER_VERSION,
    PublicationParse,
    parse_publication,
)
from tests.communications_parse_canonical import canonical, digest
from tests.fixtures.communications_evidence import synthetic as s

GOLDEN: Final = json.loads((s.HERE / "parser_v1_outcomes.json").read_text(encoding="utf-8"))
V1_FIXTURES: Final = sorted(GOLDEN["fixtures"])
SIGNAL_CODES: Final = frozenset(
    {
        DiagnosticCode.SIGNAL_GROUP_INVALID,
        DiagnosticCode.LAST_VERB_INVALID,
        DiagnosticCode.LAST_VERB_NAME_MISMATCH,
        DiagnosticCode.SIGNAL_TIME_INVALID,
        DiagnosticCode.FLAG_STATUS_INVALID,
        DiagnosticCode.FLAG_STATUS_UNRECOGNIZED,
        DiagnosticCode.FLAG_TIME_INVALID,
        DiagnosticCode.CONVERSATION_INDEX_INVALID,
        DiagnosticCode.IN_REPLY_TO_INVALID,
        DiagnosticCode.REFERENCES_INVALID,
        DiagnosticCode.REFERENCES_TRUNCATED,
        DiagnosticCode.SUPPLEMENTARY_INVALID,
        DiagnosticCode.UNIQUE_BODY_DERIVATION_INVALID,
        DiagnosticCode.UNIQUE_BODY_TRUNCATED_AT_QUOTE_INVALID,
    }
)
#: The `unique_body` declarations each variant adds to every record that has one
#: (ruling F1): they must not change the `unique_body` parse either.
UNIQUE_DECLARATIONS: Final[dict[str, dict[str, Any]]] = {
    "replied_flagged": {"derivation": "html_to_text_new_only_v1", "truncated_at_quote": True},
    "forwarded_complete_supplementary": {"derivation": "html_to_text_v1"},
    "all_null": {"derivation": None, "truncated_at_quote": None},
    "malformed": {"derivation": 7, "truncated_at_quote": "yes"},
    "bool_verb_bad_times": {"truncated_at_quote": False},
}

#: Signal shapes applied to every record in turn: well-formed, absent, malformed.
VARIANTS: Final[dict[str, dict[str, Any]]] = {
    "replied_flagged": s.signals(flag_status="flagged"),
    "forwarded_complete_supplementary": s.signals(
        verb=104, verb_name="forward", flag_status="complete", supplementary=True
    ),
    "all_null": {
        "last_action": None,
        "follow_up_flag": None,
        "conversation_index": None,
        "reply_headers": None,
        "supplementary": None,
    },
    "malformed": {
        "last_action": "not an object",
        "follow_up_flag": {"flag_status": 7, "due_date_time": {"dateTime": "x", "timeZone": "EST"}},
        "conversation_index": "!!",
        "reply_headers": {"in_reply_to": 5, "references": [1, 2]},
        "supplementary": "yes",
    },
    "bool_verb_bad_times": s.signals(verb=True, verb_time="yesterday", modified=12),
}


def _without_signal_diagnostics(parsed: PublicationParse) -> object:
    entries = [e for e in parsed.diagnostics.entries if e.code not in SIGNAL_CODES]
    counts = {k: v for k, v in parsed.diagnostics.code_counts.items() if k not in SIGNAL_CODES}
    return canonical({"entries": tuple(entries), "counts": counts})


def _outcome(parsed: PublicationParse) -> object:
    """The answer minus its diagnostics and its signals: what classification decided."""
    publication = parsed.publication
    return canonical(
        {
            "status": parsed.status,
            "rejection": parsed.rejection,
            "publication": publication,
        },
        exclude={"signals"},
    )


def test_the_rich_fixtures_carry_a_unique_body_for_the_declarations() -> None:
    """The declarations variant is exercised: some committed record has a `unique_body`."""
    rich = json.loads((s.HERE / "rich_publication.json").read_bytes())
    assert any(
        isinstance(r, dict) and isinstance(r.get("unique_body"), dict) for r in rich["messages"]
    )
    assert set(UNIQUE_DECLARATIONS) == set(VARIANTS)


def test_the_parser_is_v2_and_the_golden_was_taken_from_v1() -> None:
    assert PARSER_VERSION == "communications_evidence_v2_parser_v2"
    assert GOLDEN["parser_version"] == "communications_evidence_v2_parser_v1"


def test_the_golden_covers_every_committed_2_0_fixture() -> None:
    committed = {path.name for path in s.HERE.glob("*.json")} - {
        "parser_v1_outcomes.json",
        "signals_publication.json",
    }
    assert set(V1_FIXTURES) == committed
    assert len(V1_FIXTURES) == 6


@pytest.mark.parametrize("name", V1_FIXTURES)
def test_v2_equals_v1_on_every_committed_fixture(name: str) -> None:
    parsed = parse_publication((s.HERE / name).read_bytes())
    expected = GOLDEN["fixtures"][name]
    assert digest(parsed, exclude={"signals"}) == expected["digest"]
    assert parsed.status.value == expected["status"]
    publication = parsed.publication
    if publication is None:
        assert expected["records"] is None
        return
    assert len(publication.records) == expected["records"]
    assert len(publication.items) == expected["items"]
    assert (
        dict(Counter(r.classification.value for r in publication.records))
        == (expected["classifications"])
    )
    assert all(r.message is None or r.message.signals is None for r in publication.records)


def _signalled(document: dict[str, Any], variant: dict[str, Any], unique: dict[str, Any]) -> bytes:
    changed = copy.deepcopy(document)
    for record in changed["messages"]:
        if isinstance(record, dict):
            record.update(copy.deepcopy(variant))
            if isinstance(record.get("unique_body"), dict):
                record["unique_body"].update(unique)
    return json.dumps(changed).encode()


@pytest.mark.parametrize("variant", sorted(VARIANTS))
@pytest.mark.parametrize("name", [n for n in V1_FIXTURES if n != "malformed.json"])
def test_signals_change_no_classification_reason_or_total(name: str, variant: str) -> None:
    document = json.loads((s.HERE / name).read_bytes())
    plain = parse_publication(json.dumps(document).encode())
    signalled = parse_publication(
        _signalled(document, VARIANTS[variant], UNIQUE_DECLARATIONS[variant])
    )
    assert plain.publication is not None and signalled.publication is not None
    assert _outcome(signalled) == _outcome(plain)
    assert _without_signal_diagnostics(signalled) == _without_signal_diagnostics(plain)
    # The keys are known now: they add no unknown-key count.
    assert signalled.publication.unknown_record_keys == plain.publication.unknown_record_keys
    usable = [r.message for r in signalled.publication.records if r.message is not None]
    assert usable and all(m.signals is not None for m in usable)
