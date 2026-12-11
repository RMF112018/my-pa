"""The web `review.list` decoder admits exactly the Python Entity proposal kinds.

`review.list` emits every proposal's kind, server-produced ones included, and
the decoder fails a whole page on a kind it does not know. A kind added in
Python without the web list breaks the review queue, so the two are pinned.
"""

from __future__ import annotations

import re
from pathlib import Path

from my_pa.domain.relationship.proposal_payload import EntityProposalKind

DECODER = Path(__file__).resolve().parents[2] / "web/src/lib/api/decode/capabilities/review.list.ts"
_BLOCK = re.compile(r"export const ENTITY_PROPOSAL_KINDS = \[(?P<body>.*?)\] as const;", re.S)
_TOKEN = re.compile(r'"([a-z_]+)"')


def test_web_entity_proposal_kinds_match_python() -> None:
    match = _BLOCK.search(DECODER.read_text(encoding="utf-8"))
    assert match is not None, "ENTITY_PROPOSAL_KINDS is no longer declared in review.list.ts"
    body = "\n".join(line.split("//", 1)[0] for line in match["body"].splitlines())
    web = _TOKEN.findall(body)
    assert len(web) == len(set(web)), "a web Entity proposal kind is listed twice"
    assert set(web) == {kind.value for kind in EntityProposalKind}
