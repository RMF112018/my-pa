"""COR/NCS R02, F2 and F5: one table of cases, asked of the shared rule by both pipelines."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from my_pa.application.research_receipts import (
    authorization_faults,
    coverage_faults,
    instant,
)
from tests.ddep_joint import sci_cor

TABLE = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "research_receipts_v1_cases.json").read_text()
)


def made(change: dict[str, Any]) -> dict[str, Any]:
    given: dict[str, Any] = copy.deepcopy(TABLE["base"])
    for path, value in change.items():
        part, _, field = path.partition(".")
        if field:
            given[part][field] = value
        else:
            given[part] = value
    return given


def asked_of(given: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    read = given["read"]
    return (
        authorization_faults(
            given["authorization"], given["cell"], given["policy"],
            policy_sha256=given["policy_sha256"], workers=given["workers"],
            first_read_at=None if read is None else read["started_at"],
        ),
        coverage_faults(given["asked"], given["stated"], read, workers=given["workers"]),
    )  # fmt: skip


@pytest.mark.parametrize("case", TABLE["cases"], ids=lambda case: case["name"])
def test_the_common_cases(case: dict[str, Any]) -> None:
    given = made(case["change"])
    mine = asked_of(given)
    assert mine == (tuple(case["authorization"]), tuple(case["coverage"]))
    # The daily briefing puts its own records in these words, and gets the same answer.
    assert sci_cor.shared_faults(*sci_cor.in_their_words(given)) == mine


def test_a_moment_is_one_moment_in_every_offset() -> None:
    same = ("2027-01-12T05:00:00Z", "2027-01-12T05:00:00+00:00", "2027-01-12T00:00:00-05:00",
            "2027-01-12T05:00:00.000Z")  # fmt: skip
    assert len({instant(text) for text in same}) == 1 and instant(same[0]).utcoffset() is not None


def test_the_frozen_sci_contract_is_looser_where_this_rule_is_new() -> None:
    """Why the SCI side needs its own new version: its R01 file takes these."""
    contract = sci_cor.load().contract
    for text in ("2027-01-12 05:00:00Z", "2027-01-12T05:00:00-00:00"):
        assert contract.instant(text)
        with pytest.raises(ValueError):
            instant(text)
