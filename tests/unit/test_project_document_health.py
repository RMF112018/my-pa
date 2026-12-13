"""WP-PDI-7: the pure consumer health and retention rules (PDI-PLAT-18).

Readiness is reported per consumer and never collapses into a false overall
PASS; the retention dry run keeps everything under the only approved policy,
`preserve`, and refuses every other policy. Standard library inputs only.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from my_pa.domain.project_documents.health import (
    CHECKPOINT_RECOMMENDED_DEPTH,
    CLASSIFICATION_WAITING,
    EXTRACTION_WAITING,
    JobReadiness,
    ModelReadiness,
    RetentionRefusedError,
    WriterHealth,
    WriterReadiness,
    context_readiness,
    job_readiness,
    model_readiness,
    plan_retention,
    writer_readiness,
)

T0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("by_status", "waiting", "expected"),
    [
        ({}, EXTRACTION_WAITING, JobReadiness.NOT_STARTED),
        ({"staged": 0}, EXTRACTION_WAITING, JobReadiness.NOT_STARTED),
        ({"staged": 3, "deferred": 1}, EXTRACTION_WAITING, JobReadiness.PENDING),
        ({"staged": 3, "eligible": 1, "failed": 2}, EXTRACTION_WAITING, JobReadiness.PENDING),
        ({"staged": 3, "failed": 1}, EXTRACTION_WAITING, JobReadiness.DEGRADED),
        ({"staged": 3, "partial": 1, "unsupported": 2}, EXTRACTION_WAITING, JobReadiness.READY),
        ({"classified": 2, "classifying": 1}, CLASSIFICATION_WAITING, JobReadiness.PENDING),
        ({"classified": 2, "failed": 1}, CLASSIFICATION_WAITING, JobReadiness.DEGRADED),
        ({"classified": 2}, CLASSIFICATION_WAITING, JobReadiness.READY),
    ],
)
def test_a_job_queue_is_ready_only_when_nothing_waits_or_failed(
    by_status: dict[str, int], waiting: frozenset[str], expected: JobReadiness
) -> None:
    assert job_readiness(by_status, waiting) is expected


def _writer(**fields: object) -> WriterHealth:
    values: dict[str, object] = {
        "claimed": True,
        "attempts": 1,
        "failures": 0,
        "failure_code": None,
        "last_pass_at": T0,
        "last_outcome": "published",
        "next_attempt_at": None,
        "last_publication_id": None,
        "last_admitted_publication_id": None,
    }
    values.update(fields)
    return WriterHealth(**values)  # type: ignore[arg-type]


def test_the_writer_readiness_names_its_claim_retry_and_first_pass() -> None:
    assert writer_readiness(None) is WriterReadiness.NOT_CLAIMED
    assert writer_readiness(_writer(claimed=False)) is WriterReadiness.NOT_CLAIMED
    assert writer_readiness(_writer(last_pass_at=None)) is WriterReadiness.NOT_STARTED
    assert writer_readiness(_writer(failure_code="cas_conflict")) is WriterReadiness.RETRYING
    assert writer_readiness(_writer()) is WriterReadiness.READY


def test_the_context_switch_is_never_guessed() -> None:
    assert context_readiness(None) == "unknown"
    assert context_readiness(True) == "enabled"
    assert context_readiness(False) == "disabled"


def test_preserve_retains_every_row_and_deletes_nothing() -> None:
    plan = plan_retention(
        policy="preserve",
        retained={"project_document_admissions": 4, "project_document_items": 9, "empty": 0},
        admissions={"historical": 1, "active": 3},
        chain_depth=7,
        checkpoint_depth=5,
        stale_objects=2,
        invalidated_objects=1,
    )
    assert plan.policy == "preserve"
    assert plan.mode == "dry_run"
    assert plan.deletable == {}
    assert plan.retained == {"project_document_admissions": 4, "project_document_items": 9}
    assert list(plan.admissions) == ["active", "historical"]
    assert plan.generations_since_checkpoint == 2
    assert plan.checkpoint_recommended is False
    assert (plan.stale_objects, plan.invalidated_objects) == (2, 1)


def test_a_long_chain_recommends_a_checkpoint_and_no_head_reports_none() -> None:
    long = plan_retention(
        policy="preserve",
        retained={},
        admissions={},
        chain_depth=CHECKPOINT_RECOMMENDED_DEPTH,
        checkpoint_depth=None,
        stale_objects=0,
        invalidated_objects=0,
    )
    assert long.checkpoint_recommended is True
    empty = plan_retention(
        policy="preserve",
        retained={},
        admissions={},
        chain_depth=None,
        checkpoint_depth=None,
        stale_objects=0,
        invalidated_objects=0,
    )
    assert empty.generations_since_checkpoint is None
    assert empty.checkpoint_recommended is False


@pytest.mark.parametrize("policy", ["delete_superseded", "compact", "", "Preserve", "preserve "])
def test_every_other_policy_is_refused(policy: str) -> None:
    with pytest.raises(RetentionRefusedError) as refused:
        plan_retention(
            policy=policy,
            retained={"project_document_admissions": 1},
            admissions={"active": 1},
            chain_depth=1,
            checkpoint_depth=None,
            stale_objects=0,
            invalidated_objects=0,
        )
    assert refused.value.code == "policy_not_approved"


def test_a_deferral_no_retry_moves_is_blocked_not_pending() -> None:
    by_status = {"deferred": 1, "staged": 4}
    assert job_readiness(by_status, EXTRACTION_WAITING) is JobReadiness.PENDING
    assert job_readiness(by_status, EXTRACTION_WAITING, blocked=1) is JobReadiness.BLOCKED
    # Work a retry will move still makes the queue pending, beside the blocked job.
    both = {"deferred": 1, "queued": 1, "staged": 4}
    assert job_readiness(both, EXTRACTION_WAITING, blocked=1) is JobReadiness.PENDING


@pytest.mark.parametrize(
    ("by_model_state", "model", "folded"),
    [
        ({"not_requested": 3}, ModelReadiness.NOT_REQUESTED, JobReadiness.READY),
        ({"done": 3}, ModelReadiness.READY, JobReadiness.READY),
        ({"done": 2, "retry": 1}, ModelReadiness.PENDING, JobReadiness.PENDING),
        ({"done": 2, "pending": 1}, ModelReadiness.PENDING, JobReadiness.PENDING),
        ({"done": 2, "exhausted": 1}, ModelReadiness.DEGRADED, JobReadiness.DEGRADED),
        ({"done": 2, "bad_output": 1}, ModelReadiness.DEGRADED, JobReadiness.DEGRADED),
    ],
)
def test_the_model_stage_is_reported_and_folded_in(
    by_model_state: dict[str, int], model: ModelReadiness, folded: JobReadiness
) -> None:
    assert model_readiness(by_model_state) is model
    classified = {"classified": 3}
    assert job_readiness(classified, CLASSIFICATION_WAITING, model=model) is folded
