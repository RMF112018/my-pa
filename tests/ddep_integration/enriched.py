"""MPI-DDEP NCS: the isolated composition for briefs with layout codes. Invented content only.

The native mock keeps what My PA keeps: the rendered text with the run's last line, and one
`prep_runs` row with the digest of the brief that was sent. It answers with the ids and both
digests, so what the job knows and what the store shows come by two ways.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from sqlalchemy import text

from my_pa.application.notebook_preflight import LayoutCheck, check_layout
from my_pa.application.prep_dispatch import NativePrepVersion
from my_pa.domain.meeting.notebook import NotebookMeeting
from my_pa.domain.meeting.notebook_enriched import has_codes
from my_pa.domain.meeting.prep import (
    PrepItemInput,
    PrepItemKind,
    PrepRunRequest,
    render_prep_markdown,
)
from my_pa.domain.meeting.prep_roster import EligibilityRules, RosterEntry
from my_pa.infrastructure.meeting_notebooks.render import layout_identity
from tests.ddep_integration.composition import PRINCIPAL, Composition, NativeMock, _id
from tests.ddep_integration.envelopes import sha
from tests.ddep_integration.open_items import FOLDER
from tests.meeting_notebook_fixtures import required_notebook_fonts

FIXTURES = Path(__file__).parents[1] / "fixtures" / "notebook_codes" / "ncs_r01a"
#: Three briefs of the published R01A candidate, as they were, and the standup of COR/NCS R02
#: in the place of the fourth, whose sums and sources agreed with no record.
BRIEFS = {
    text_.split("\n")[1].removeprefix("# "): text_
    for text_ in (
        path.read_text(encoding="utf-8")
        for path in (*sorted(FIXTURES.glob("*.md")), FOLDER / "fictional-standup.md")
    )
}
OLD_STANDUP = (FIXTURES / "fictional-standup.md").read_text(encoding="utf-8")


def sections_of(brief: str) -> dict[str, str]:
    """What a composer says: topic by topic, the heading where it wrote of it."""
    targets = [x.removeprefix("Detail: ") for x in brief.split("\n") if x.startswith("Detail: ")]
    return {f"topic-{n}": target for n, target in enumerate(targets, 1)}


def items_of(brief: str) -> tuple[PrepItemInput, ...]:
    return tuple(
        PrepItemInput(PrepItemKind.TOPIC, heading, "", True, ())
        for heading in sections_of(brief).values()
    )


class RunNative(NativeMock):
    """Stores a submitted brief as `prep.run.submit` does, and reads it back with its run."""

    def history(self, meeting_id: str) -> Sequence[NativePrepVersion]:
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT v.version_number, v.content_sha256, v.recorded_at, v.prep_version_id,"
                    " r.run_id, r.brief_sha256 FROM knowledge.meeting_prep_versions v"
                    " LEFT JOIN knowledge.prep_runs r ON r.prep_version_id = v.prep_version_id"
                    " AND r.principal_id = v.principal_id"
                    " WHERE v.principal_id = :me AND v.meeting_id = :id ORDER BY 1"
                ),
                {"me": PRINCIPAL, "id": meeting_id},
            ).all()
        return tuple(
            NativePrepVersion(
                r[0], r[5] or r[1], r[2], r[1], prep_version_id=r[3], prep_run_id=r[4]
            )
            for r in rows
        )

    def submit(self, meeting_id: str, digest: str) -> None:
        brief = self.desk[digest]
        items = items_of(brief) or (PrepItemInput(PrepItemKind.TOPIC, "All", "", True, ()),)
        self.sent.append((self.clock(), meeting_id, digest))
        with self.engine.begin() as connection:
            run = PrepRunRequest(meeting_id, None, None, items, brief)
            self.write(connection, meeting_id, render_prep_markdown(run))
            version = connection.scalar(
                text(
                    "SELECT prep_version_id FROM knowledge.meeting_prep_versions"
                    " WHERE meeting_id = :id ORDER BY version_number DESC LIMIT 1"
                ),
                {"id": meeting_id},
            )
            connection.execute(
                text(
                    "INSERT INTO knowledge.prep_runs (run_id, principal_id, meeting_id,"
                    " prep_platform, writer_ref, item_rule, render_rule, content_sha256,"
                    " prep_version_id, item_count, created_at, brief_sha256) VALUES (:run, :me,"
                    " :id, 'claude', 'synthetic', 'prep_items_v1', 'prep_render_v3', :content,"
                    " :version, :count, :at, :brief)"
                ),
                {"run": _id("prun", version), "me": PRINCIPAL, "id": meeting_id,
                 "content": sha(f"run:{digest}"), "version": version, "count": len(items),
                 "at": self.clock(), "brief": digest},
            )  # fmt: skip


class EnrichedComposition(Composition):
    def __init__(self, url: str, root: Path, now: datetime, rules: EligibilityRules) -> None:
        self.pinned = self.installed = layout_identity(required_notebook_fonts())
        self.checks: list[LayoutCheck] = []
        super().__init__(url, root, now, rules)
        self.native = RunNative(self.engine, self.clock)
        self.restart()

    def check_layout(self, entry: RosterEntry, body: str | None) -> LayoutCheck | None:
        if body is None or not has_codes(body):
            return None
        meeting = NotebookMeeting(
            entry.meeting_id, entry.title, entry.start_at, entry.end_at, entry.timezone_name
        )
        sections = sections_of(body)
        found = check_layout(
            body.encode(), meeting, self.pdf, pinned=self.pinned, installed=self.installed,
            topics=sections, sections=sections,
        )  # fmt: skip
        self.checks.append(found)
        return found
