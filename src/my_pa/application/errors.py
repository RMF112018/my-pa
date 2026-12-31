"""How an internal failure becomes one of the eleven public errors.

`docs/specs` section 10 fixes the taxonomy and then constrains what an error may
carry: no path, no provider detail, no query text, no stack trace, no database
detail, no credential, and no evidence of whether a denied object exists. Two
things here make that structural rather than a rule to remember.

**The message is a constant keyed by the code.** `_MESSAGES` is the whole set of
sentences this system can produce, and `problem_detail` looks the sentence up
rather than accepting one. There is no parameter a caller could interpolate a
rejected value into, so the "rejected value {x}" leak has nowhere to happen. The
messages are deliberately flat and uninformative in the same way the fixture
provider's single denial sentence is: `denied` and `not_found` share the posture
that a caller must not be able to subtract one answer from another to learn that
something exists.

**Acceptable values come from the vocabulary, never from the request.** An
`invalid_request` that rejected a closed-vocabulary field also lists what that
field accepts (`ProblemDetail.allowed_values`). The list is either handed over
explicitly by the raise site -- `invalid_choice` for an enum, or the
`allowed_values` keyword for a vocabulary only known at run time -- or looked up
in `error_vocabularies.STATIC_VOCABULARIES` by detail. Either way it is a
vocabulary the service declares, so it adds nothing a caller could not read in
the published schema, and the rejected value still has nowhere to go.

**Detail is a closed token, not free text.** `ProblemDetail.safe_details` already
bounds an entry to a short lowercase token, and every value this module supplies
comes from `SafeDetail` below. A field name or a limit name is actionable; a
value is a disclosure, and there is no code path here that can pass one.

The exception types are one per code rather than one type with a code attribute,
because the classification is made at the point the failure is understood — a
`TraversalDeniedError` is `denied` where a `VersionChangedError` is `conflict`,
and those are decisions, not lookups. Raising the right type is how a use case
records which decision it made.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from enum import Enum, StrEnum
from types import MappingProxyType

from my_pa.contracts.v1.errors import (
    MAX_ALLOWED_VALUE_ENTRIES,
    MAX_BARE_RECORD_IDS,
    AllowedValues,
    BareRecordId,
    ErrorCode,
    ProblemDetail,
    is_allowed_value_token,
    retry_guidance_for,
)

__all__ = [
    "AmbiguousRequestError",
    "ApplicationError",
    "BareRecordIdError",
    "ConflictError",
    "DeniedError",
    "InternalError",
    "InvalidRequestError",
    "NotFoundError",
    "QuarantinedError",
    "RateLimitedError",
    "SafeDetail",
    "UnavailableError",
    "UnsupportedError",
    "invalid_choice",
    "problem_detail",
]


class SafeDetail(StrEnum):
    """Every token this layer may put in `safe_details`.

    Closed, because the field is the one remaining place a value could reach a
    public error. Each names a field, a bound, or a subject — never what was in
    one. New members are added with the code that can report them.
    """

    #: Which request field was rejected.
    SOURCE_ID = "source_id"
    SOURCE_OBJECT_ID = "source_object_id"
    ENROLLMENT_ID = "enrollment_id"
    OPERATION_ID = "operation_id"
    KNOWLEDGE_ID = "knowledge_id"
    CAPTURE_ID = "capture_id"
    VERSION_ID = "version_id"
    REVIEW_CASE_ID = "review_case_id"
    EXPECTED_REVIEW_VERSION = "expected_review_version"
    DISPOSITION = "disposition"
    CORRECTED_VALUE = "corrected_value"
    CAPTURE_KIND = "capture_kind"
    CONTEXT_SOURCE_OBJECT_ID = "context_source_object_id"
    CONTEXT_SOURCE_VERSION_ID = "context_source_version_id"
    TEXT = "text"
    DISPLAY_LABEL = "display_label"
    CLIENT_CREATED_AT = "client_created_at"
    OCCURRED_AT = "occurred_at"
    QUERY = "query"
    CURSOR = "cursor"
    PAGE_SIZE = "page_size"
    SNIPPET_WORDS = "snippet_words"
    MAX_BYTES = "max_bytes"
    MAX_ITEMS = "max_items"
    MAX_CHARACTERS = "max_characters"
    DEPTH = "depth"
    MEDIA_TYPES = "media_types"
    IDEMPOTENCY_KEY = "idempotency_key"
    SELECTOR = "selector"
    #: The request's `purpose` is not a purpose at all. Listed with the purposes
    #: the requested operation permits, never with the value that was sent.
    PURPOSE = "purpose"
    REPRESENTATION = "representation"
    SUBJECT = "subject"
    CONVERSATION_CONTEXT = "conversation_context"
    SUBJECT_HINTS = "subject_hints"
    REQUESTED_PLANES = "requested_planes"
    TARGET_ID = "target_id"
    ACTION = "action"
    ALIAS = "alias"
    #: The managed-document plane's own fields (WP-28). Each names a field and
    #: never its value, exactly as every member above does — `TITLE` says the
    #: title was refused and never what it said, and `CONTENT` says the bytes
    #: were refused and carries none of them.
    DOCUMENT_ID = "document_id"
    EXPECTED_VERSION_NUMBER = "expected_version_number"
    TITLE = "title"
    NAME = "name"
    PROJECT_ID = "project_id"
    PROJECT_NUMBER = "project_number"
    #: Publish completeness. Field names only; `DUE_AT` (`due_at`) is not `due_date`.
    CONSTRAINT_PUBLISH_INCOMPLETE = "constraint_publish_incomplete"
    CATEGORY_ID = "category_id"
    DESCRIPTION = "description"
    DATE_IDENTIFIED = "date_identified"
    DUE_DATE = "due_date"
    BIC = "bic"
    CONSTRAINT_PUBLISH_CATEGORY_INACTIVE = "constraint_publish_category_not_active"
    CONSTRAINT_PUBLISH_QUALITY = "constraint_publish_quality_not_normal"
    CONSTRAINT_ID = "constraint_id"
    SITUATION_ID = "situation_id"
    DUE_AT = "due_at"
    MEDIA_TYPE = "media_type"
    CONTENT = "content"
    LIMIT = "limit"
    #: Which bound refused the request.
    MAX_ENROLLMENT_DEPTH = "max_enrollment_depth"
    MAX_CAPTURE_CHARACTERS = "max_capture_characters"
    MAX_DISPLAY_LABEL_CHARACTERS = "max_display_label_characters"
    #: Why a scope could not be resolved to exactly one grant.
    MULTIPLE_ENROLLMENTS_COVER_THE_SCOPE = "multiple_enrollments_cover_the_scope"
    #: What the extractor said about an object's content type.
    MEDIA_TYPE_NOT_EXTRACTABLE = "media_type_not_extractable"
    PROCESSING_STOPPED = "processing_stopped"
    #: The task-read plane's own fields (WP-TM-03). `TASK_ID` names the request
    #: field, exactly as `DOCUMENT_ID` and `CAPTURE_ID` do for their own planes;
    #: `LIFECYCLE_STATE` and `PRIORITY` name the two structured filters
    #: `tasks.list` accepts, and each says only that the filter value was
    #: rejected, never what it was.
    TASK_ID = "task_id"
    LIFECYCLE_STATE = "lifecycle_state"
    PRIORITY = "priority"
    #: The task-write plane's own fields (WP-TM-04). Each names a field and
    #: never its value, exactly as every member above does. `EXPECTED_VERSION`
    #: says the version was rejected, `ORIGIN_EVIDENCE_REF` says the evidence
    #: reference was rejected, and so on. `SCHEDULED_AT`, `DEFERRED_UNTIL`, and
    #: `CLOSURE_EVIDENCE_REF` are task-specific fields that may be rejected.
    #: `BULK_OPERATION_ID` names the bulk operation identifier, and `MUTATIONS`
    #: says the mutations list was rejected.
    EXPECTED_VERSION = "expected_version"
    ORIGIN_EVIDENCE_REF = "origin_evidence_ref"
    ORIGIN_KIND = "origin_kind"
    SCHEDULED_AT = "scheduled_at"
    DEFERRED_UNTIL = "deferred_until"
    CLOSURE_EVIDENCE_REF = "closure_evidence_ref"
    #: WP-TUX-01 Task comment body field name only — never the authored text.
    COMMENT_BODY = "body"
    INVALID_EVIDENCE_REFERENCE = "invalid_evidence_reference"
    REVIEW_DECISION_ID = "review_decision_id"
    BULK_OPERATION_ID = "bulk_operation_id"
    MUTATIONS = "mutations"
    #: The Commitment plane's own fields (WP-TM-05), each naming a field and
    #: never its value, exactly as every member above does.
    #: `COUNTERPARTY_ENTITY_ID` says the counterparty identifier was rejected
    #: — malformed, or, where a caller supplied more than one plausible
    #: candidate for it, ambiguous. `COMMITMENT_ID` names the request field,
    #: exactly as `TASK_ID` does for the task plane.
    COUNTERPARTY_ENTITY_ID = "counterparty_entity_id"
    COMMITMENT_ID = "commitment_id"
    #: The GoodNotes semantic plane's own fields (GN-04). Each names a field and
    #: never its value. Transcription is data and is never echoed here.
    RUN_ID = "run_id"
    AUTHORIZATION_ID = "authorization_id"
    CAMPAIGN_CLASS = "campaign_class"
    REPETITION = "repetition"
    PAGE_VERSION_ID = "page_version_id"
    CONTENT_SHA256 = "content_sha256"
    SCHEMA_VERSION = "schema_version"
    ANALYZER_NAME = "analyzer_name"
    ANALYZER_VERSION = "analyzer_version"
    SEGMENTS = "segments"
    GEOMETRY = "geometry"
    TRANSCRIPTION = "transcription"
    OCCURRENCE_ID = "occurrence_id"
    NOTEBOOK_ID = "notebook_id"
    CANDIDATE_TAGS = "candidate_tags"
    RANKED_CANDIDATES = "ranked_candidates"
    CONFIDENCE = "confidence"
    #: Intelligence Artifact / Report plane. Each names a field and never its
    #: value. Markdown bodies and source URLs are data and are never echoed.
    CYCLE_RUN_ID = "cycle_run_id"
    #: `reports.begin_cycle` named a `cycle_id` the catalog does not define.
    CYCLE_ID = "cycle_id"
    #: A new `reports.commit` or `reports.record_run_state` named a cycle that
    #: the daily cycle scheduler has already closed. Rides on `conflict` after
    #: `CYCLE_RUN_ID` (ADR-010 amendment of 2026-11-20).
    CYCLE_CLOSED = "cycle_closed"
    ARTIFACT_ID = "artifact_id"
    FOCUS_AREA_ID = "focus_area_id"
    STAGE = "stage"
    ARTIFACT_KIND = "artifact_kind"
    SOURCE_LANE = "source_lane"
    REPORT_DATE = "report_date"
    SET_ID = "set_id"
    DEPENDENCY_REPORT_IDS = "dependency_report_ids"
    PROVENANCE = "provenance"
    STRUCTURED_CONTENT = "structured_content"
    BODY_MARKDOWN = "body_markdown"
    ADVISORY_DIGEST = "advisory_digest"
    ARTIFACT_STATE = "artifact_state"
    #: Why the Report plane refused a named pipeline dependency. Each rides
    #: after `DEPENDENCY_REPORT_IDS`, which names the field, and names the rule
    #: that refused -- never which id, never what it held. `DEPENDENCY_MISSING`
    #: answers an unknown id and another Principal's id alike, so a caller cannot
    #: subtract one answer from the other. `DEPENDENCY_STALE` rides on
    #: `conflict`, because re-resolving the set and retrying can succeed; every
    #: other reason is `invalid_request`. `DEPENDENCY_PARTIAL_INPUT` is a `final`
    #: claim over a `partial` input and rides with `ARTIFACT_STATE`, the field to
    #: change. There is deliberately no "missing lane" reason: which source lanes
    #: a focus area runs is an operator decision, not a server rule.
    DEPENDENCY_MISSING = "dependency_missing"
    DEPENDENCY_WRONG_CYCLE = "dependency_wrong_cycle"
    DEPENDENCY_WRONG_FOCUS = "dependency_wrong_focus"
    DEPENDENCY_WRONG_STAGE = "dependency_wrong_stage"
    DEPENDENCY_DUPLICATE_LANE = "dependency_duplicate_lane"
    DEPENDENCY_COUNT = "dependency_count"
    DEPENDENCY_STALE = "dependency_stale"
    DEPENDENCY_PARTIAL_INPUT = "dependency_partial_input"
    #: `reports.record_run_state` claimed `succeeded` for a coordinate that has
    #: no current artifact head in that cycle. Commit the artifact first; the
    #: commit itself records the succeeded run.
    RUN_STATE_WITHOUT_ARTIFACT = "run_state_without_artifact"
    #: The Relationship Memory plane. Field *names* only, as every member here
    #: is: `STATEMENT` names the field a malformed note arrived in and never
    #: carries the note, which is the whole reason this enum is a closed token
    #: set rather than a formatted message.
    MEMORY_ID = "memory_id"
    MEMORY_KIND = "memory_kind"
    SUBJECT_ENTITY_ID = "subject_entity_id"
    STATEMENT = "statement"
    STRUCTURED_VALUE = "structured_value"
    CONTEXT_LINKS = "context_links"
    PINNED = "pinned"
    LIFECYCLE = "lifecycle"
    KINDS = "kinds"
    AS_OF = "as_of"
    EFFECTIVE_FROM = "effective_from"
    EFFECTIVE_TO = "effective_to"
    CORRECTION_REASON = "correction_reason"
    INCLUDE_STATEMENT = "include_statement"
    OBSERVED_AT = "observed_at"
    #: The entity plane's authoring fields (WP-RI-A-02). Field *names* only, as
    #: every member here is. `ENTITY_ID` is new and was overdue: `entities.get`
    #: answered a missing entity with `TARGET_ID`, which is the generic token
    #: and says nothing about which of a request's several identifiers was the
    #: one that did not resolve. A write naming an entity, an identifier and a
    #: cursor at once needs three tokens, not one repeated.
    ENTITY_ID = "entity_id"
    ENTITY_TYPE = "entity_type"
    IDENTIFIER_ID = "identifier_id"
    ALIAS_ID = "alias_id"
    ALIAS_TYPE = "alias_type"
    NAMESPACE = "namespace"
    DISPLAY_NAME = "display_name"
    DISPLAY_VALUE = "display_value"
    CANONICAL_NAME = "canonical_name"
    STATUS = "status"
    REASON = "reason"
    EVIDENCE = "evidence"
    IDENTIFIERS = "identifiers"
    ALIASES = "aliases"
    STATES = "states"
    NAMESPACES = "namespaces"
    ALIAS_TYPES = "alias_types"
    EXPECTED_IDENTIFIER_VERSION = "expected_identifier_version"
    EXPECTED_ALIAS_VERSION = "expected_alias_version"
    #: The completion contract's stable outcome codes, carried as details on the
    #: eleven public error codes rather than as new members of `ErrorCode`.
    #:
    #: **Each names an outcome, and the public code alone cannot.** `conflict`
    #: is one code covering a stale version, a spent idempotency key, a
    #: duplicated fact and an address two entities claim — four different next
    #: actions, and a caller told only `conflict` has to guess which. These
    #: tokens are what the contract fixes, so they are what the token set
    #: carries.
    #:
    #: They are deliberately distinct from the field names above.
    #: `EXPECTED_VERSION` says the field was malformed; `STALE_VERSION` says it
    #: was well-formed and no longer current. `IDEMPOTENCY_KEY` says the key was
    #: malformed; `IDEMPOTENCY_CONFLICT` says it is bound to a different
    #: request. Collapsing either pair would make a caller's own correctable
    #: mistake indistinguishable from a state it has to re-read.
    AMBIGUOUS_IDENTITY = "ambiguous_identity"
    CONFLICTED_IDENTIFIER = "conflicted_identifier"
    HISTORICAL_ENTITY = "historical_entity"
    STALE_VERSION = "stale_version"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    DUPLICATE_FACT = "duplicate_fact"
    EVIDENCE_INVALID = "evidence_invalid"
    #: Not a conflict and not the caller's fault: a binding the store could not
    #: settle against a concurrent retirement, which is `unavailable` and
    #: retryable. Named so a caller can tell it from `CONFLICTED_IDENTIFIER`,
    #: which is permanent and must not be retried.
    CONCURRENT_RETIREMENT = "concurrent_retirement"
    #: The entity plane's directed-relationship writes (WP-RI-A-03). Field
    #: *names* only, as every member here is. Two of them are worth stating
    #: plainly: `REASON` — declared with the authoring fields above and shared
    #: with them — says the explanation attached to an `end` was refused and
    #: never carries a word of it, and `EVIDENCE_REFS` says a cited reference
    #: was refused without saying which one or whether it exists — which is the
    #: same collapse `NotFoundError` makes, kept here so a caller cannot
    #: subtract one answer from another to learn what another Principal holds.
    #: `ENTITY_ID` is shared with the authoring block for the same reason and is
    #: not redeclared: one token, one meaning, across all of `entities.`.
    FROM_ENTITY_ID = "from_entity_id"
    TO_ENTITY_ID = "to_entity_id"
    SCOPE_ENTITY_ID = "scope_entity_id"
    ASSIGNMENT_ID = "assignment_id"
    ASSIGNMENT_TYPE = "assignment_type"
    RELATIONSHIP_ID = "relationship_id"
    RELATIONSHIP_TYPE = "relationship_type"
    RELATIONSHIP_TYPES = "relationship_types"
    FOCUS_ENTITY_ID = "focus_entity_id"
    HOPS = "hops"
    POSITIONS = "positions"
    ROLE = "role"
    DISCIPLINE = "discipline"
    RESPONSIBILITY_CLASS = "responsibility_class"
    EXPECTED_ENTITY_VERSION = "expected_entity_version"
    EXPECTED_SCOPE_VERSION = "expected_scope_version"
    EVIDENCE_REFS = "evidence_refs"
    END_NOW = "end_now"
    ACTIVE_ONLY = "active_only"
    #: The observation and resolution surface (WP-RI-A-04). The field tokens
    #: name a field and never carry its value -- `OBSERVED_VALUE` is the token
    #: `observed_value`, which is what a caller needs in order to correct the
    #: request, and the name or address it rejected stays where it was sent.
    #: `ENTITY_ID`, `ENTITY_TYPE`, `CANONICAL_NAME` and `REASON` are declared
    #: with the authoring fields above and shared with this surface rather than
    #: redeclared: one token, one meaning, across all of `entities.`.
    OBSERVATION_ID = "observation_id"
    OBSERVATION_KIND = "observation_kind"
    OBSERVATION_AUTHORITY = "observation_authority"
    OBSERVED_VALUE = "observed_value"
    MENTION_DISPLAY_NAME = "mention_display_name"
    SOURCE_VERSION_ID = "source_version_id"
    CAPTURE_VERSION_ID = "capture_version_id"
    EXPECTED_RESOLUTION_VERSION = "expected_resolution_version"
    REJECTED_ENTITY_ID = "rejected_entity_id"
    #: The fifth verdict the Relationship Intelligence contract fixes as a
    #: stable problem, beside the four the authoring block already declares
    #: (`AMBIGUOUS_IDENTITY`, `CONFLICTED_IDENTIFIER`, `HISTORICAL_ENTITY` and
    #: `EVIDENCE_INVALID`). It is a `safe_details` token over the existing
    #: eleven `ErrorCode` members rather than a new member of that enum: the
    #: code says what class of failure this is and the detail says which rule
    #: refused, and a twelfth code would make every reader that switches on the
    #: eleven wrong.
    REVIEW_REQUIRED = "review_required"
    #: Governed identity correction (WP-RI-06). Four tokens over the existing
    #: eleven `ErrorCode` members, declared on the same argument the completion
    #: contract's outcome codes above are: the code says what class of failure
    #: this is and the detail says which rule refused.
    #:
    #: `PREVIEW_EXPIRED` and `PREVIEW_STALE` are both `conflict` and are
    #: deliberately different tokens, because the next action differs: an expired
    #: preview needs a fresh one, and a stale one needs the operator to re-read
    #: what changed before asking for a fresh one.
    #:
    #: **`PREVIEW_STALE` covers a mismatched digest as well as version drift,
    #: and the collapse is deliberate.** A caller that could tell "your preview
    #: is for different entities" from "your preview is for these entities at
    #: different versions" learns which half of a forged token was wrong, which
    #: is a probe. Both answers require the same thing -- ask for a new preview
    #: and read it -- so one token is the whole of what a caller can act on.
    #:
    #: `OPERATOR_REQUIRED` is `denied` and says the acting context declared no
    #: operator authority. It is distinct from `REVIEW_REQUIRED`: a reviewer who
    #: may decide an identity-correction proposal still may not execute one, and
    #: a caller told the wrong token would go and find a reviewer.
    #:
    #: `IDENTITY_CORRECTION_CONFLICT` is the blocking-conflict answer -- a
    #: preview already consumed, or a record family this phase cannot transform
    #: with reversible lineage. It names no record, because a merge blocker is a
    #: statement about somebody's identity and the enumeration belongs in the
    #: preview the operator asked for, not in an error a client logs.
    PREVIEW_EXPIRED = "preview_expired"
    PREVIEW_STALE = "preview_stale"
    OPERATOR_REQUIRED = "operator_required"
    IDENTITY_CORRECTION_CONFLICT = "identity_correction_conflict"
    #: The transport fields `WP-RI-B-05` and `WP-RI-B-06` accept, which nothing
    #: else names.
    #: Each is the transport field's own name, which is this enum's rule -- a
    #: token names a *field* and never a value -- and each is added rather than
    #: reused because no existing member names the same field. `PAYLOAD` is the
    #: one worth arguing about: a proposal's `payload` is a nested object whose
    #: admitted names come from the kind, so a refusal of a name inside it is
    #: still a refusal of `payload`, and a token per admitted name would restate
    #: every kind's schema here.
    #:
    #: **Four tokens B4 offered and this package declined**, recorded here so
    #: the decision is legible rather than a silence: `CORRECTION_PATCH`,
    #: `SUBJECT_KIND`, `PROPOSAL_STATE` and a repointing of a Review reason from
    #: `ACTION` to `REASON`. Every one of the four sites already names a field
    #: and discloses nothing, which is the whole of this enum's rule, so they are
    #: imprecise rather than unsafe. The sharpest of them, `CORRECTED_VALUE` on a
    #: refused `correction_patch`, cannot be made exact by a token alone:
    #: `_review_decide` catches one `ReviewCorrectionError` raised by both the
    #: bounded-string path and the typed-patch path, so reporting
    #: `correction_patch` there would replace an imprecise token with a wrong one
    #: for half the refusals. Making it exact needs the domain error to carry
    #: which field failed, which is a change to `domain/capture/review.py` that no
    #: Phase B contract asks for.
    PROPOSAL_KIND = "kind"
    PAYLOAD = "payload"
    PROPOSED_BY = "proposed_by"
    MERGED_AWAY = "merged_away"
    PREVIEW_ID = "preview_id"
    PREVIEW_DIGEST = "preview_digest"
    CHOICES = "choices"

    #: `RI-ENT-WP-11`'s record-family write fields. One token per field a
    #: command can actually refuse, added with the code that reports it, which
    #: is what this enum's own docstring asks for.
    #:
    #: **A token per field rather than one per family.** A caller told
    #: `target_id` when the value it got wrong was `name_type_code` learns which
    #: request failed and not which part of it, and these commands carry up to
    #: fifteen caller-supplied fields each. The lifecycle writes already set the
    #: precedent -- `assignment_id`, `alias_id`, `identifier_id` are three
    #: tokens for three identifiers rather than one shared `record_id`.
    #:
    #: Each names a *field*, never a value: which key was rejected, and nothing
    #: about what was in it. A display value, an address line and a job title
    #: are exactly the content this vocabulary exists to keep out of a public
    #: error, and none of them is echoed by naming the key it arrived under.
    ENTITY_NAME_ID = "entity_name_id"
    NAME_TYPE_CODE = "name_type_code"
    IS_PREFERRED = "is_preferred"
    ENTITY_ADDRESS_ID = "entity_address_id"
    ADDRESS_TYPE_CODE = "address_type_code"
    RAW_VALUE = "raw_value"
    LINE1 = "line1"
    LINE2 = "line2"
    CITY = "city"
    REGION = "region"
    POSTAL_CODE = "postal_code"
    COUNTRY = "country"
    LABEL = "label"
    COMMUNICATION_METHOD_ID = "communication_method_id"
    METHOD_TYPE_CODE = "method_type_code"
    USAGE_CONTEXT_CODE = "usage_context_code"
    VERIFICATION_STATUS_CODE = "verification_status_code"
    LINKED_EXTERNAL_IDENTIFIER_ID = "linked_external_identifier_id"
    PARTICIPATION_ID = "participation_id"
    PROJECT_ENTITY_ID = "project_entity_id"
    PARTICIPANT_ENTITY_ID = "participant_entity_id"
    PROJECT_DISPLAY_NAME = "project_display_name"
    ROLE_BASIS_CODE = "role_basis_code"
    STAKEHOLDER_SIDE_CODE = "stakeholder_side_code"
    STAKEHOLDER_CLASS_CODE = "stakeholder_class_code"
    RELATIONSHIP_STATUS_CODE = "relationship_status_code"
    ROLE_CODE = "role_code"
    ROLE_TEXT = "role_text"
    DISCIPLINE_CODE = "discipline_code"
    DISCIPLINE_TEXT = "discipline_text"
    SCOPE_TEXT = "scope_text"
    AFFILIATION_ID = "affiliation_id"
    PERSON_ENTITY_ID = "person_entity_id"
    AFFILIATION_TYPE_CODE = "affiliation_type_code"
    ORGANIZATION_ENTITY_ID = "organization_entity_id"
    JOB_TITLE = "job_title"
    #: The Meeting records plane (WP-MTG-04, package section 35.16). Field
    #: *names* only, as every member here is: `NOTES` says the note content was
    #: refused and never carries a word of it, and `VIRTUAL_MEETING_URL` says the
    #: link was refused without echoing it. `DESCRIPTION` is not redeclared: the
    #: Constraint publish block above already names that field, and one token has
    #: one meaning. `TITLE`, `STATUS`, `DOCUMENT_ID`, `PROJECT_ID`, `ENTITY_ID`,
    #: `EXPECTED_VERSION`, `IDEMPOTENCY_KEY`, `CURSOR`, `QUERY`, `PAGE_SIZE`,
    #: `MUTATIONS`, `STALE_VERSION` and `IDEMPOTENCY_CONFLICT` are reused for the
    #: same reason. Each value equals a `domain.meeting.model.MeetingErrorField`
    #: value, so the Meeting error translation is a lookup and never a new token.
    MEETING_ID = "meeting_id"
    MEETING_SERIES_ID = "meeting_series_id"
    ATTENDEES = "attendees"
    ATTENDEE_ID = "attendee_id"
    ATTACHMENT_ID = "attachment_id"
    TIMEZONE_NAME = "timezone_name"
    START_AT = "start_at"
    END_AT = "end_at"
    VIRTUAL_MEETING_URL = "virtual_meeting_url"
    NOTES = "notes"
    SERIES_SELECTOR = "series_selector"
    DUPLICATE_ATTENDEE = "duplicate_attendee"
    ORGANIZER = "organizer"
    LOCATION_TEXT = "location_text"
    RESPONSE_STATUS = "response_status"
    CLEAR_FIELDS = "clear_fields"
    #: ADR-020 C2: the Meeting prep brief field, named and never its content.
    PREP = "prep"
    #: Communications intelligence WP2 (ruling D6): `meetings.update` would move
    #: or detach a provider-bound Meeting's series. Names the refusal, never the
    #: binding.
    MEETING_SERIES_CHANGE_REFUSED_PROVIDER_BOUND = "meeting_series_change_refused_provider_bound"
    #: Communications intelligence WP2-W3 (`meetings.provider.bind`, ruling
    #: D10): the provider key's fields, then the closed bind/unbind refusals.
    #: Each names a field or a rule, never a key value, a binding or the other
    #: Meeting a key is bound to. `ACTION` is reused.
    CALENDAR_REF = "calendar_ref"
    ICAL_UID = "ical_uid"
    OCCURRENCE_ORIGINAL_START_UTC = "occurrence_original_start_utc"
    SERIES_ICAL_UID = "series_ical_uid"
    PROVIDER_EVENT_ID = "provider_event_id"
    PROVIDER_EVENT_ID_FORMAT = "provider_event_id_format"
    MEETING_ALREADY_PROVIDER_BOUND = "meeting_already_provider_bound"
    MEETING_NOT_PROVIDER_BOUND = "meeting_not_provider_bound"
    PROVIDER_KEY_BOUND_TO_ANOTHER_MEETING = "provider_key_bound_to_another_meeting"
    PROVIDER_BINDING_KIND_CONFLICT = "provider_binding_kind_conflict"
    PROVIDER_BINDING_REQUIRES_SERIES = "provider_binding_requires_series"
    PROVIDER_SERIES_BINDING_CONFLICT = "provider_series_binding_conflict"
    #: Communications intelligence WP3b-S4 (`meetings.provider.review` and
    #: `meetings.provider.reconcile`, rulings D2, D6): the adopt flag, the
    #: reconcile batch and the opaque staged-event reference. Each names a
    #: field, never a value. `ACTION`, `CURSOR` and `PAGE_SIZE` are reused.
    ADOPT_PROVIDER_SERIES = "adopt_provider_series"
    ITEMS = "items"
    PROVIDER_EVENT_REF = "provider_event_ref"
    #: The Record Event feed (WP-RE-06): the requested family narrowing was
    #: empty, named an unknown family or repeated one. `CURSOR` and `PAGE_SIZE`
    #: are reused for the feed's other two fields.
    RECORD_FAMILIES = "record_families"
    #: The Capture root lifecycle plane (CRL-WP-03). `EXPECTED_LIFECYCLE_REVISION`
    #: names the precondition field: under `invalid_request` it was malformed,
    #: under `conflict` it was well-formed and no longer current -- never which
    #: revision is current. `CAPTURE_WITHDRAWN` is the `denied` subject when a
    #: new derivation names an archived Capture the caller owns (MR-C17); a
    #: foreign or absent Capture is still `not_found`, so this token can only
    #: ever describe the caller's own root. `LIFECYCLE` (the list/search
    #: selector), `REASON` and `IDEMPOTENCY_KEY` are reused, not redeclared.
    EXPECTED_LIFECYCLE_REVISION = "expected_lifecycle_revision"
    CAPTURE_WITHDRAWN = "capture_withdrawn"
    #: Record lineage S1, the Issue plane (S1 contract sections 7.2 and 7.3).
    #: `ISSUE_ID` is the subject of an absent, foreign or context-Situation
    #: Issue; `STATE` a refused state value or move; `EXPECTED_MEMBERSHIP_REVISION`
    #: a malformed Project-link precondition (a stale one is `conflict` /
    #: `stale_version`); `EVIDENCE_ANCHOR` a Project link's anchor that is
    #: malformed or does not match its source. `TITLE`, `DESCRIPTION`,
    #: `PROJECT_ID`, `EXPECTED_VERSION`, `CLEAR_FIELDS`, `REASON`, `CURSOR`,
    #: `PAGE_SIZE` and `IDEMPOTENCY_KEY` are reused, not redeclared.
    ISSUE_ID = "issue_id"
    STATE = "state"
    EXPECTED_MEMBERSHIP_REVISION = "expected_membership_revision"
    EVIDENCE_ANCHOR = "evidence_anchor"
    #: Record lineage S1, memberships, associations and the lineage read (S1
    #: contract sections 3.1, 3.2, 7.2 and 7.3). `ENDPOINT` an endpoint that
    #: exists but is not linkable (a context Situation, an archived Task, a
    #: restricted Capture version); `MEMBER`, `FROM_RECORD`, `TO_RECORD` and
    #: `ORIGIN` the subject of an absent, foreign or wrong-parent record;
    #: `RELATION_TYPE` a pair outside the section 3.1 matrix;
    #: `EVIDENCE_ANCHORS` an evidence set that is malformed, repeats an anchor,
    #: misses its relation's rule or does not match its source; `LINK_ID` an
    #: absent, foreign or wrong-kind link; `EXPECTED_REVISION` a malformed link
    #: precondition (a stale one is `conflict` / `stale_version`);
    #: `CONTEXT_ISSUE_ID` an absent, foreign or mismatched Issue context;
    #: `MAX_DEPTH`, `INCLUDE_BODY` and `NOTE_VERSION_ID` the read fields of
    #: those names. `ROLE`, `ISSUE_ID`, `MEETING_ID`, `REASON` and `CURSOR` are
    #: reused, not redeclared.
    ENDPOINT = "endpoint"
    MEMBER = "member"
    FROM_RECORD = "from"
    TO_RECORD = "to"
    ORIGIN = "origin"
    RELATION_TYPE = "relation_type"
    EVIDENCE_ANCHORS = "evidence_anchors"
    LINK_ID = "link_id"
    EXPECTED_REVISION = "expected_revision"
    CONTEXT_ISSUE_ID = "context_issue_id"
    MAX_DEPTH = "max_depth"
    INCLUDE_BODY = "include_body"
    NOTE_VERSION_ID = "note_version_id"
    #: Record lineage S2, the Issue close (S2 contract sections 3.3, 7.2 and
    #: 7.3). `CLOSURE_GATE` an unsatisfied mandatory member at close (`conflict`;
    #: `issues.closure_readiness` lists the blockers); `CLOSURE_EVIDENCE_ANCHORS`
    #: a closure evidence set that is malformed, does not match its sources or
    #: holds no available exact `resolution` anchor; `OUTCOME` a malformed close
    #: outcome. `STATE`, `REASON` and `EVIDENCE_ANCHORS` are reused for the
    #: closed-Issue rule, the reopening reason and its evidence.
    CLOSURE_GATE = "closure_gate"
    CLOSURE_EVIDENCE_ANCHORS = "closure_evidence_anchors"
    OUTCOME = "outcome"
    #: Record lineage S2, handoffs and the composite Work writes (S2 contract
    #: sections 3.1, 3.4, 6.4 and 7.3). `EFFECTIVE_AT` a handoff's business
    #: time that is malformed, after now, before its Commitment's creation or
    #: before the previous handoff's; `ASSOCIATION_INTENTS` a composite's
    #: intent list that is malformed, names a relation the composite does not
    #: write, or repeats a meaning; `DIRECTION` a `delegated_from` Commitment
    #: that is not owed to the Principal. `FROM_RECORD` (`from`, the side a
    #: handoff leaves), `PURPOSE` (a `created_to_resolve` purpose),
    #: `EVIDENCE_ANCHOR`, `COMMITMENT_ID`, `TO_RECORD` and `PROJECT_ID` are
    #: reused, not redeclared.
    EFFECTIVE_AT = "effective_at"
    ASSOCIATION_INTENTS = "association_intents"
    DIRECTION = "direction"
    #: Record lineage S2, `blocks` (S2 contract sections 3.1 and 7.3): an
    #: assert that would close a cycle over the Principal's active `blocks`
    #: links, or whose search reached its bound before it could decide.
    BLOCKS_CYCLE = "blocks_cycle"
    #: Record lineage S3 (S3 contract section 7.5). `KNOWN_AT` / `VALID_AT` a
    #: malformed instant or one after now; `HANDOFF_ID` a handoff that is not
    #: the chain's last live event for a void (and a malformed identifier);
    #: `CHECKPOINT` a backfill checkpoint that moved or is malformed;
    #: `BATCH_SIZE` a backfill batch outside 1..500; `CLASSIFICATION` a backfill
    #: report filter outside the closed classes. `CURSOR`, `PAGE_SIZE`,
    #: `RUN_ID`, `STATE`, `ACTION` and `EFFECTIVE_AT` are reused.
    KNOWN_AT = "known_at"
    VALID_AT = "valid_at"
    HANDOFF_ID = "handoff_id"
    CHECKPOINT = "checkpoint"
    BATCH_SIZE = "batch_size"
    CLASSIFICATION = "classification"
    #: Record lineage S4 (S4 contract section 7.5). `PROGRAM_ENTITY_IDS` a
    #: malformed, duplicate, empty or oversize Program list, a Program absent,
    #: foreign or invisible, not program-typed, or behind a redirect chain that
    #: is too long or cyclic; `PROJECT_IDS` a malformed, duplicate, empty or
    #: oversize v2 `project_ids` filter, or one naming a Project not of this
    #: Principal. `VALID_AT`, `STRUCTURED_CONTENT` and `ARTIFACT_ID` are reused.
    PROGRAM_ENTITY_IDS = "program_entity_ids"
    PROJECT_IDS = "project_ids"
    #: Record lineage S3.1 (S3.1 contract section 7.7). `USER_DIRECTED` a
    #: `user_directed: true` sent by the human channel (the directing user
    #: itself); `LINEAGE_WRITE_BUDGET` a client lineage write past a section 4.8
    #: budget (`rate_limited`); `SEEDS`, `ACCEPTANCE_BASES` and `RELATION_TYPES`
    #: the `records.lineage.related` fields of those names (a malformed,
    #: duplicate, empty or oversize list; `SEEDS` also a seed absent, foreign,
    #: invisible or not known at the cut). `IDEMPOTENCY_KEY`, `STATE`,
    #: `LINK_ID`, `MAX_DEPTH`, `KNOWN_AT`, `VALID_AT`, `CURSOR`, `PAGE_SIZE` and
    #: `STRUCTURED_CONTENT` are reused.
    USER_DIRECTED = "user_directed"
    LINEAGE_WRITE_BUDGET = "lineage_write_budget"
    SEEDS = "seeds"
    ACCEPTANCE_BASES = "acceptance_bases"
    RELATION_TYPES = "relation_types"
    #: CPM Workbench S5b-2 (worker and capabilities contract section 4.5): the
    #: Schedule command fields of these names (malformed, out of range, or a
    #: root absent or another Principal's). `SERIES_ID` also the exactly-one-of
    #: `series_id`/`series_name` rule; `DATE_RANGE` a malformed bound or one
    #: whose `from` is after its `to`. `PROJECT_ID`, `ENROLLMENT_ID`,
    #: `SOURCE_OBJECT_ID`, `SOURCE_VERSION_ID`, `IDEMPOTENCY_KEY`, `PAGE_SIZE`,
    #: `CURSOR`, `STATUS` and `MAX_BYTES` are reused.
    SERIES_ID = "series_id"
    SERIES_NAME = "series_name"
    PUBLICATION_ID = "publication_id"
    PUBLICATION_ROLE = "publication_role"
    BASELINE_KIND = "baseline_kind"
    EXPECTED_DATA_DATE = "expected_data_date"
    SUPERSEDES_PUBLICATION_ID = "supersedes_publication_id"
    SCHEDULE_ACTIVITY_ID = "schedule_activity_id"
    FROM_PUBLICATION_ID = "from_publication_id"
    TO_PUBLICATION_ID = "to_publication_id"
    CHANGE_KIND = "change_kind"
    HIERARCHY_PREFIX = "hierarchy_prefix"
    ROW_TYPE = "row_type"
    DATE_RANGE = "date_range"
    #: Reports Modernization WP02: the `reports.publish` fields of these names
    #: (`REPORT_TYPE` is the caller field `type`; `COVERAGE_PERIOD` either
    #: bound or their order; `ASSOCIATIONS` any association member;
    #: `CONTENT_ENCODING` was an encoding this build did not decode, answered
    #: `unsupported`; WP05 decodes `gzip+base64`, so no refusal names it now and
    #: it stays only as a stable public token), and the standalone `reports.read` selectors
    #: `VERSION_NUMBER`, `INCLUDE_MANIFEST` and `INCLUDE_WITHDRAWN`. `TITLE`,
    #: `CONTENT`, `REPORT_DATE`, `IDEMPOTENCY_KEY`, `ARTIFACT_ID`, `VERSION_ID`,
    #: `INCLUDE_BODY` and `MAX_BYTES` are reused.
    REPORT_TYPE = "type"
    TOPICS = "topics"
    TAGS = "tags"
    SUMMARY = "summary"
    COVERAGE_PERIOD = "coverage_period"
    ASSOCIATIONS = "associations"
    METADATA = "metadata"
    CLIENT_INTENT_ID = "client_intent_id"
    CONTENT_ENCODING = "content_encoding"
    VERSION_NUMBER = "version_number"
    INCLUDE_MANIFEST = "include_manifest"
    INCLUDE_WITHDRAWN = "include_withdrawn"
    #: Reports Modernization WP03: `reports.update`'s `patch` (malformed, or
    #: empty with no `clear_fields`) and its required `change_reason`;
    #: `reports.history`'s `entries` and `include_manifests` selectors; and
    #: `REPORT_WITHDRAWN`, the `denied` subject when an update names an
    #: archived or trashed report the caller owns (D3; a foreign or absent one
    #: is still `not_found`, so it only ever describes the caller's own root,
    #: exactly as `CAPTURE_WITHDRAWN`). `CLEAR_FIELDS`, `EXPECTED_VERSION`,
    #: `STALE_VERSION`, `EXPECTED_LIFECYCLE_REVISION`, `LIFECYCLE_STATE`,
    #: `REASON`, `CURSOR`, `PAGE_SIZE` and `ARTIFACT_ID` are reused.
    PATCH = "patch"
    CHANGE_REASON = "change_reason"
    ENTRIES = "entries"
    INCLUDE_MANIFESTS = "include_manifests"
    REPORT_WITHDRAWN = "report_withdrawn"
    #: Reports Modernization WP04: the `reports.list`/`reports.search` plane
    #: selector and the standalone/all catalog filters of these names (a
    #: from/to range in the wrong order names both bounds). `REPORT_TYPE`,
    #: `TOPICS`, `TAGS`, `QUERY`, `CURSOR` and `PAGE_SIZE` are reused.
    PLANE = "plane"
    ASSOCIATED_WITH = "associated_with"
    LIFECYCLE_STATES = "lifecycle_states"
    CREATED_FROM = "created_from"
    CREATED_TO = "created_to"
    REPORT_DATE_FROM = "report_date_from"
    REPORT_DATE_TO = "report_date_to"
    #: Reports Modernization WP05 (A5): the standalone/all `created_by` filter,
    #: a creator pseudonym from a read or list item (never its value).
    CREATED_BY = "created_by"
    #: Reports Modernization WP05b (B4): `REPORT_HELD`, the `denied` subject
    #: when `reports.delete` names a report under a legal hold the caller owns
    #: (a foreign or absent one is still `not_found`, so it only ever describes
    #: the caller's own root, exactly as `REPORT_WITHDRAWN`).
    REPORT_HELD = "report_held"
    #: Reports Modernization WP05b (Part C): the operator custody capabilities.
    #: `EXPECTED_HOLD_REVISION` and `EXPECTED_POLICY_REVISION` name a stale (or
    #: malformed) precondition of `reports.hold.*` and `reports.retention.set`;
    #: `HOLD_STATE` a placement on a held report or a release of one not held;
    #: `PERIOD` and `UNSET` the retention change (exactly one of them);
    #: `HISTORY_LIMIT` the `reports.retention.get` history page bound; and
    #: `PRESERVATION_STORE`, the `unavailable` subject of a placement in a
    #: process composed without a report content store (H4: no store, no hold).
    #: `ARTIFACT_ID`, `REASON` and `IDEMPOTENCY_KEY` are reused.
    EXPECTED_HOLD_REVISION = "expected_hold_revision"
    EXPECTED_POLICY_REVISION = "expected_policy_revision"
    HOLD_STATE = "hold_state"
    PERIOD = "period"
    UNSET = "unset"
    HISTORY_LIMIT = "history_limit"
    PRESERVATION_STORE = "preservation_store"
    #: Reports Modernization WP06 (Part C): the bounded chunked transfer.
    #: `TRANSFER` is a publish/update transfer reference (`content` or
    #: `patch.content`) or the staged content a finalize verifies;
    #: `SESSION_ID` a transfer session (`grxfr_`); `SEQUENCE`, `CHUNK` and
    #: `CHUNK_SHA256` an append; `FORMAT`, `ENCODING`, `BYTE_COUNT`, `SHA256`
    #: and `TTL_SECONDS` a begin's declaration; `PART`, `OFFSET` and `LENGTH`
    #: a `reports.transfer.read_chunk` range. `ARTIFACT_ID`, `VERSION_ID`,
    #: `VERSION_NUMBER`, `INCLUDE_WITHDRAWN` and `IDEMPOTENCY_KEY` are reused.
    TRANSFER = "transfer"
    SESSION_ID = "session_id"
    SEQUENCE = "sequence"
    CHUNK = "chunk"
    CHUNK_SHA256 = "chunk_sha256"
    FORMAT = "format"
    ENCODING = "encoding"
    BYTE_COUNT = "byte_count"
    SHA256 = "sha256"
    TTL_SECONDS = "ttl_seconds"
    PART = "part"
    OFFSET = "offset"
    LENGTH = "length"
    #: WP06 T5/T8/T9: the `conflict` subjects of an operation on the caller's
    #: OWN live session (a chunk re-sent with other bytes, a chunk out of
    #: order, an append/finalize on a finalized session, a finalize before
    #: every declared byte arrived); never answered for a session that is not
    #: the caller's (that is the bare `not_found`). T6: `TRANSFER_QUOTA`, the
    #: `rate_limited` subject of a begin past the live-session quotas.
    TRANSFER_CHUNK_CONFLICT = "transfer_chunk_conflict"
    TRANSFER_SEQUENCE = "transfer_sequence"
    TRANSFER_STATE = "transfer_state"
    TRANSFER_INCOMPLETE = "transfer_incomplete"
    TRANSFER_QUOTA = "transfer_quota"
    #: Schedule Scenarios S6-3 (schedule-scenarios contract section 15.7.1): the
    #: plane subjects and fields. `CHANGE_SET_<OP_ERROR>` is one S6-1
    #: `ChangeOpError` of a refused change set (`change_set_` + its value; the op
    #: index is not disclosed, S6-U09); `CONTENT_SIZE` a new canonical content
    #: over its bound; `STORAGE_QUOTA`, `SCENARIO_WRITE_BUDGET` and
    #: `SCENARIO_REFUSAL_BUDGET` the `rate_limited` subjects of the section 8.3
    #: client-channel bounds; `CPM_RUN` a busy compute lease (`conflict`) or the
    #: hourly CPM-units bound (`rate_limited`); `GOVERNING` the governing chain.
    #: `EXPECTED_VERSION`, `LABEL`, `EFFECTIVE_FROM`, `REASON`, `VERSION_ID`,
    #: `STATUS`, `PUBLICATION_ID`, `PROJECT_ID`, `SERIES_ID` and the paging and
    #: lineage details are reused (S6-3-D07).
    SCENARIO_ID = "scenario_id"
    FROM_VERSION_ID = "from_version_id"
    FROM_BASELINE_ID = "from_baseline_id"
    CPM_RUN_ID = "cpm_run_id"
    CPM_RUN = "cpm_run"
    OUTPUT_ID = "output_id"
    OUTPUT = "output"
    CHANGE_SET = "change_set"
    CHANGE_SET_UNKNOWN_OP = "change_set_unknown_op"
    CHANGE_SET_INVALID_FIELD = "change_set_invalid_field"
    CHANGE_SET_KEY_EXISTS = "change_set_key_exists"
    CHANGE_SET_KEY_ABSENT = "change_set_key_absent"
    CHANGE_SET_SOURCE_KEY_REFUSED = "change_set_source_key_refused"
    CHANGE_SET_RELATIONSHIP_EXISTS = "change_set_relationship_exists"
    CHANGE_SET_RELATIONSHIP_ABSENT = "change_set_relationship_absent"
    CHANGE_SET_SELF_LOOP = "change_set_self_loop"
    CHANGE_SET_CALENDAR_ABSENT = "change_set_calendar_absent"
    CHANGE_SET_CALENDAR_IN_USE = "change_set_calendar_in_use"
    CHANGE_SET_CONSTRAINT_CONFLICT = "change_set_constraint_conflict"
    CHANGE_SET_PROGRESS_INVALID = "change_set_progress_invalid"
    CHANGE_SET_BOUND_EXCEEDED = "change_set_bound_exceeded"
    CHANGE_SET_CONTENT_INVALID = "change_set_content_invalid"
    CONTENT_SIZE = "content_size"
    MINUTES_PER_SOURCE_UNIT = "minutes_per_source_unit"
    CALENDAR = "calendar"
    DATA_DATE_TIME = "data_date_time"
    NOTE = "note"
    SERIES_AUTO = "series_auto"
    BASELINE_ID = "baseline_id"
    BASELINE_TYPE = "baseline_type"
    APPROVAL_REFERENCE = "approval_reference"
    SUPERSEDES_BASELINE_ID = "supersedes_baseline_id"
    GOVERNING = "governing"
    STORAGE_QUOTA = "storage_quota"
    SCENARIO_WRITE_BUDGET = "scenario_write_budget"
    SCENARIO_REFUSAL_BUDGET = "scenario_refusal_budget"
    CRITICAL_ONLY = "critical_only"
    #: Files workspace (files-workspace contract section 7): the closed reason
    #: tokens, each naming a condition and never a path or content. Mapped to
    #: their public code by `application.file_workspace` (`invalid_path` and
    #: `too_large` `invalid_request`, `not_found` `not_found`, `exists`,
    #: `version_conflict`, `external_change_detected`, `digest_mismatch` and
    #: `offset_mismatch` `conflict`, `unsupported_entry` `unsupported`, `quota`
    #: `unavailable`, `ticket_invalid` `denied`).
    INVALID_PATH = "invalid_path"
    NOT_FOUND = "not_found"
    EXISTS = "exists"
    VERSION_CONFLICT = "version_conflict"
    EXTERNAL_CHANGE_DETECTED = "external_change_detected"
    UNSUPPORTED_ENTRY = "unsupported_entry"
    TOO_LARGE = "too_large"
    QUOTA = "quota"
    DIGEST_MISMATCH = "digest_mismatch"
    OFFSET_MISMATCH = "offset_mismatch"
    TICKET_INVALID = "ticket_invalid"
    #: Files workspace native file handles (contract section 17):
    #: `file_handle_unsupported` `unsupported`, `file_handle_refused`
    #: `invalid_request`, and the `source_file` field they accompany.
    FILE_HANDLE_UNSUPPORTED = "file_handle_unsupported"
    FILE_HANDLE_REFUSED = "file_handle_refused"
    SOURCE_FILE = "source_file"
    #: ADR-019 Amendment 2 (contract section 18): a write to a `read_only`
    #: workspace (`unsupported`), and the `files.history` field that reads a
    #: pending change.
    WORKSPACE_READ_ONLY = "workspace_read_only"
    PENDING_CHANGE_ID = "pending_change_id"
    #: Compact façade (files-workspace contract section 17.4): an `unsupported`
    #: whose `capability` was an eligible name wrapped in quotes or backticks.
    CAPABILITY_NAME_HAS_QUOTES = "capability_name_has_quotes"
    #: Files workspace (contract section 6): the plane's own request fields.
    #: `PATH`, `TO_PATH` and `NEW_NAME` accompany `INVALID_PATH`; the paging,
    #: `EXPECTED_VERSION`, `VERSION_ID`, `QUERY`, `OFFSET`, `MAX_BYTES`,
    #: `LENGTH`, `SHA256`, `TTL_SECONDS`, `TEXT` and `IDEMPOTENCY_KEY` details
    #: are reused.
    WORKSPACE_ID = "workspace_id"
    PATH = "path"
    TO_PATH = "to_path"
    NEW_NAME = "new_name"
    UPLOAD_ID = "upload_id"
    TRASH_ITEM_ID = "trash_item_id"
    PARENTS = "parents"
    INCLUDE_SHA256 = "include_sha256"
    SIZE = "size"
    AFTER = "after"
    #: Files workspace (contract section 6, FFX): `files.write_text`'s append
    #: field -- malformed, or given together with `expected_version`.
    APPEND_TO_VERSION = "append_to_version"
    #: P6 XER import S7-3 (schedule XER import contract sections 9.1, 10.3 and
    #: 10.6): the admitted bytes' digest did not equal `expected_sha256`; the
    #: bytes are not a P6 export the build reads; the Series holds another
    #: format; and the identity-override field. `WORKSPACE_ID`, `PATH`,
    #: `EXPECTED_VERSION`, `MAX_BYTES`, `FORMAT`, `PROJECT_ID`, `SERIES_ID`,
    #: `SERIES_NAME`, `SERIES_AUTO`, `SUPERSEDES_PUBLICATION_ID` and
    #: `IDEMPOTENCY_KEY` are reused.
    EXPECTED_SHA256 = "expected_sha256"
    SOURCE_FORMAT = "source_format"
    SERIES_FORMAT = "series_format"
    ACCEPT_PROJECT_IDENTITY_CHANGE = "accept_project_identity_change"

    #: Communications reads (contract section 16, WP4-S4): the request fields of
    #: `communications.search`, `.read` and `.coverage`. `QUERY`, `IDENTIFIERS`,
    #: `LIMIT` and `CURSOR` are reused.
    PARTICIPANTS = "participants"
    PARTICIPANT_MODE = "participant_mode"
    FROM_UTC = "from_utc"
    TO_UTC = "to_utc"
    KNOWN_BEFORE = "known_before"
    FOLDER_ROLE = "folder_role"
    CONVERSATION_ID = "conversation_id"
    COLLAPSE = "collapse"
    MESSAGE_IDS = "message_ids"
    INCLUDE_TEXT = "include_text"
    SOURCE = "source"
    #: WP-MS3 (D0 section 6): the override writes' target (exactly one of
    #: `message_id` and `conversation_id`; `target` when both or neither is
    #: named) and the compare-and-swap on a target's override chain (`conflict`
    #: `override`, retryable). `STATUS`, `REASON`, `CONVERSATION_ID` and
    #: `IDEMPOTENCY_KEY` are reused.
    MESSAGE_ID = "message_id"
    TARGET = "target"
    OVERRIDE = "override"
    #: P6 XER import S7-4a (schedule XER import contract sections 7.7, 10.3 and
    #: 10.6): a captured-field key outside the 7.7 grammar, not selectable or
    #: not served to this caller (`field_keys`, `fields`); a filter or sort
    #: outside the closed 7.7 grammar; the `personal` opt-in; the field-value
    #: entity kind; and the one calendar whose exceptions a read pages.
    #: `SEQUENCE` (the compare-and-swap on the capture chain), `STORAGE_QUOTA`,
    #: `PATH` (the request field `path`, the contract's `WORKSPACE_PATH`) and the
    #: S7-3 tokens are reused.
    FIELD_KEY = "field_key"
    FIELD_FILTER = "field_filter"
    INCLUDE_PERSONAL = "include_personal"
    ENTITY_KIND = "entity_kind"
    CALENDAR_ID = "calendar_id"
    #: Project-report reads (WP4P design section 2.10, WP4P-S3): the request
    #: fields of `project_reports.catalog`, `.query`, `.record_history`,
    #: `.compare` and `.coverage`. `PROJECT_ID`, `PROJECT_IDS`, `SERIES_ID`,
    #: `TEXT`, `IDENTIFIERS`, `LIMIT` and `CURSOR` are reused.
    RECORD_FAMILY = "record_family"
    VERSION = "version"
    FROM_VERSION = "from_version"
    TO_VERSION = "to_version"
    STATUS_CLASSES = "status_classes"
    STATUSES = "statuses"
    DATE_FIELD = "date_field"
    DATE_FROM = "date_from"
    DATE_TO = "date_to"
    GROUP_KEYS = "group_keys"
    MEASURES = "measures"
    INCLUDE_ROWS = "include_rows"
    RECORD_IDS = "record_ids"
    IDENTITY_KEY = "identity_key"
    #: Meeting context (WP5 design section 3.1, WP5-S3): the request fields of
    #: `meetings.context.read`.
    MEETING_IDS = "meeting_ids"
    LOOKBACK_DAYS = "lookback_days"
    PER_MEETING_LIMIT = "per_meeting_limit"
    #: `meetings.context.read` (WP5-2 V2-3): the field and the rule it broke.
    MEETING_IDS_COUNT = "meeting_ids_count"
    MEETING_IDS_DUPLICATE = "meeting_ids_duplicate"
    MEETING_IDS_FORMAT = "meeting_ids_format"
    #: `KNOWN_BEFORE` is reused.
    LOOKBACK_DAYS_RANGE = "lookback_days_range"
    PER_MEETING_LIMIT_RANGE = "per_meeting_limit_range"
    #: WP-CTXPAGE: a `meetings.context.read` cursor names more than one Meeting.
    CURSOR_REQUIRES_SINGLE_MEETING = "cursor_requires_single_meeting"
    #: PREPLOOP WP1: the request fields of `meetings.transcript.attach` and
    #: `meetings.record.read`, and the attach's refusals: the bytes read are not
    #: the stated size or digest (`conflict`), the path would leave the Meetings
    #: prefix (`invalid_request`), the text is not a known or the declared
    #: transcript format (`invalid_request`). `MEETING_ID`, `MEETING_IDS*`,
    #: `SHA256`, `ENCODING` and `TOO_LARGE` are reused.
    WORKSPACE_PATH = "workspace_path"
    SIZE_BYTES = "size_bytes"
    RECORDING = "recording"
    TRANSCRIPT_FORMAT = "transcript_format"
    TRANSCRIPT_OFFSET = "transcript_offset"
    TRANSCRIPT_LIMIT = "transcript_limit"
    HASH_MISMATCH = "hash_mismatch"
    PATH_OUTSIDE_ROOT = "path_outside_root"
    #: WP-LMR-2: the request fields of `knowledge.semantic_search` and its
    #: `unavailable` (the local model is off, asleep or failed: use the keyword
    #: searches). `QUERY`, `PROJECT_ID`, `FROM_UTC`, `TO_UTC` and `LIMIT` are reused.
    SOURCE_KINDS = "source_kinds"
    INCLUDE_DERIVED = "include_derived"
    LOCAL_MODEL = "local_model"
    USE_KEYWORD_SEARCH = "use_keyword_search"
    #: PREPLOOP WP2/WP3: the request fields of `prep.run.submit`,
    #: `prep.plan.refine` and the item and evidence fields they validate.
    #: `MEETING_ID`, `ITEMS` and `EVIDENCE` are reused.
    PLAN_ID = "plan_id"
    PLAN_VERSION = "plan_version"
    ITEM_KIND = "item_kind"
    ITEM_TITLE = "item_title"
    ITEM_RATIONALE = "item_rationale"
    EXPECTED_DISCUSSION = "expected_discussion"
    EVIDENCE_KIND = "evidence_kind"
    EVIDENCE_ID = "evidence_id"
    SHAREPOINT_URL = "sharepoint_url"
    SHAREPOINT_TITLE = "sharepoint_title"
    SHAREPOINT_DRIVE_ITEM_ID = "sharepoint_drive_item_id"
    SHAREPOINT_LAST_MODIFIED = "sharepoint_last_modified"
    SHAREPOINT_QUERY_ID = "sharepoint_query_id"
    TERMS = "terms"
    #: `prep.run.submit`'s optional brief (`prep_render_v2`).
    BRIEF_MARKDOWN = "brief_markdown"
    #: PREPLOOP WP4: the review fields and refusals of `prep.review.*`.
    #: `RUN_ID`, `CONFIDENCE`, `TRANSCRIPT_OFFSET` and `TRANSCRIPT_LIMIT` are reused.
    LEASE_ID = "lease_id"
    ITEM_ID = "item_id"
    VERDICT = "verdict"
    VERDICTS = "verdicts"
    SPAN = "span"
    UNANTICIPATED = "unanticipated"
    TOPIC = "topic"
    IMPORTANCE = "importance"
    USEFUL = "useful"
    USEFUL_REASONS = "useful_reasons"
    #: The caller already holds an active lease (AC4.6).
    LEASE_HELD = "lease_held"
    #: Another reviewer holds the run's active lease.
    RUN_LEASED = "run_leased"
    #: The run was prepared on the caller's own platform (AC4.5, Q-2).
    OWN_PLATFORM = "own_platform"
    #: The caller's client is mapped to no reviewer platform.
    PLATFORM_UNMAPPED = "platform_unmapped"
    #: The run is not due for a client review (not record-ready, not gradable,
    #: already client-graded, or closed).
    NOT_DUE = "not_due"
    #: The lease is no longer active (expired or already submitted).
    LEASE_EXPIRED = "lease_expired"
    #: The run already has a client grade with other content.
    ALREADY_GRADED = "already_graded"
    #: The run's review deadline has passed.
    REVIEW_CLOSED = "review_closed"
    #: The run is not disputed (a ruling settles only a dispute).
    NOT_DISPUTED = "not_disputed"
    #: The run already has a ruling with other content.
    ALREADY_RULED = "already_ruled"
    #: PREPLOOP WP5/WP6: the fields and refusals of `prep.gaps.*`,
    #: `prep.lessons.list`, `prep.lesson.veto` and `prep.trends.read`.
    #: `RUN_ID`, `STATUS`, `REASON`, `MEETING_SERIES_ID`, `SHAREPOINT_URL` and
    #: `SHAREPOINT_QUERY_ID` are reused.
    FINDS = "finds"
    LESSON_ID = "lesson_id"
    SCOPE = "scope"
    WINDOW_DAYS = "window_days"
    #: The run is not settled (sealed or disputed): no gaps until it settles.
    NOT_SETTLED = "not_settled"
    #: The lesson is no longer live (expired); a veto needs a shadow or active one.
    LESSON_NOT_LIVE = "lesson_not_live"
    #: AC5.2: a reported SharePoint find was modified at or after the Meeting start.
    SHAREPOINT_MODIFIED_AFTER_START = "sharepoint_modified_after_start"
    #: WP-RMNT-1: the fields and refusals of `notebooks.transcription.*`.
    #: `VERSION`, `LIMIT`, `CURSOR`, `TRANSCRIPTION` and `TOO_LARGE` are reused.
    READ_ID = "read_id"
    INK_SET_SHA256 = "ink_set_sha256"
    PAGES = "pages"
    #: A page named is not one of the read's ink pages.
    NOT_INK_PAGE = "not_ink_page"
    #: WP-ELR-2a: `knowledge.semantic_search`'s entity filter and the fields of
    #: `knowledge.entity_links.read`. `ENTITY_ID`, `LIMIT` and `CURSOR` are reused.
    ENTITY_IDS = "entity_ids"
    LINK_ROLES = "link_roles"
    ROLES = "roles"
    SOURCE_KIND = "source_kind"
    #: WP-PDI-3: the fields of the eight `project_documents.*` reads. `PROJECT_ID`,
    #: `QUERY`, `LIMIT`, `CURSOR`, `ITEM_ID`, `KINDS`, `DIRECTION`, `STATUSES`,
    #: `RELATION_TYPES` and the two publication ids are reused.
    DRIVE_ID = "drive_id"
    LIBRARY = "library"
    DOC_TYPE = "doc_type"
    VENDOR = "vendor"
    CSI_DIVISION = "csi_division"
    EXTENSION = "extension"
    ENRICHMENT = "enrichment"
    MODIFIED_FROM = "modified_from"
    MODIFIED_TO = "modified_to"
    MATCH = "match"
    MODE = "mode"
    VERSIONS = "versions"
    SOURCE_ETAG = "source_etag"
    VERSION_KEY = "version_key"
    LOCATORS = "locators"
    INCLUDE_HISTORY = "include_history"
    EXCERPT_CHARS = "excerpt_chars"
    FAMILY_ID = "family_id"
    CURRENT_ONLY = "current_only"
    #: EIX-2: `project_documents.corpus_search`'s lean-results flag. The facts read
    #: reuses `QUERY`, `PROPOSAL_KIND` (its `kind`), `DATE_FROM`, `DATE_TO`,
    #: `DRIVE_ID`, `PATH`, `LIMIT` and `CURSOR`.
    INCLUDE_ENRICHMENT = "include_enrichment"
    #: EIX-1c: the enrichment reads' model-readings flag (register, corpus search,
    #: facts and document).
    INCLUDE_MODEL_READING = "include_model_reading"
    #: WP-CITE corrective cycle 1 (M3): submitted free text held a bare record id
    #: under `MY_PA_CITATION_ENFORCEMENT=refuse`.
    BARE_RECORD_ID = "bare_record_id"
    #: Bulk file publication (BWFP WP6, contract `errors_delta`): what was refused,
    #: then the member of the request it is about.
    CURSOR_EXPIRED = "cursor_expired"
    DUPLICATE_ITEM_ID = "duplicate_item_id"
    DUPLICATE_PATH = "duplicate_path"
    EMPTY_MANIFEST = "empty_manifest"
    EXPIRED_INTENT = "expired_intent"
    INTENT_CONFLICT = "intent_conflict"
    INVALID_CURSOR = "invalid_cursor"
    INVALID_VALUE = "invalid_value"
    MANIFEST_TOO_LARGE = "manifest_too_large"
    MISSING_FIELD = "missing_field"
    NONCANONICAL_NAME = "noncanonical_name"
    PATH_COLLISION = "path_collision"
    REQUEST_KEY_IN_FUTURE = "request_key_in_future"
    STAGES_INCOMPLETE = "stages_incomplete"
    TOO_MANY_PARENTS = "too_many_parents"
    TOTAL_TOO_LARGE = "total_too_large"
    UNEXPECTED_FIELD = "unexpected_field"
    UNKNOWN_FIELD = "unknown_field"
    UNSUPPORTED_MOUNT_PROFILE = "unsupported_mount_profile"
    UNSUPPORTED_REPLACEMENT_STRATEGY = "unsupported_replacement_strategy"
    UNSUPPORTED_SCHEMA_VERSION = "unsupported_schema_version"
    UNSUPPORTED_TRANSPORT = "unsupported_transport"
    #: New publications are not taken now; those that exist go on.
    ADMISSIONS_PAUSED = "admissions_paused"
    BYTE_LENGTH = "byte_length"
    DESTINATION_ROOT = "destination_root"
    EXPECTED_GENERATION = "expected_generation"
    INTENT = "intent"
    ISSUANCE_ID = "issuance_id"
    MANIFEST_SHA256 = "manifest_sha256"
    MONITORING_REQUIRED = "monitoring_required"
    #: No assigned client could watch the publication now.
    NO_OBSERVER = "no_observer"
    RELATIVE_PATH = "relative_path"
    REQUEST_KEY = "request_key"


#: The complete set of sentences a public error may carry. Flat on purpose: a
#: message that described the request would describe it to whoever guessed it.
_MESSAGES: Mapping[ErrorCode, str] = MappingProxyType(
    {
        ErrorCode.INVALID_REQUEST: "the request is malformed, incomplete, or contradictory",
        ErrorCode.AMBIGUOUS_REQUEST: "the request names more than one plausible subject",
        ErrorCode.DENIED: "the request is not permitted for this principal, purpose, and scope",
        ErrorCode.UNAVAILABLE: "the requested evidence is temporarily unavailable",
        ErrorCode.UNSUPPORTED: "the requested capability, media type, or representation "
        "is not supported",
        ErrorCode.NOT_FOUND: "no record matches the request within the authorized scope",
        ErrorCode.CONFLICT: "the request conflicts with the current state",
        ErrorCode.RATE_LIMITED: "a resource limit was reached",
        ErrorCode.QUARANTINED: "processing of the requested evidence was stopped by policy",
        ErrorCode.CANCELLED: "the operation was cancelled",
        ErrorCode.INTERNAL_ERROR: "the request could not be completed",
    }
)


class ApplicationError(Exception):
    """A failure this layer has already classified into a public error code.

    The message a caller receives comes from `_MESSAGES`, never from the
    exception, so the string passed to `Exception.__init__` stays an internal
    label and cannot become a disclosure channel by being rendered.
    """

    code: ErrorCode = ErrorCode.INTERNAL_ERROR

    def __init__(
        self,
        *details: SafeDetail,
        allowed_values: Mapping[SafeDetail, Sequence[str]] | None = None,
    ) -> None:
        super().__init__(self.code.value)
        self.safe_details: tuple[SafeDetail, ...] = details
        #: Which submitted entry was refused, set by a raise site that knows it.
        self.entry_index: int | None = None
        explicit: dict[SafeDetail, tuple[str, ...]] = {}
        for detail, values in (allowed_values or {}).items():
            # A bare string is a Sequence[str] of its characters; listing those
            # would be a vocabulary nobody declared.
            if isinstance(values, str):
                raise TypeError("allowed_values maps a detail to a sequence of values")
            explicit[SafeDetail(detail)] = tuple(str(value) for value in values)
        #: Vocabularies the raise site named itself, overriding the static table.
        #: Rendered only for `invalid_request` and only for a detail this error
        #: also carries in `safe_details`.
        self.allowed_values: Mapping[SafeDetail, tuple[str, ...]] = MappingProxyType(explicit)


class InvalidRequestError(ApplicationError):
    """Malformed, missing, contradictory, or out-of-bounds request fields."""

    code = ErrorCode.INVALID_REQUEST


class AmbiguousRequestError(ApplicationError):
    """More than one plausible scope, selector, or identity. Never guessed."""

    code = ErrorCode.AMBIGUOUS_REQUEST


class DeniedError(ApplicationError):
    """Principal, purpose, scope, or policy disallows the request.

    Carries no denial reason into the public payload. The reason is recorded in
    the audit event, where the operator can read it and a caller cannot.
    """

    code = ErrorCode.DENIED


class UnavailableError(ApplicationError):
    """Source, persistence, extractor, or evidence could not be reached."""

    code = ErrorCode.UNAVAILABLE


class UnsupportedError(ApplicationError):
    """A capability, media type, range, or representation this build does not serve."""

    code = ErrorCode.UNSUPPORTED


class NotFoundError(ApplicationError):
    """An authorized lookup matched nothing.

    Indistinguishable from a denial by design: both messages are flat and
    neither states whether the subject exists.
    """

    code = ErrorCode.NOT_FOUND


class ConflictError(ApplicationError):
    """A version, idempotency, cursor, or state conflict. Retry after refresh."""

    code = ErrorCode.CONFLICT


class RateLimitedError(ApplicationError):
    """A bounded resource limit was reached; retry later (bounded retry).

    Record lineage S3.1 (S3.1 contract section 4.8): a client lineage write past
    its writer bucket's or its Principal's rolling budget. Nothing is written.
    """

    code = ErrorCode.RATE_LIMITED


class QuarantinedError(ApplicationError):
    """Processing was stopped by security or quality policy."""

    code = ErrorCode.QUARANTINED


class InternalError(ApplicationError):
    """An unexpected failure, reported generically."""

    code = ErrorCode.INTERNAL_ERROR


class BareRecordIdError(InvalidRequestError):
    """WP-CITE `refuse`: submitted free text named a record by its bare id.

    Raised before the handler runs, so nothing is written. `bare_record_ids`
    is the bounded list (`MAX_BARE_RECORD_IDS`) of offending ids, each with the
    citation it should have been under the submitting caller's grants.
    """

    def __init__(self, bare_record_ids: Sequence[tuple[str, str | None]]) -> None:
        super().__init__(SafeDetail.BARE_RECORD_ID)
        self.bare_record_ids: tuple[tuple[str, str | None], ...] = tuple(
            bare_record_ids[:MAX_BARE_RECORD_IDS]
        )


def invalid_choice(detail: SafeDetail, vocabulary: Iterable[object]) -> InvalidRequestError:
    """An `invalid_request` for `detail` that lists the closed `vocabulary`.

    `vocabulary` is an enum class or the members of one (an `Enum` member
    contributes its value), in declaration order. This is the one constructor
    the closed-vocabulary helpers share, so the list is always the vocabulary
    the helper checked against and never the value it rejected.
    """
    values = tuple(
        str(member.value) if isinstance(member, Enum) else str(member) for member in vocabulary
    )
    return InvalidRequestError(detail, allowed_values={detail: values})


def _allowed_values(error: ApplicationError) -> tuple[AllowedValues, ...]:
    """The vocabularies `error` may list: explicit first, else the static table.

    Only for `invalid_request`, only for a detail the error carries, at most one
    entry per detail and at most `MAX_ALLOWED_VALUE_ENTRIES` entries. A value
    that is not a short vocabulary token is dropped rather than allowed to turn
    an `invalid_request` into a rendering failure.
    """
    if error.code is not ErrorCode.INVALID_REQUEST:
        return ()
    # Imported here, not at the top: the table is keyed by `SafeDetail`, so it
    # imports this module and a top-level import would be a cycle.
    from my_pa.application.error_vocabularies import STATIC_VOCABULARIES

    entries: list[AllowedValues] = []
    for detail in dict.fromkeys(error.safe_details):
        values = error.allowed_values.get(detail)
        if values is None:
            values = STATIC_VOCABULARIES.get(detail)
        if values is None:
            continue
        listed = [value for value in values if is_allowed_value_token(value)]
        if not listed:
            continue
        entries.append(AllowedValues.bounded(detail.value, listed))
    return tuple(entries[:MAX_ALLOWED_VALUE_ENTRIES])


def problem_detail(error: ApplicationError, *, correlation_id: str) -> ProblemDetail:
    """Render `error` as the public problem it was already classified as.

    The retry guidance is looked up from the code rather than chosen here, so
    the contract's own table decides it and this module cannot disagree with it.
    """
    return ProblemDetail(
        code=error.code,
        message=_MESSAGES[error.code],
        correlation_id=correlation_id,
        retry=retry_guidance_for(error.code),
        safe_details=tuple(detail.value for detail in error.safe_details),
        allowed_values=_allowed_values(error),
        bare_record_ids=(
            tuple(
                BareRecordId(record_id=record_id, citation_tag=cited)
                for record_id, cited in error.bare_record_ids
            )
            if isinstance(error, BareRecordIdError)
            else None
        ),
        entry_index=error.entry_index,
    )
