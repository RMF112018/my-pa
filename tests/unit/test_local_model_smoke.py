"""WP-LMR-1 optional smoke: the adapter against a real local runtime.

Runs only when `MY_PA_LOCAL_MODEL_SMOKE_URL` names one (e.g.
`http://127.0.0.1:11434` with `qwen3-embedding:0.6b` pulled); otherwise skipped.
Marked `network`, so no ordinary tier runs it. Synthetic text only.
"""

from __future__ import annotations

import math
import os

import pytest

from my_pa.contracts.local_model import EmbedRequest
from my_pa.infrastructure.local_model.ollama import OllamaLocalModel

URL = os.environ.get("MY_PA_LOCAL_MODEL_SMOKE_URL", "")
EMBED_MODEL = os.environ.get("MY_PA_LOCAL_MODEL_SMOKE_EMBED_MODEL", "qwen3-embedding:0.6b")

pytestmark = [
    pytest.mark.network,
    pytest.mark.skipif(not URL, reason="MY_PA_LOCAL_MODEL_SMOKE_URL is not set"),
]


def test_a_real_runtime_answers_normalised_vectors_that_rank_sensibly() -> None:
    model = OllamaLocalModel(
        base_url=URL, embed_model=EMBED_MODEL, judge_model="unused", timeout_s=120
    )
    assert model.available() is True
    result = model.embed(
        EmbedRequest(
            texts=(
                "The tower crane delivery is delayed by two weeks.",
                "Crane arrival slipped; the lift plan moves to next month.",
                "Lunch menu for the holiday party.",
            ),
            purpose="smoke",
        )
    )
    assert result.model == EMBED_MODEL and result.dims >= 256
    for vector in result.vectors:
        assert math.isclose(math.fsum(value * value for value in vector), 1.0, rel_tol=1e-6)
    crane, slipped, lunch = result.vectors
    related = sum(a * b for a, b in zip(crane, slipped, strict=True))
    unrelated = sum(a * b for a, b in zip(crane, lunch, strict=True))
    assert related > unrelated
