"""WP-MS1: the collector 2.1 signals as parser v2 reads them (contract section 2.1, D0 section 7).

One case per mapping and degradation row, over synthetic records only. Every
case also asserts that the record's classification and reasons are those of
the same record without signals (the full v1 equality proof is
`test_communications_parser_v2_equality.py`).
"""

from __future__ import annotations

import base64
import copy
import dataclasses
import json
from datetime import UTC, datetime
from typing import Any, Final

import pytest

from my_pa.domain.communications.diagnostics import DiagnosticCode
from my_pa.domain.communications.model import (
    LAST_VERB_NAMES,
    MAX_REFERENCES,
    SUPPORTED_MINOR,
    FlagState,
    FlagStatus,
    MessageSignals,
    RecordClassification,
    SignalState,
)
from my_pa.infrastructure.communications.evidence_v2 import (
    KNOWN_RECORD_KEYS,
    SIGNAL_RECORD_KEYS,
    PublicationParse,
    parse_publication,
)
from tests.fixtures.communications_evidence import synthetic as s

WINDOW: Final = s.window("2026-11-17T05:00:00Z", "2026-11-18T04:59:59Z", 24, "weekday_prior_24h")


def _parse(record: dict[str, Any], *, version: str = "2.1.0") -> PublicationParse:
    return parse_publication(
        s.encode(s.publication([record], copy.deepcopy(WINDOW), version=version))
    )


def _signals(**overrides: Any) -> tuple[MessageSignals, dict[str, int]]:  # noqa: ANN401
    record = s.with_signals(s.message(1), **overrides)
    parsed = _parse(record)
    plain = _parse(s.message(1))
    assert parsed.publication is not None and plain.publication is not None
    (outcome,) = parsed.publication.records
    (plain_outcome,) = plain.publication.records
    assert (outcome.classification, outcome.reasons) == (
        plain_outcome.classification,
        plain_outcome.reasons,
    )
    assert outcome.message is not None and outcome.message.signals is not None
    return outcome.message.signals, dict(parsed.diagnostics.code_counts)


def _raw(record_update: dict[str, Any]) -> tuple[MessageSignals | None, dict[str, int]]:
    record = s.message(1)
    record.update(record_update)
    parsed = _parse(record)
    assert parsed.publication is not None
    (outcome,) = parsed.publication.records
    assert outcome.classification is RecordClassification.ACCEPTED
    assert outcome.message is not None
    return outcome.message.signals, dict(parsed.diagnostics.code_counts)


# ---- the version and the keys ----------------------------------------------------


def test_minor_1_is_known_and_a_newer_minor_is_still_reported() -> None:
    assert SUPPORTED_MINOR == 1
    assert "schema_minor_newer" not in _parse(s.message(1)).diagnostics.code_counts
    newer = _parse(s.message(1), version="2.2.0").diagnostics.code_counts
    assert newer["schema_minor_newer"] == 1


def test_the_signal_keys_are_known_record_keys() -> None:
    assert {
        "last_action",
        "follow_up_flag",
        "conversation_index",
        "reply_headers",
        "supplementary",
    } == SIGNAL_RECORD_KEYS
    assert SIGNAL_RECORD_KEYS <= KNOWN_RECORD_KEYS
    assert "unique_body" in KNOWN_RECORD_KEYS
    parsed = _parse(s.with_signals(s.message(1)))
    assert parsed.publication is not None
    assert parsed.publication.unknown_record_keys == 0


def test_a_record_without_any_signal_key_has_no_signals() -> None:
    signals, counts = _raw({})
    assert signals is None
    assert counts == {}


def test_the_alternative_spec_shape_stays_unknown_keys() -> None:
    record = s.message(1)
    record["outlook_state"] = {"last_verb_executed": 102}
    record["threading"] = {"in_reply_to": "<x@example.invalid>"}
    parsed = _parse(record)
    assert parsed.publication is not None
    assert parsed.publication.unknown_record_keys == 2
    assert parsed.publication.records[0].message is not None
    assert parsed.publication.records[0].message.signals is None


def test_a_key_present_but_null_is_absent_and_nothing_is_inferred() -> None:
    signals, counts = _raw(dict.fromkeys(SIGNAL_RECORD_KEYS))
    assert signals == MessageSignals(
        last_verb=None,
        last_verb_state=SignalState.ABSENT,
        last_verb_utc=None,
        last_verb_time_state=SignalState.ABSENT,
        item_modified_utc=None,
        item_modified_state=SignalState.ABSENT,
        flag_status=None,
        flag_state=FlagState.ABSENT,
        flag_start_utc=None,
        flag_due_utc=None,
        flag_completed_utc=None,
        conversation_index_hex=None,
        in_reply_to=None,
        references=(),
        supplementary=False,
    )
    assert counts == {}


