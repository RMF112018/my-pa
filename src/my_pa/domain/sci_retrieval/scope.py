"""SCI-R042: scope, authorization, availability, version and as-of admission.

`admit` runs before any ranking, fusion, expansion or packaging, on every lane
(exact, lexical, vector and relationship candidates alike). A candidate is
admitted only when every rule holds:

* authorization: the target project is in the principal's explicit grants
  (otherwise nothing at all is admitted); a candidate of the target project
  is in scope; a candidate of another project is in scope only when that
  project is granted AND cross-project retrieval is both requested and
  authorized; a candidate of `unknown` project scope only when unknown scope
  is both requested and authorized;
* filters: its source kind is requested, its role is requested (when roles
  are filtered), its lane is an eligible method, and its version equals the
  query's pin for that source (when pinned);
* availability: its status is `current` (`staged`, `superseded`, `withdrawn`
  and `unknown` are never current);
* as-of: it was indexed and became available at or before the cutoff, so a
  historical query cannot see a passage indexed after it.

The result is the admitted candidates only, in a canonical order. It never
carries a count, an id, a flag or any other trace of what was dropped, so a
denied lookup is observably identical to a lookup over a corpus that never
held the denied items.
"""

from __future__ import annotations

from collections.abc import Iterable

from my_pa.domain.sci_retrieval.facts import (
    Availability,
    Candidate,
    Query,
    RetrievalInputError,
)

__all__ = ["admit", "admits", "in_scope"]


def in_scope(candidate: Candidate, query: Query) -> bool:
    """Authorization only: is the candidate's project scope visible to this principal?"""
    if query.project not in query.grants:
        return False
    if candidate.project is None:
        return query.unknown_scope.effective
    if candidate.project == query.project:
        return True
    return query.cross_project.effective and candidate.project in query.grants


def admits(candidate: Candidate, query: Query) -> bool:
    if not in_scope(candidate, query):
        return False
    if candidate.source_kind not in query.kinds:
        return False
    if query.roles is not None and candidate.role not in query.roles:
        return False
    if candidate.method not in query.methods:
        return False
    if candidate.status is not Availability.CURRENT:
        return False
    pin = query.version_pins.get(candidate.source_id)
    if pin is not None and pin != candidate.version:
        return False
    return candidate.indexed_at <= query.as_of and candidate.available_from <= query.as_of


def _order(candidate: Candidate) -> tuple[str, str, str, str, str]:
    return (*candidate.sort_key(), str(candidate.score))


def admit(candidates: Iterable[Candidate], query: Query) -> tuple[Candidate, ...]:
    """The admitted candidates, de-duplicated, in canonical order; nothing else."""
    if not isinstance(query, Query):
        raise RetrievalInputError("query_invalid", "query")
    pool = tuple(candidates)
    if not all(isinstance(item, Candidate) for item in pool):
        raise RetrievalInputError("candidate_invalid", "candidates")
    return tuple(sorted({item for item in pool if admits(item, query)}, key=_order))
