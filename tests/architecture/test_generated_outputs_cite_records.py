"""WP-CITE: what my-pa writes for the user names records by citation, never bare id.

Each generated-output renderer is driven with synthetic records whose ids have
the issued shape (lowercase hex), and its user-facing text is scanned with the
platform's own `find_bare_ids`. A renderer that puts a bare record id back into
its output turns this red:

* the meeting-prep document (`render_prep_markdown`, item list and brief
  footer), whose evidence records are their citations;
* the meeting notebook PDF's subject (`build_regular_notebook`) and the
  standup notebook's (`build_standup_prep`), uploaded to the files workspace
  and the reMarkable;
* the standup list row `source` my-pa drafts (`_meeting_citation`);
* the context packet's PULSE evidence excerpt (`context.prepare`).

Unmarked: FAST. Pure: no database, no fonts, no network.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Final

from my_pa.adapters.mcp.tools import TOOLS
from my_pa.application import standup_signals
from my_pa.application.context import providers
from my_pa.domain.common.citation import citation_tag, find_bare_ids
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.meeting import notebook
from my_pa.domain.meeting.notebook import NotebookMeeting
from my_pa.domain.meeting.prep import (
    EvidenceKind,
    PrepRunRequest,
    render_prep_markdown,
)
from my_pa.domain.search.query import SearchQuery

START: Final = datetime(2026, 12, 4, 20, 30, tzinfo=UTC)


def _id(kind: IdKind, digit: str) -> str:
    return f"{kind.value}_{digit * 32}"


MEETING: Final = _id(IdKind.MEETING, "a")
MESSAGE: Final = _id(IdKind.COMMUNICATION_MESSAGE, "b")
CONSTRAINT: Final = _id(IdKind.PROJECT_CONSTRAINT, "c")
PLAN: Final = _id(IdKind.PREP_PLAN, "d")


def _request(brief: str | None) -> PrepRunRequest:
    document: dict[str, object] = {
        "meeting_id": MEETING,
        "plan_id": PLAN,
        "plan_version": 1,
        "items": [
            {
                "kind": "open_item",
                "title": "Steel shop drawings",
                "rationale": "Overdue.",
                "evidence": [
                    {"kind": EvidenceKind.COMMUNICATION_MESSAGE.value, "record_id": MESSAGE},
                    {"kind": EvidenceKind.CONSTRAINT.value, "record_id": CONSTRAINT},
                ],
            }
        ],
    }
    if brief is not None:
        document["brief_markdown"] = brief
    return PrepRunRequest.build(**document)


def test_the_prep_item_list_cites_its_evidence_and_names_no_id() -> None:
    cited = {
        MESSAGE: citation_tag(
            IdKind.COMMUNICATION_MESSAGE,
            MESSAGE,
            {"subject": "Steel", "sender": "Example Builders", "sent_at": START},
        )
    }
    markdown = render_prep_markdown(_request(None), citations=cited)
    assert find_bare_ids(markdown) == ()
    assert cited[MESSAGE] in markdown
    # An evidence record that could not be cited is named by its kind alone.
    assert "\n  - A constraint\n" in markdown
    assert find_bare_ids(render_prep_markdown(_request(None))) == ()


def test_the_prep_brief_footer_names_no_id() -> None:
    markdown = render_prep_markdown(_request("# Brief\n\nSee the cited items."))
    assert find_bare_ids(markdown) == ()
    assert markdown.endswith("(prep_render_v3)._")


def test_the_notebook_subjects_cite_the_meeting() -> None:
    meeting = NotebookMeeting(
        meeting_id=MEETING,
        title="Synthetic Coordination",
        start_at=START,
        end_at=START,
        timezone_name="America/New_York",
    )
    subject = notebook._subject(meeting)
    assert find_bare_ids(subject) == ()
    assert "Notes from the meeting Synthetic Coordination at 3:30 PM on 12/04/2026" in subject


@dataclass(frozen=True)
class _Meeting:
    meeting_id: str
    title: str
    start_at: datetime
    timezone_name: str = "America/New_York"
    transcript_id: str | None = None


def test_a_standup_row_source_cites_the_meeting() -> None:
    source = standup_signals._meeting_citation(_Meeting(MEETING, "TBR standup", START))
    assert find_bare_ids(f"My PA standup 2026-12-04 | {source} | notebook p1") == ()
    assert source == "Notes from the meeting TBR standup at 3:30 PM on 12/04/2026"


def test_capabilities_get_tells_clients_to_use_the_citation_verbatim() -> None:
    """The published `capabilities.get` description carries the citation rule."""
    (tool,) = (tool for tool in TOOLS if tool.name == "capabilities.get")
    description = tool.description or ""
    assert "`citation`" in description
    assert "word for word" in description


class _Plane:
    def __init__(self, **answers: object) -> None:
        self._answers = answers

    def __getattr__(self, name: str) -> object:
        return lambda *_args: self._answers[name]


def test_the_context_pulse_excerpt_names_no_id() -> None:
    """A PULSE item reaches the context packet as its reason, not its id."""
    task = _id(IdKind.TASK, "e")
    pulse_item = SimpleNamespace(
        pulse_id=_id(IdKind.PULSE, "f"),
        item_ref=task,
        basis_refs=(),
        reason="Due tomorrow: crane pad detail",
        generated_at=START,
    )
    unit_of_work = SimpleNamespace(
        situations=_Plane(list_situations=()),
        projects=_Plane(list_projects=()),
        pulse=_Plane(derive_pulse=(pulse_item,)),
        continuity_read=None,
    )
    authorization = SimpleNamespace(
        principal=SimpleNamespace(principal_id="prn_" + "1" * 32), at=START
    )
    gathered = providers._search_continuity(unit_of_work, authorization, SearchQuery(task), (), ())
    texts = [item.text for item in gathered.evidence]
    assert texts, "the PULSE item was not gathered"
    for text in texts:
        assert find_bare_ids(text) == ()