def test_a_missing_sub_key_is_absent_not_present() -> None:
    signals, counts = _raw({"last_action": {"last_verb_name": "reply"}, "follow_up_flag": {}})
    assert signals is not None
    assert (signals.last_verb, signals.last_verb_state) == (None, SignalState.ABSENT)
    assert signals.last_verb_time_state is SignalState.ABSENT
    assert signals.item_modified_state is SignalState.ABSENT
    assert (signals.flag_status, signals.flag_state) == (None, FlagState.ABSENT)
    assert counts == {}


# ---- the last verb -----------------------------------------------------------------


@pytest.mark.parametrize("code", sorted(LAST_VERB_NAMES))
def test_each_named_verb_is_stored_as_its_code(code: int) -> None:
    signals, counts = _signals(verb=code, verb_name=LAST_VERB_NAMES[code])
    assert (signals.last_verb, signals.last_verb_state) == (code, SignalState.PRESENT)
    assert counts == {}


def test_108_is_stored_as_108_not_as_a_reply() -> None:
    signals, _ = _signals(verb=108, verb_name="reply_to_folder")
    assert signals.last_verb == 108
    assert LAST_VERB_NAMES[108] == "reply_to_folder"
    assert LAST_VERB_NAMES[102] == "reply"


def test_an_unrecognized_integer_verb_is_stored_as_it_came() -> None:
    signals, counts = _signals(verb=999, verb_name="anything")
    assert (signals.last_verb, signals.last_verb_state) == (999, SignalState.PRESENT)
    assert counts == {}  # no name check for a code the contract does not name


@pytest.mark.parametrize("verb", [True, False, "102", 102.0, 2**31, [102]])
def test_a_non_integer_verb_is_invalid_and_a_bool_is_not_an_integer(verb: object) -> None:
    signals, counts = _signals(verb=verb)
    assert (signals.last_verb, signals.last_verb_state) == (None, SignalState.INVALID)
    assert counts == {"last_verb_invalid": 1}


@pytest.mark.parametrize(
    ("name", "mismatch"),
    [("reply", False), ("Reply", False), ("EXCHIVERB_REPLYTOSENDER", False), ("forward", True)],
)
def test_the_verb_name_is_cross_checked_and_the_code_wins(name: str, mismatch: bool) -> None:
    signals, counts = _signals(verb=102, verb_name=name)
    assert signals.last_verb == 102
    assert counts == ({"last_verb_name_mismatch": 1} if mismatch else {})


def test_the_verb_name_is_never_kept() -> None:
    names = {f.name for f in dataclasses.fields(MessageSignals)}
    assert not any("name" in field for field in names)
    signals, _ = _signals(verb=102, verb_name="reply-SYNTHETIC-NAME")
    assert "SYNTHETIC-NAME" not in repr(signals)


def test_a_verb_with_no_time_still_counts() -> None:
    signals, counts = _signals(verb=103, verb_name="reply_all", verb_time=None)
    assert signals.last_verb_state is SignalState.PRESENT
    assert (signals.last_verb_utc, signals.last_verb_time_state) == (None, SignalState.ABSENT)
    assert counts == {}


@pytest.mark.parametrize("value", ["2026-11-17 12:00", "2026-11-17T12:00:00", 5])
def test_an_unparseable_verb_time_is_invalid(value: object) -> None:
    signals, counts = _signals(verb_time=value)
    assert signals.last_verb_state is SignalState.PRESENT
    assert (signals.last_verb_utc, signals.last_verb_time_state) == (None, SignalState.INVALID)
    assert counts == {"signal_time_invalid": 1}


def test_times_are_utc() -> None:
    signals, _ = _signals(verb_time="2026-11-17T07:30:00-05:00", modified="2026-11-17T12:31:00Z")
    assert signals.last_verb_utc == datetime(2026, 11, 17, 12, 30, tzinfo=UTC)
    assert signals.item_modified_utc == datetime(2026, 11, 17, 12, 31, tzinfo=UTC)
    assert signals.item_modified_state is SignalState.PRESENT


def test_a_last_action_that_is_not_an_object_is_invalid_throughout() -> None:
    signals, counts = _raw({"last_action": ["reply"]})
    assert signals is not None
    assert signals.last_verb_state is SignalState.INVALID
    assert signals.last_verb_time_state is SignalState.INVALID
    assert signals.item_modified_state is SignalState.INVALID
    assert counts == {"signal_group_invalid": 1}


