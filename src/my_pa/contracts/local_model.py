"""The local-model port: vectors and JSON judgements from the owner's own model (WP-LMR).

The model runs on the owner's own machine and is reached over the owner's private
network; this module names no runtime and no vendor, only what a caller may ask of
one and what it answers. Two questions and a probe:

* `embed` turns texts into L2-normalised vectors. The adapter truncates each text to
  its configured bound and says which it truncated, so a caller can record it.
* `judge` asks for one JSON object, optionally constrained by a JSON schema. An answer
  that is not a JSON object after one retry is `LocalModelBadOutput`.
* `available` is a cheap, cached probe, so a sweep that finds the machine asleep skips
  without paying a timeout per item.

`LocalModelUnavailable` (unreachable, asleep, timed out, refused) is the one error a
caller is expected to treat as "skip and catch up later"; it is never a reason to
fail a cycle. Every result carries the model that produced it and, for a judgement,
the prompt version and the runtime version, so whatever is stored from it has
provenance.

No I/O here: the port, its request and result values and its errors.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, Protocol

from my_pa.domain.modeling.local_model_policy import Qualification, Role, RouteRequest
from my_pa.domain.modeling.local_model_visual import ValidatedVisualInput, VisualBinding

__all__ = [
    "DEFAULT_NUM_CTX",
    "EmbedRequest",
    "EmbedResult",
    "JudgeRequest",
    "JudgeResult",
    "LocalModelBadOutput",
    "LocalModelError",
    "LocalModelPort",
    "LocalModelUnavailable",
    "RoutedEmbedRequest",
    "RoutedEmbedResult",
    "RoutedJudgeRequest",
    "RoutedJudgeResult",
    "RoutedLocalModelPort",
    "RoutedModelProvenance",
    "RoutedOutputContract",
]

#: The context window a judgement asks for unless the caller says otherwise.
DEFAULT_NUM_CTX: Final = 8192


class LocalModelError(Exception):
    """A local-model call did not produce a usable answer. Names the reason, never the text."""


class LocalModelUnavailable(LocalModelError):  # noqa: N818 - the agreed interface name
    """The model could not be reached in time: the caller skips and catches up later."""


class LocalModelBadOutput(LocalModelError):  # noqa: N818 - the agreed interface name
    """The model answered, but not with what was asked for, even after one retry."""


@dataclass(frozen=True, slots=True)
class EmbedRequest:
    """Texts to turn into vectors, and a closed word naming why (for counts, never logged text)."""

    texts: tuple[str, ...] = field(repr=False)
    purpose: str
    #: WP-PDI-13: the most seconds this one call may wait, when the caller's own
    #: budget is shorter than the runtime's configured timeout (`None`: that timeout).
    timeout_s: float | None = None

    def __post_init__(self) -> None:
        if not self.texts:
            raise ValueError("an embed request carries at least one text")
        if not self.purpose:
            raise ValueError("an embed request names its purpose")
        if self.timeout_s is not None and not self.timeout_s > 0:
            raise ValueError("an embed request timeout is positive")


@dataclass(frozen=True, slots=True)
class EmbedResult:
    """One L2-normalised vector per text, in order, and which texts were truncated."""

    vectors: tuple[tuple[float, ...], ...] = field(repr=False)
    model: str
    dims: int
    truncated: tuple[bool, ...]
    runtime_version: str = ""
    #: The most texts the runtime may have cut to its token context (WP-PDI-20e
    #: corrective 2; an upper bound from its reported token count, 0 if none).
    token_truncated: int = 0


@dataclass(frozen=True, slots=True)
class JudgeRequest:
    """One JSON-constrained judgement: the task, its prompt version and the prompt itself."""

    task: str
    prompt_version: str
    system: str = field(repr=False)
    user: str = field(repr=False)
    json_schema: Mapping[str, object] | None
    max_input_chars: int
    temperature: float = 0.0
    num_ctx: int = DEFAULT_NUM_CTX

    def __post_init__(self) -> None:
        if not self.task or not self.prompt_version:
            raise ValueError("a judgement names its task and prompt version")
        if self.max_input_chars < 1:
            raise ValueError("max_input_chars must be positive")


@dataclass(frozen=True, slots=True)
class JudgeResult:
    """The JSON object the model answered, and the provenance of the answer."""

    output: Mapping[str, object] = field(repr=False)
    model: str
    prompt_version: str
    runtime_version: str
    latency_ms: int
    input_truncated: bool


class LocalModelPort(Protocol):
    """What the application may ask of the owner's local model."""

    def available(self, *, fresh: bool = False) -> bool:
        """A cheap reachability probe, cached for about a minute; `fresh` bypasses the cache.

        A caller that saw `LocalModelUnavailable` mid-pass asks `fresh=True` to tell an
        outage (the runtime is down) from one input the runtime could not answer.
        """
        ...

    def embed(self, request: EmbedRequest) -> EmbedResult:
        """Vectors for `request.texts`; raises `LocalModelUnavailable` or `LocalModelBadOutput`."""
        ...

    def judge(self, request: JudgeRequest) -> JudgeResult:
        """One JSON object; raises `LocalModelUnavailable` or `LocalModelBadOutput`."""
        ...


@dataclass(frozen=True, slots=True)
class RoutedEmbedRequest:
    """Owner-authorized embedding inputs in the currently permitted evidence scope."""

    route: RouteRequest
    authorization_sha256: str = field(repr=False)
    deadline: float
    texts: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class RoutedJudgeRequest:
    """A prepared primary, support, independent or visual input. The adapter selects the model."""

    route: RouteRequest
    authorization_sha256: str = field(repr=False)
    deadline: float
    role: Role
    prompt_version: str
    system: str = field(repr=False)
    user: str = field(repr=False)
    image: ValidatedVisualInput | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class RoutedOutputContract:
    """Owner-curated wire schema and local schema/evidence validator for one task profile.

    The validator must check the complete output, including evidence references,
    against the supplied prepared request. The wire schema alone is not proof
    of validity. Neither schema nor validator is selected by model output.
    """

    output_contract: str
    validator: str
    schema: Mapping[str, object] = field(repr=False)
    accepts: Callable[[RoutedJudgeRequest, Mapping[str, object]], bool] = field(repr=False)


class RoutedModelProvenance(StrEnum):
    """The basis on which a routed adapter established the model identity."""

    UNSPECIFIED = "unspecified"
    ATTESTED = "attested"
    STOCK_OBSERVED = "stock_observed"


@dataclass(frozen=True, slots=True)
class RoutedEmbedResult:
    result: EmbedResult
    qualification: Qualification
    provenance: RoutedModelProvenance = RoutedModelProvenance.UNSPECIFIED


@dataclass(frozen=True, slots=True)
class RoutedJudgeResult:
    result: JudgeResult
    qualification: Qualification
    provenance: RoutedModelProvenance = RoutedModelProvenance.UNSPECIFIED


class RoutedLocalModelPort(Protocol):
    """Opt-in active calls with an explicit serving identity basis.

    The caller resolves rights, supplies the current authorization fingerprint,
    and carries its absolute monotonic deadline through queueing and execution.
    A failed or unavailable routed request does not cause a legacy call.
    """

    def embed_routed(
        self, request: RoutedEmbedRequest, *, current_authorization_sha256: str | None
    ) -> RoutedEmbedResult: ...

    def judge_routed(
        self,
        request: RoutedJudgeRequest,
        *,
        current_authorization_sha256: str | None,
        current_visual_binding: VisualBinding | None = None,
    ) -> RoutedJudgeResult: ...
