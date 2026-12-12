"""Exercise the synthetic-only stock route without a qualified profile."""

from __future__ import annotations

import json
from dataclasses import replace
from time import monotonic
from typing import cast
from urllib.request import OpenerDirector, Request

import pytest

from my_pa.contracts.local_model import (
    LocalModelBadOutput,
    LocalModelUnavailable,
    RoutedModelProvenance,
)
from my_pa.domain.modeling.local_model_policy import Think
from my_pa.infrastructure.local_model.experimental_stock_ollama import (
    StockExperimentRequest,
    run_stock_experiment,
)
from my_pa.infrastructure.local_model.ollama_stock import StockModelPin, StockOllamaTransport
from tests.unit.test_local_model_ollama_stock import _ORIGIN, _Response, _StockHTTP
from tests.unit.test_local_model_typed_adapter import _JUDGE, _RUNTIME, _SCHEMA


class _SyntheticStock(_StockHTTP):
    def open(self, request: Request, *, timeout: float) -> _Response:
        assert timeout > 0
        source = cast(_Response, super().open(request, timeout=0.5))
        if request.get_method() != "POST":
            return source
        output = json.loads(source.getvalue())
        output.update(total_duration=124, load_duration=0)
        return _Response(json.dumps(output).encode())


def _request() -> StockExperimentRequest:
    model = StockModelPin(_JUDGE.tag, _JUDGE.digest, _JUDGE.quantization, _RUNTIME)
    return StockExperimentRequest(
        model, "synthetic comparison", "case", _SCHEMA, monotonic() + 4, 64, Think.LOW
    )


def test_experimental_stock_result_has_observed_identity_and_no_qualified_role() -> None:
    http = _SyntheticStock()
    transport = StockOllamaTransport(origin=_ORIGIN, opener=cast(OpenerDirector, http))
    result = run_stock_experiment(transport, _request())
    assert result.experimental is True
    assert result.provenance is RoutedModelProvenance.STOCK_OBSERVED
    assert not hasattr(result, "qualification")
    assert result.model.digest == _JUDGE.digest
    assert result.output == {"status": "observed", "ref": "ref:bound"}
    assert (result.total_duration_ns, result.load_duration_ns) == (124, 0)
    body = next(data for method, _, data in http.calls if method == "POST")
    assert isinstance(body, dict)
    assert body["options"] == {"temperature": 0, "num_predict": 64}
    assert "keep_alive" not in body
    assert body["think"] == "low"
    assert body["truncate"] is False and body["shift"] is False


@pytest.mark.parametrize(
    "change", [{"context_tokens": 10}, {"keep_alive_s": 301}, {"output_tokens": 0}]
)
def test_experimental_stock_rejects_invalid_budget_before_access(change: dict[str, int]) -> None:
    http = _SyntheticStock()
    transport = StockOllamaTransport(origin=_ORIGIN, opener=cast(OpenerDirector, http))
    with pytest.raises(LocalModelBadOutput):
        run_stock_experiment(transport, replace(_request(), **change))
    assert not http.calls


def test_experimental_stock_checks_current_digest_before_prompt_dispatch() -> None:
    http = _SyntheticStock()
    transport = StockOllamaTransport(origin=_ORIGIN, opener=cast(OpenerDirector, http))
    request = _request()
    with pytest.raises(LocalModelUnavailable, match="identity_mismatch"):
        run_stock_experiment(
            transport, replace(request, model=replace(request.model, digest="0" * 64))
        )
    assert all(method == "GET" for method, _, _ in http.calls)


def test_experimental_stock_open_profile_controls_are_explicit_when_supplied() -> None:
    http = _SyntheticStock()
    transport = StockOllamaTransport(origin=_ORIGIN, opener=cast(OpenerDirector, http))
    run_stock_experiment(
        transport, replace(_request(), context_tokens=2048, keep_alive_s=90, think=None)
    )
    body = next(data for method, _, data in http.calls if method == "POST")
    assert isinstance(body, dict) and body["keep_alive"] == 90 and "think" not in body
    assert body["options"] == {"temperature": 0, "num_predict": 64, "num_ctx": 2048}