# ---- the flag ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "status"),
    [
        ("notFlagged", FlagStatus.NOT_FLAGGED),
        ("flagged", FlagStatus.FLAGGED),
        ("complete", FlagStatus.COMPLETE),
    ],
)
def test_the_three_graph_flag_values(raw: str, status: FlagStatus) -> None:
    signals, counts = _signals(flag_status=raw)
    assert (signals.flag_status, signals.flag_state) == (status, FlagState.PRESENT)
    assert counts == {}


@pytest.mark.parametrize("raw", ["Flagged", "someday", ""])
def test_another_flag_string_is_unrecognized(raw: str) -> None:
    signals, counts = _signals(flag_status=raw)
    assert (signals.flag_status, signals.flag_state) == (None, FlagState.UNRECOGNIZED)
    assert counts == {"flag_status_unrecognized": 1}


def test_a_non_string_flag_is_invalid() -> None:
    signals, counts = _signals(flag_status=1)
    assert (signals.flag_status, signals.flag_state) == (None, FlagState.INVALID)
    assert counts == {"flag_status_invalid": 1}


def test_a_flag_group_that_is_not_an_object_is_invalid() -> None:
    signals, counts = _raw({"follow_up_flag": "flagged"})
    assert signals is not None
    assert signals.flag_state is FlagState.INVALID
    assert counts == {"signal_group_invalid": 1}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-11-20T17:00:00Z", datetime(2026, 11, 20, 17, tzinfo=UTC)),
        (
            {"dateTime": "2026-11-20T17:00:00.1234567", "timeZone": "UTC"},
            datetime(2026, 11, 20, 17, 0, 0, 123456, tzinfo=UTC),
        ),
        (
            {"dateTime": "2026-11-20T17:00:00", "timeZone": "UTC"},
            datetime(2026, 11, 20, 17, tzinfo=UTC),
        ),
    ],
)
def test_a_flag_date_time_is_rfc_3339_or_graph_utc(raw: object, expected: datetime) -> None:
    signals, counts = _signals(flag_due=raw)
    assert signals.flag_due_utc == expected
    assert counts == {}


@pytest.mark.parametrize(
    "raw",
    [
        {"dateTime": "2026-11-20T17:00:00", "timeZone": "Eastern Standard Time"},
        {"dateTime": "2026-11-20T17:00:00Z", "timeZone": "UTC"},
        {"dateTime": None, "timeZone": "UTC"},
        "tomorrow",
        17,
    ],
)
def test_any_other_flag_date_time_is_dropped_with_a_diagnostic(raw: object) -> None:
    signals, counts = _signals(flag_due=raw)
    assert signals.flag_due_utc is None
    assert signals.flag_state is FlagState.PRESENT
    assert counts == {"flag_time_invalid": 1}


# ---- the conversation index ---------------------------------------------------------------


@pytest.mark.parametrize("children", [0, 1, 3])
def test_a_conversation_index_is_stored_as_hex(children: int) -> None:
    raw = s.conversation_index(children)
    signals, counts = _signals(index=raw)
    assert signals.conversation_index_hex == base64.b64decode(raw).hex()
    assert len(signals.conversation_index_hex) == 44 + 10 * children
    assert counts == {}


@pytest.mark.parametrize(
    "raw",
    [
        "not base64!",
        base64.b64encode(bytes(21)).decode(),
        base64.b64encode(bytes(24)).decode(),
        base64.b64encode(bytes(22 + 5 * 410)).decode(),
        s.conversation_index(1)[:-2],
        12,
    ],
)
def test_a_malformed_conversation_index_is_dropped(raw: object) -> None:
    signals, counts = _signals(index=raw)
    assert signals.conversation_index_hex is None
    assert counts == {"conversation_index_invalid": 1}


# ---- the threading headers -----------------------------------------------------------------


def test_in_reply_to_is_trimmed() -> None:
    signals, counts = _signals(in_reply_to="  <parent@example.invalid>\n")
    assert signals.in_reply_to == "<parent@example.invalid>"
    assert counts == {}


@pytest.mark.parametrize("raw", [5, "<" + "x" * 998 + ">"])
def test_a_malformed_in_reply_to_is_dropped(raw: object) -> None:
    signals, counts = _signals(in_reply_to=raw)
    assert signals.in_reply_to is None
    assert counts == {"in_reply_to_invalid": 1}


def test_references_as_a_list_and_as_a_string_agree() -> None:
    tokens = ["<a@example.invalid>", "<b@example.invalid>"]
    as_list, _ = _signals(references=tokens)
    as_string, counts = _signals(references="  <a@example.invalid>\n\t<b@example.invalid> ")
    assert as_list.references == as_string.references == tuple(tokens)
    assert counts == {}


