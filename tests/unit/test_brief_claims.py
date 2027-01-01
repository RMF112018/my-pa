"""MPI-DDEP 08: what has to be judged before a brief may show a claim, with its mark or without."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from my_pa.application.brief_document import (
    Judgements,
    _Maker,  # the rule itself, which a whole brief reaches only through other checks
    _RefusedError,
    text_sha256,
)

WORDS = "Gate B opens soon."
ONE, TWO = ("D-1", "1", "line:1"), ("D-1", "1", "line:2")


def maker(**judged: list[tuple[str, str, str]]) -> _Maker:
    """With a judgement of these words for each kind, at these places."""
    none: Any = SimpleNamespace()
    of = Judgements(none, none, (), None, datetime(2027, 1, 1, tzinfo=UTC))
    for kind, places in judged.items():
        rows = [{"source_id": s, "version": v, "locator": at} for s, v, at in places]
        of._said[(kind, text_sha256(WORDS))] = ({"sources": rows}, kind)
    return _Maker(none, {}, none, of, "UTC", None)


@pytest.mark.parametrize("kind", ["claim", "unconfirmed"])
def test_every_place_of_a_claim_has_to_be_judged(kind: str) -> None:
    assert maker(**{kind: [ONE, TWO]})._judged_claim(WORDS, {ONE}) == (kind, kind)
    with pytest.raises(_RefusedError, match="claim_judged_at_another_place"):
        maker(**{kind: [ONE]})._judged_claim(WORDS, {ONE, TWO})
    with pytest.raises(_RefusedError, match="claim_judged_at_another_place"):
        maker(**{kind: [ONE]})._judged_claim(WORDS, set())


@pytest.mark.parametrize("kind", ["claim", "unconfirmed"])
def test_a_judgement_without_a_source_lets_no_claim_stand(kind: str) -> None:
    with pytest.raises(_RefusedError, match="text_not_judged"):
        maker(**{kind: []})._judged_claim(WORDS, {ONE})
    with pytest.raises(_RefusedError, match="text_not_judged"):
        maker(**{kind: []}).judged.of(WORDS, kind)


def test_the_same_words_are_confirmed_at_one_place_and_marked_at_another() -> None:
    both = maker(claim=[ONE], unconfirmed=[TWO])
    assert both._judged_claim(WORDS, {ONE})[0] == "claim"
    assert both._judged_claim(WORDS, {TWO})[0] == "unconfirmed"
