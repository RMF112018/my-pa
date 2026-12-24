"""BWFP WP4: what each answer of the store proves about an install, and about recovering one."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from my_pa.application.file_publication import KeptVersion, install_outcome
from my_pa.contracts.file_publications import FilePublicationItemRecord
from my_pa.contracts.ports import FileWorkspacePublication, FileWorkspaceUnavailableError
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import (
    ExternalChangeDisplaced,
    StrategyRefusal,
    UncertainInstall,
)
from my_pa.domain.files.publication_ledger import AttemptOutcome
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import FilesReason

ITEM = FilePublicationItemRecord.__new__(FilePublicationItemRecord)  # read only on success


def _outcome(error: Exception, *, recovering: bool) -> Any:  # noqa: ANN401 - as answered
    def install() -> FileWorkspacePublication | None:
        raise error

    return install_outcome(install, ITEM, lambda: datetime.now(UTC), recovering=recovering)


@pytest.mark.parametrize(
    "refusal",
    [
        lambda: FilesRefusal("path", FilesReason.UNSUPPORTED_ENTRY),
        lambda: StrategyRefusal("exchange_unsupported"),
    ],
)
def test_a_refusal_while_recovering_does_not_say_the_dead_install_did_nothing(
    refusal: Callable[[], Exception],
) -> None:
    error = refusal()
    live = _outcome(error, recovering=False)
    assert (live.outcome, live.reason) == (AttemptOutcome.REFUSED, error.code)  # type: ignore[attr-defined]
    found = _outcome(error, recovering=True)
    assert (found.outcome, found.reason) == (AttemptOutcome.INDETERMINATE, None)


def test_a_volume_that_cannot_answer_settles_no_recovery() -> None:
    live = _outcome(FileWorkspaceUnavailableError(), recovering=False)
    assert (live.outcome, live.reason) == (AttemptOutcome.RETRYABLE, "unavailable")
    with pytest.raises(FileWorkspaceUnavailableError):
        _outcome(FileWorkspaceUnavailableError(), recovering=True)


@pytest.mark.parametrize("recovering", [False, True])
@pytest.mark.parametrize(
    ("code", "outcome"),
    [
        (UncertainInstall.UNVERIFIED, AttemptOutcome.UNVERIFIED),
        (UncertainInstall.INDETERMINATE, AttemptOutcome.INDETERMINATE),
    ],
)
def test_only_a_proven_install_is_called_installed(
    code: str, outcome: AttemptOutcome, recovering: bool
) -> None:
    uncertain = UncertainInstall(
        code,
        preimage_version_id="fwver_old",
        preimage_version="v_old",
        preimage_size=3,
        preimage_readable=True,
    )
    found = _outcome(uncertain, recovering=recovering)
    assert (found.outcome, found.kept) == (outcome, (KeptVersion("fwver_old", "v_old", 3),))


@pytest.mark.parametrize("readable", [True, False])
def test_a_displaced_object_that_cannot_be_read_is_named_but_is_no_version(readable: bool) -> None:
    displaced = ExternalChangeDisplaced(
        preimage_version_id="fwver_old",
        preimage_version="v_old",
        preimage_size=3,
        preimage_readable=True,
        displaced_version_id="fwver_theirs",
        displaced_version="v_theirs",
        displaced_size=5,
        displaced_kind=EntryKind.FILE if readable else EntryKind.DIRECTORY,
        displaced_readable=readable,
        cleanup_complete=True,
        installed_version=None,
    )
    found = _outcome(displaced, recovering=True)
    theirs = KeptVersion("fwver_theirs", "v_theirs", 5)
    assert found.outcome is AttemptOutcome.UNVERIFIED
    assert found.reason == ExternalChangeDisplaced.CODE
    assert found.kept == (KeptVersion("fwver_old", "v_old", 3), *((theirs,) if readable else ()))
    assert found.unlisted == (None if readable else "fwver_theirs")