def test_references_keep_the_last_100() -> None:
    tokens = [f"<ref-{n:03d}@example.invalid>" for n in range(130)]
    signals, counts = _signals(references=" ".join(tokens))
    assert len(signals.references) == MAX_REFERENCES
    assert signals.references == tuple(tokens[-MAX_REFERENCES:])
    assert signals.references[0] == "<ref-030@example.invalid>"
    assert counts == {"references_truncated": 1}


@pytest.mark.parametrize("raw", [[1, 2], {"a": 1}, 7, "no tokens here"])
def test_malformed_references_are_dropped(raw: object) -> None:
    signals, counts = _signals(references=raw)
    assert signals.references == ()
    assert counts == {"references_invalid": 1}


def test_a_null_references_or_header_group_is_absent() -> None:
    signals, counts = _signals(references=None, in_reply_to=None)
    assert (signals.in_reply_to, signals.references) == (None, ())
    assert counts == {}


# ---- supplementary -------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "value"), [(True, True), (False, False), (None, False)])
def test_supplementary_is_a_bool(raw: object, value: bool) -> None:
    signals, counts = _signals(supplementary=raw)
    assert signals.supplementary is value
    assert counts == {}


@pytest.mark.parametrize("raw", ["true", 1, 0])
def test_a_non_bool_supplementary_is_false_with_a_diagnostic(raw: object) -> None:
    signals, counts = _signals(supplementary=raw)
    assert signals.supplementary is False
    assert counts == {"supplementary_invalid": 1}


# ---- records and the committed fixture -----------------------------------------------------


def test_a_quarantined_record_carries_no_signals_and_no_signal_diagnostic() -> None:
    record = s.with_signals(s.message(1), verb=True)
    del record["timestamps"]
    parsed = _parse(record)
    assert parsed.publication is not None
    (outcome,) = parsed.publication.records
    assert outcome.classification is RecordClassification.QUARANTINED
    assert outcome.message is None
    assert DiagnosticCode.LAST_VERB_INVALID.value not in parsed.diagnostics.code_counts


def test_an_out_of_window_supplementary_record_keeps_its_signals() -> None:
    record = s.with_signals(s.message(1, selected="2026-11-10T12:00:00Z"), supplementary=True)
    parsed = _parse(record)
    assert parsed.publication is not None
    (outcome,) = parsed.publication.records
    assert outcome.classification is RecordClassification.OUT_OF_WINDOW
    assert outcome.message is not None and outcome.message.signals is not None
    assert outcome.message.signals.supplementary is True


def test_the_committed_signals_fixture() -> None:
    data = (s.HERE / "signals_publication.json").read_bytes()
    assert data == s.encode(s.SIGNALS_COMMITTED["signals_publication.json"]())
    assert json.loads(data)["schema_version"] == "2.1.0"
    parsed = parse_publication(data)
    assert parsed.publication is not None
    records = parsed.publication.records
    assert [r.classification.value for r in records] == [
        "accepted",
        "accepted",
        "accepted",
        "accepted",
        "accepted",
        "out_of_window",
    ]
    signals = [r.message.signals if r.message else None for r in records]
    assert [x is None for x in signals] == [False, False, False, False, True, False]
    assert dict(parsed.diagnostics.code_counts) == {
        "conversation_index_invalid": 1,
        "flag_status_unrecognized": 1,
        "last_verb_invalid": 1,
        "out_of_window": 1,
    }


# ---- corrective cycle 1: the `unique_body` declarations (ruling F1) ----------------


def _rich_record(**unique: object) -> dict[str, Any]:
    record = s.richen(s.message(1))
    record["unique_body"].update(unique)
    return record


def _parsed_rich(record: dict[str, Any]) -> tuple[Any, dict[str, int]]:
    parsed = parse_publication(
        json.dumps(s.publication([record], copy.deepcopy(WINDOW), version="2.1.0")).encode()
    )
    assert parsed.publication is not None
    (outcome,) = parsed.publication.records
    assert outcome.message is not None
    return outcome, dict(parsed.diagnostics.code_counts)


@pytest.mark.parametrize(
    ("derivation", "expected"),
    [("html_to_text_new_only_v1", True), ("html_to_text_v1", False), ("", False), (None, None)],
)
def test_the_new_only_derivation_is_a_comparison_never_the_string(
    derivation: object, expected: bool | None
) -> None:
    outcome, counts = _parsed_rich(_rich_record(derivation=derivation))
    signals = outcome.message.signals
    assert signals is not None  # the key alone gives the record a signal row
    assert signals.unique_body_new_only is expected
    assert "html_to_text" not in repr(signals)
    assert counts == {}


