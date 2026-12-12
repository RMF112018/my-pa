"""Explicit local synthetic chat on observed stock models outside production routing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from time import monotonic

from my_pa.contracts.local_model import (
    LocalModelBadOutput,
    LocalModelUnavailable,
    RoutedModelProvenance,
)
from my_pa.domain.modeling.local_model_policy import Think
from my_pa.infrastructure.local_model.ollama import (
    _ROUTED_MAX_TEXT_BYTES,
    _bounded_text_bytes,
    _routed_judgment,
    _routed_think,
)
from my_pa.infrastructure.local_model.ollama_stock import StockModelPin, StockOllamaTransport


@dataclass(frozen=True, slots=True, repr=False)
class StockExperimentRequest:
    """One bounded prompt assembled only from synthetic, source-free fixtures."""

    model: StockModelPin
    system: str
    case: str
    schema: Mapping[str, object]
    deadline: float
    output_tokens: int
    think: Think | None = None
    context_tokens: int | None = None
    keep_alive_s: int | None = None


@dataclass(frozen=True, slots=True, repr=False)
class StockExperimentResult:
    """Experimental output to be scored externally, with observed provenance."""

    model: StockModelPin
    output: Mapping[str, object]
    elapsed_s: float
    total_duration_ns: int | None
    load_duration_ns: int | None
    provenance: RoutedModelProvenance = field(
        default=RoutedModelProvenance.STOCK_OBSERVED, init=False
    )
    experimental: bool = field(default=True, init=False)


def run_stock_experiment(
    transport: StockOllamaTransport, request: StockExperimentRequest
) -> StockExperimentResult:
    """Run one synthetic fixture under the experimenter's existing host budget.

    This bypasses production qualification by design and cannot write a domain
    result, mint a qualification, or activate a profile. Omit the context and
    cache controls to preserve the already-resident owner's profile.
    """
    if (
        type(request.output_tokens) is not int
        or not 1 <= request.output_tokens <= 1024
        or (
            request.context_tokens is not None
            and (
                type(request.context_tokens) is not int
                or not request.output_tokens < request.context_tokens <= 8192
            )
        )
        or (
            request.keep_alive_s is not None
            and (type(request.keep_alive_s) is not int or not 1 <= request.keep_alive_s <= 300)
        )
        or (request.think is not None and type(request.think) is not Think)
    ):
        raise LocalModelBadOutput("stock_experiment_invalid_bounds")
    if (
        _bounded_text_bytes(request.system, _ROUTED_MAX_TEXT_BYTES)
        + _bounded_text_bytes(request.case, _ROUTED_MAX_TEXT_BYTES)
        > _ROUTED_MAX_TEXT_BYTES
    ):
        raise LocalModelBadOutput("stock_experiment_invalid_bounds")

    options: dict[str, object] = {"temperature": 0, "num_predict": request.output_tokens}
    if request.context_tokens is not None:
        options["num_ctx"] = request.context_tokens
    payload: dict[str, object] = {
        "model": request.model.tag,
        "messages": [
            {"role": "system", "content": request.system},
            {"role": "user", "content": request.case},
        ],
        "format": dict(request.schema),
        "stream": False,
        "options": options,
    }
    if request.think is not None:
        payload["think"] = _routed_think(request.think)
    if request.keep_alive_s is not None:
        payload["keep_alive"] = request.keep_alive_s

    started = monotonic()
    with transport._track_chat_submission(request.model.tag):
        answer = transport._exchange_observed("/api/chat", payload, request.model, request.deadline)
    if monotonic() >= request.deadline:
        raise LocalModelUnavailable("routed_deadline")
    return StockExperimentResult(
        request.model,
        _routed_judgment(answer),
        monotonic() - started,
        _timing(answer.get("total_duration")),
        _timing(answer.get("load_duration")),
    )


def _timing(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