def test_a_non_string_derivation_is_null_with_a_diagnostic() -> None:
    outcome, counts = _parsed_rich(_rich_record(derivation=7))
    assert outcome.message.signals.unique_body_new_only is None
    assert counts == {"unique_body_derivation_invalid": 1}


@pytest.mark.parametrize(("raw", "expected"), [(True, True), (False, False), (None, None)])
def test_truncated_at_quote_is_a_strict_bool(raw: object, expected: bool | None) -> None:
    outcome, counts = _parsed_rich(_rich_record(truncated_at_quote=raw))
    assert outcome.message.signals.unique_body_truncated_at_quote is expected
    assert counts == {}


@pytest.mark.parametrize("raw", ["true", 1, 0])
def test_a_non_bool_truncated_at_quote_is_null_with_a_diagnostic(raw: object) -> None:
    outcome, counts = _parsed_rich(_rich_record(truncated_at_quote=raw))
    assert outcome.message.signals.unique_body_truncated_at_quote is None
    assert counts == {"unique_body_truncated_at_quote_invalid": 1}


def test_the_declarations_change_nothing_in_the_unique_body_parse() -> None:
    plain, _ = _parsed_rich(s.richen(s.message(1)))
    declared, _ = _parsed_rich(
        _rich_record(derivation="html_to_text_new_only_v1", truncated_at_quote=True)
    )
    assert plain.message.signals is None
    assert declared.message.unique_body == plain.message.unique_body
    assert declared.message.unique_body.integrity is plain.message.unique_body.integrity
    assert (declared.classification, declared.reasons) == (plain.classification, plain.reasons)
    assert dataclasses.replace(declared.message, signals=None) == plain.message


def test_without_unique_body_keys_the_declarations_are_null() -> None:
    signals, _ = _signals()
    assert (signals.unique_body_new_only, signals.unique_body_truncated_at_quote) == (None, None)


# ---- corrective cycle 1: printable-ASCII Message-IDs (ruling F2) and bounds (F3) -----


def _ascii_signals(**overrides: Any) -> tuple[MessageSignals, dict[str, int]]:  # noqa: ANN401
    """As `_signals`, but encoded with escapes, so a lone surrogate survives encoding."""
    record = s.with_signals(s.message(1), **overrides)
    parsed = parse_publication(
        json.dumps(s.publication([record], copy.deepcopy(WINDOW), version="2.1.0")).encode()
    )
    assert parsed.publication is not None
    (outcome,) = parsed.publication.records
    assert outcome.classification is RecordClassification.ACCEPTED
    assert outcome.message is not None and outcome.message.signals is not None
    return outcome.message.signals, dict(parsed.diagnostics.code_counts)


UNPRINTABLE: Final = {
    "nul": "<a\x00b@example.invalid>",
    "lone_surrogate": "<a\ud800b@example.invalid>",
    "bell": "<a\x07b@example.invalid>",
    "delete": "<a\x7fb@example.invalid>",
    "non_ascii": "<café@example.invalid>",
    "inner_space": "<a b@example.invalid>",
}


@pytest.mark.parametrize("value", list(UNPRINTABLE.values()), ids=list(UNPRINTABLE))
def test_an_in_reply_to_that_is_not_printable_ascii_is_dropped(value: str) -> None:
    signals, counts = _ascii_signals(in_reply_to=value)
    assert signals.in_reply_to is None
    assert counts == {"in_reply_to_invalid": 1}


@pytest.mark.parametrize(
    "value", [v for k, v in UNPRINTABLE.items() if k != "inner_space"], ids=lambda v: repr(v)
)
def test_a_reference_token_that_is_not_printable_ascii_is_dropped(value: str) -> None:
    signals, counts = _ascii_signals(references=[value, "<ok@example.invalid>"])
    assert signals.references == ("<ok@example.invalid>",)
    assert counts == {"references_invalid": 1}


@pytest.mark.parametrize("value", ["   ", "\t\n", ""])
def test_a_whitespace_only_in_reply_to_is_absent(value: str) -> None:
    signals, counts = _signals(in_reply_to=value)
    assert signals.in_reply_to is None
    assert counts == {}


def test_a_reference_token_longer_than_998_is_dropped() -> None:
    longest = "<" + "x" * 996 + ">"
    too_long = "<" + "y" * 997 + ">"
    assert (len(longest), len(too_long)) == (998, 999)
    signals, counts = _signals(references=[too_long, longest])
    assert signals.references == (longest,)
    assert counts == {"references_invalid": 1}
