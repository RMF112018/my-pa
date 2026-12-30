"""The daily report as one notebook in the owner's reMarkable folder (delivery contract R06).

`ReportNotebookDelivery.run_due` is a step of the cycles plane, beside the Meetings'. On an
operating day it looks for that day's `READY.json` (`domain.reports.daily_brief`), and for
the exact report version it names it:

1. **admits**: READY and manifest, the report by id and version (never "the latest"), its
   digests, its title, type and date, both registers; and composes the body again from the
   projection, which must give the published body letter for letter;
2. **draws** the notebook and compares it with the producer's preflight;
3. **claims** the day in the ledger, checks that the cloud folder is the configured one, by
   its id, and that nothing there has the notebook's name;
4. **uploads** without `--force`, after the ledger says it is about to;
5. **reads back** the PDF the cloud holds. Only its own bytes make a delivery, and only then
   is `DELIVERY.json` written.

An upload that was not read back is looked for first, and sent again only when the cloud
positively says it is not there. Any other finding is a hold with a closed code: nothing is
replaced, no folder is made, no other layout is sent, and no e-mail exists in this path.
After 05:30 New York time nothing is sent; an upload already begun is still looked for.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import Final, Protocol

from my_pa.contracts.ports import (
    FileWorkspaceStore,
    NotebookDeliveryError,
    ReportContentPart,
    ReportContentStore,
    ReportContentStoreError,
    ReportNotebookBinding,
    ReportNotebookDeliveryPort,
    ReportNotebookRecord,
    ReportNotebookStatus,
    UnitOfWork,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.meeting.notebook import (
    PAGE_HEIGHT,
    PAGE_WIDTH,
    Font,
    NotebookLayout,
)
from my_pa.domain.meeting.notebook_enriched import ContentHoldError
from my_pa.domain.reports.content import ReportContent, content_from_decoded
from my_pa.domain.reports.daily_brief import (
    CONTRACT_REVISION,
    DATA_SCHEMA,
    REPORT_TYPE,
    ZONE,
    Admitted,
    DailyBriefHold,
    RegisterRef,
    admit,
    anchors_of,
    canonical,
    check_placed,
    day_times,
    is_operating_day,
    notebook_of,
    ready_manifest,
    report_data,
    report_title,
    strict_json,
)
from my_pa.domain.reports.daily_brief_markdown import ProjectionError, compose
from my_pa.domain.reports.daily_brief_notebook import PROFILE, layout_sha256, missing_words
from my_pa.domain.reports.daily_feedback import ANCHORS_NAME, anchors_document
from my_pa.domain.reports.daily_qualification import check_record
from my_pa.domain.reports.errors import ReportValidationError
from my_pa.domain.reports.records import StoredReportVersion
from my_pa.domain.reports.vocabulary import ContentFormat, LifecycleState
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "BuiltReportNotebook",
    "ReportNotebookDelivery",
    "ReportNotebookRun",
    "ReportNotebookSettings",
]

#: The most of one private file this step reads.
_MOST_BYTES: Final = 4 * 1024 * 1024
#: Between two looks at a day that is held or not confirmed.
_WAIT: Final = timedelta(minutes=2)
#: The least a claim holds. Never less than twice the tick's budget (`lease`): a claim that
#: is over belongs to a worker that is gone, not to one still uploading.
_LEASE: Final = timedelta(minutes=5)
_MOST_ATTEMPTS: Final = 8

type Log = Callable[[Mapping[str, object]], None]


class ReportPdfPort(Protocol):
    """The Meetings' own renderer (`infrastructure.meeting_notebooks.render.NotebookPdf`)."""

    def measure(self, text: str, font: Font, size: float) -> float: ...

    def render(self, layout: NotebookLayout) -> bytes: ...

    def check(
        self,
        layout: NotebookLayout,
        native: bytes,
        final: bytes,
        *,
        expected_pages: int,
        page_size: tuple[float, float],
        regular: bool,
    ) -> tuple[str, ...]: ...


@dataclass(frozen=True, slots=True)
class ReportNotebookSettings:
    workspace_id: str
    #: The workspace folder that holds a folder for each day.
    days_root: str
    #: The one cloud folder, by path and by the cloud's own id.
    remote_folder: str
    remote_folder_id: str
    #: The first day of this delivery contract; `None`: no day is.
    first_day: date | None
    tick_budget: timedelta = timedelta(seconds=90)

    @property
    def lease(self) -> timedelta:
        return max(_LEASE, 2 * self.tick_budget + timedelta(minutes=1))


@dataclass(frozen=True, slots=True)
class BuiltReportNotebook:
    admitted: Admitted
    layout: NotebookLayout
    layout_sha256: str
    pdf: bytes = field(repr=False)
    #: Where each action is printed (`domain.reports.daily_feedback`), for reading ink back.
    anchors: bytes = field(repr=False)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.pdf).hexdigest()


@dataclass(frozen=True, slots=True)
class ReportNotebookRun:
    """One tick: `outcome` is `idle`, `waiting`, `held`, `unconfirmed` or `delivered`."""

    outcome: str
    day: date | None = None
    reason: str | None = None


_IDLE: Final = ReportNotebookRun("idle")


class ReportNotebookDelivery:
    def __init__(
        self,
        *,
        unit_of_work: Callable[[], UnitOfWork],
        stores: Callable[[str], FileWorkspaceStore],
        content_store: ReportContentStore | None,
        pdf: ReportPdfPort,
        delivery: ReportNotebookDeliveryPort | None,
        settings: ReportNotebookSettings,
        clock: Callable[[], datetime],
        log: Log,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._stores = stores
        self._content_store = content_store
        self._pdf = pdf
        self._delivery = delivery
        self._settings = settings
        self._clock = clock
        self._log = log

    # ---- the step ---------------------------------------------------------------------

    def run_due(self, principal_id: str) -> ReportNotebookRun:
        now = self._clock()
        day = now.astimezone(ZONE).date()
        first = self._settings.first_day
        if first is None or day < first or not is_operating_day(day):
            return _IDLE
        times = day_times(day)
        if now < times.cutoff:
            return _IDLE
        with self._unit_of_work() as unit:
            record = unit.report_notebooks.read(principal_id, day)
        if record is not None and record.status is ReportNotebookStatus.DELIVERED:
            self._receipt(record)
            return _IDLE
        if record is not None and record.check_after > now:
            return ReportNotebookRun("waiting", day, record.reason_code)
        open_ = now < times.recovery_stops
        # An upload that began may have arrived, whatever happened to its worker since.
        begun = record is not None and record.attempts > 0
        try:
            if record is not None and begun:
                found = self._look_again(principal_id, record)
                if found is not None:
                    return found
                if not open_ or record.attempts >= _MOST_ATTEMPTS:
                    return self._unconfirmed(principal_id, record, "not_in_the_cloud")
            if not open_:
                return _IDLE
            ready = self._read(self._path(day, "READY.json"))
            if ready is None:
                return ReportNotebookRun("waiting", day, "no_ready")
            built = self._build(principal_id, day, ready, now)
            return self._deliver(principal_id, built, record)
        except DailyBriefHold as hold:
            reason = hold.code
        except ContentHoldError as hold:
            reason = f"layout_{hold.code}"
        except NotebookDeliveryError as error:
            reason = f"cloud_{error.code}"
        if record is not None and begun:
            return self._unconfirmed(principal_id, record, reason)
        return self._hold(principal_id, day, reason)

    def build(self, principal_id: str, day: date) -> BuiltReportNotebook:
        """The day's notebook as it would be sent, for the operator; nothing is written."""
        ready = self._read(self._path(day, "READY.json"))
        if ready is None:
            raise DailyBriefHold("no_ready")
        return self._build(principal_id, day, ready, self._clock())

    # ---- admitting and drawing --------------------------------------------------------

    def _path(self, day: date, name: str) -> str:
        return f"{self._settings.days_root}/{day.isoformat()}/{name}"

    def _read(self, path: str) -> bytes | None:
        """One private file whole, or `None` when it is not there."""
        store = self._stores(self._settings.workspace_id)
        try:
            entry = store.stat(path)
        except FilesRefusal as refusal:
            if refusal.reason is FilesReason.NOT_FOUND:
                return None
            raise DailyBriefHold("files_unavailable") from None
        if entry.size is None or entry.size > _MOST_BYTES:
            raise DailyBriefHold("file_too_large")
        try:
            reader = store.open_download(path, expected_version=entry.version)
            try:
                return b"".join(reader.read_range(0, entry.size))
            finally:
                reader.close()
        except FilesRefusal:
            raise DailyBriefHold("files_unavailable") from None

    def _build(
        self, principal_id: str, day: date, ready: bytes, now: datetime
    ) -> BuiltReportNotebook:
        root = f"{self._settings.days_root}/{day.isoformat()}"
        manifest = self._read(ready_manifest(ready, day=day, root=root).path)
        if manifest is None:
            raise DailyBriefHold("manifest_missing")
        admitted = admit(ready, manifest, day=day, root=root, now=now)
        if (ref := admitted.qualification) is not None:
            record = self._read(ref.path)
            if record is None or (len(record), hashlib.sha256(record).hexdigest()) != (
                ref.bytes,
                ref.sha256,
            ):
                raise DailyBriefHold("qualification_mismatch")
            check_record(
                record,
                day=day,
                run_id=admitted.run_id,
                limitations=admitted.limitations,
                lanes=admitted.lanes,
                synthesis_sha256=admitted.synthesis.sha256,
            )
        content = self._report(principal_id, admitted)
        body = content.body or ""
        projection = self._read(admitted.projection.path)
        if (
            projection is None
            or len(projection) != admitted.projection.bytes
            or hashlib.sha256(projection).hexdigest() != admitted.projection.sha256
        ):
            raise DailyBriefHold("projection_mismatch")
        try:
            composed = compose(strict_json(projection, "projection_unreadable"), day=day)
        except ProjectionError as error:
            raise DailyBriefHold(f"projection_{error.code}") from None
        if composed.body != body:
            raise DailyBriefHold("body_is_not_its_projection")
        if content.data != report_data(
            day,
            run_id=admitted.run_id,
            projection_sha256=admitted.projection.sha256,
            composed=composed,
        ):
            raise DailyBriefHold("report_data")

        drawn = notebook_of(day, body, self._pdf.measure, limited=bool(admitted.limitations))
        layout, digest = drawn.layout, layout_sha256(drawn.layout)
        pages = len(layout.pages)
        if digest != admitted.preflight.layout_sha256 or pages != admitted.preflight.pages:
            raise DailyBriefHold("not_the_preflight")
        check_placed(composed, drawn, limitations=admitted.limitations, placed=admitted.placed)
        texts = [op.text for page in layout.pages for op in page.operations if hasattr(op, "text")]
        if missing_words(drawn.brief, texts):
            raise DailyBriefHold("text_missing")
        pdf = self._pdf.render(layout)
        failed = self._pdf.check(
            layout,
            pdf,
            pdf,
            expected_pages=pages,
            page_size=(PAGE_WIDTH, PAGE_HEIGHT),
            regular=True,
        )
        if failed:
            raise DailyBriefHold(f"check_{failed[0]}")
        anchors = anchors_of(
            composed,
            drawn,
            {
                "operating_date": day.isoformat(),
                "run_id": admitted.run_id,
                "report_id": admitted.report.report_id,
                "version_id": admitted.report.version_id,
                "version_number": admitted.report.version_number,
                "body_sha256": admitted.report.body_sha256,
                "profile": PROFILE,
                "layout_sha256": digest,
                "pdf_sha256": _sha256(pdf),
            },
        )
        return BuiltReportNotebook(
            admitted, layout, digest, pdf, canonical(anchors_document(anchors))
        )

    def _report(self, principal_id: str, admitted: Admitted) -> ReportContent:
        ref = admitted.report
        with self._unit_of_work() as unit:
            stored = unit.general_reports.read_version(
                ref.report_id, principal_id=principal_id, version_id=ref.version_id
            )
            for register in (admitted.action_register, admitted.pulse_register):
                self._register(
                    unit.general_reports.read_version(
                        register.report_id,
                        principal_id=principal_id,
                        version_id=register.version_id,
                    ),
                    register,
                )
        if stored is None:
            raise DailyBriefHold("report_not_found")
        version, facts = stored.version, stored.content
        if version.report_type != REPORT_TYPE:
            raise DailyBriefHold("another_report_type")
        if version.report_date != admitted.day or version.title != report_title(admitted.day):
            raise DailyBriefHold("another_day")
        if version.version_number != ref.version_number:
            raise DailyBriefHold("report_version")
        if stored.root.head_version_id != ref.version_id:
            raise DailyBriefHold("report_revised_after_ready")
        if stored.root.lifecycle_state is not LifecycleState.ACTIVE:
            raise DailyBriefHold("report_not_active")
        times = day_times(admitted.day)
        if not times.cutoff < version.recorded_at <= admitted.ready_at:
            raise DailyBriefHold("report_time")
        if facts.format is not ContentFormat.MIXED or facts.decoded_sha256 != ref.content_sha256:
            raise DailyBriefHold("report_content")
        content = self._whole(stored)
        body = (content.body or "").encode("utf-8")
        if len(body) != ref.body_bytes or hashlib.sha256(body).hexdigest() != ref.body_sha256:
            raise DailyBriefHold("report_body")
        if not isinstance(content.data, dict) or content.data.get("schema") != DATA_SCHEMA:
            raise DailyBriefHold("report_data")
        return content

    @staticmethod
    def _register(stored: StoredReportVersion | None, ref: RegisterRef) -> None:
        if (
            stored is None
            or stored.version.version_number != ref.version_number
            or stored.content.decoded_sha256 != ref.content_sha256
        ):
            raise DailyBriefHold("register_mismatch")

    def _whole(self, stored: StoredReportVersion) -> ReportContent:
        """The content with its bytes: a large one is read, verified, from the report store."""
        facts = stored.content
        if facts.materialized:
            return facts
        if self._content_store is None:
            raise DailyBriefHold("report_store_unconfigured")
        try:
            decoded = self._content_store.read(
                stored.content_id,
                ReportContentPart.DECODED,
                expected_sha256=facts.decoded_sha256,
                expected_byte_count=facts.decoded_byte_count,
            )
            content = content_from_decoded(facts.format, decoded)
        except (ReportContentStoreError, ReportValidationError):
            raise DailyBriefHold("report_store_unreadable") from None
        if content.decoded_sha256 != facts.decoded_sha256:
            raise DailyBriefHold("report_content")
        return content

    # ---- sending ----------------------------------------------------------------------

    def _cloud(self) -> ReportNotebookDeliveryPort:
        if self._delivery is None:
            raise DailyBriefHold("uploader_unconfigured")
        return self._delivery.with_time_left(self._settings.tick_budget.total_seconds())

    def _check_folder(self, cloud: ReportNotebookDeliveryPort) -> None:
        """The configured folder, one of its name at every level, with the configured id."""
        parent = "/"
        for name in self._settings.remote_folder[1:].split("/"):
            count = cloud.list_folder(parent).count((True, name))
            if count != 1:
                raise DailyBriefHold("folder_missing" if count == 0 else "folder_ambiguous")
            parent = f"{parent.rstrip('/')}/{name}"
        entry = cloud.stat(self._settings.remote_folder)
        if entry is None or entry.document_id != self._settings.remote_folder_id:
            raise DailyBriefHold("folder_identity")

    def _named(self, cloud: ReportNotebookDeliveryPort, name: str) -> int:
        return sum(entry == name for _, entry in cloud.list_folder(self._settings.remote_folder))

    def _deliver(
        self, principal_id: str, built: BuiltReportNotebook, record: ReportNotebookRecord | None
    ) -> ReportNotebookRun:
        admitted, name = built.admitted, built.layout.name
        day = admitted.day
        binding = ReportNotebookBinding(
            operating_date=day,
            report_id=admitted.report.report_id,
            version_id=admitted.report.version_id,
            version_number=admitted.report.version_number,
            content_sha256=admitted.report.content_sha256,
            body_sha256=admitted.report.body_sha256,
            ready_sha256=admitted.ready_sha256,
            manifest_sha256=admitted.manifest.sha256,
            profile=PROFILE,
            layout_sha256=built.layout_sha256,
            pdf_sha256=built.sha256,
            page_count=len(built.layout.pages),
            folder_id=self._settings.remote_folder_id,
            remote_path=f"{self._settings.remote_folder}/{name}",
        )
        # The earlier contract's receipt means that the day was already sent, by e-mail.
        if self._read(self._path(day, "DELIVERY.json")) is not None:
            raise DailyBriefHold("day_has_a_delivery")
        cloud = self._cloud()
        self._check_folder(cloud)
        there = self._named(cloud, name) > 0
        # Our own earlier upload may have landed late: it is read back, not sent again.
        began = record is not None and record.attempts > 0
        if record is not None and began and record.binding != binding:
            raise DailyBriefHold("another_version_began")
        ours = began
        if there and not ours:
            raise DailyBriefHold("document_already_there")
        self._keep(self._path(day, f"NOTEBOOK/{name}.pdf"), built.pdf)
        self._keep(self._path(day, ANCHORS_NAME), built.anchors)

        now = self._clock()
        if not there and now >= day_times(day).recovery_stops:
            raise DailyBriefHold("recovery_is_over")
        with self._unit_of_work() as unit:
            fence = unit.report_notebooks.claim(
                principal_id, binding, at=now, until=now + self._settings.lease
            )
        if fence is None:
            return ReportNotebookRun("waiting", day, "claimed_by_another")
        self._attempt(binding, fence, now)
        now = self._clock()
        if not there and now >= day_times(day).recovery_stops:
            return ReportNotebookRun("waiting", day, "recovery_is_over")
        with self._unit_of_work() as unit:
            if not unit.report_notebooks.begin_upload(principal_id, day, fence, at=now):
                return ReportNotebookRun("waiting", day, "claim_is_over")
            begun = unit.report_notebooks.read(principal_id, day)
        if begun is None:
            raise RuntimeError("a claimed day has a row")
        if there:
            return self._look_again(principal_id, begun) or self._unconfirmed(
                principal_id, begun, "not_in_the_cloud"
            )
        try:
            cloud.put_in_folder(self._settings.remote_folder, name, built.pdf)
        except NotebookDeliveryError as error:
            # The cloud may have it all the same: the next look says.
            return self._unconfirmed(principal_id, begun, f"cloud_{error.code}")
        return self._look_again(principal_id, begun) or self._unconfirmed(
            principal_id, begun, "not_in_the_cloud"
        )

    def _look_again(
        self, principal_id: str, record: ReportNotebookRecord
    ) -> ReportNotebookRun | None:
        """What the cloud has of an upload that began; `None`: positively nothing."""
        binding = record.binding
        if binding is None:
            raise RuntimeError("an upload that began is bound")
        try:
            cloud = self._cloud()
            self._check_folder(cloud)
            count = self._named(cloud, binding.remote_path.rpartition("/")[2])
            if count == 0:
                return None
            if count > 1:
                return self._unconfirmed(principal_id, record, "document_twice")
            document = cloud.stat(binding.remote_path)
            pdf = cloud.stored_pdf(binding.remote_path)
        except NotebookDeliveryError as error:
            return self._unconfirmed(principal_id, record, f"cloud_{error.code}")
        except DailyBriefHold as hold:
            return self._unconfirmed(principal_id, record, hold.code)
        if document is None or hashlib.sha256(pdf).hexdigest() != binding.pdf_sha256:
            return self._unconfirmed(principal_id, record, "another_document")
        day = record.operating_date
        with self._unit_of_work() as unit:
            if not unit.report_notebooks.delivered(
                principal_id, day, record.fence, document, at=self._clock()
            ):
                return ReportNotebookRun("waiting", day, "claim_is_over")
            done = unit.report_notebooks.read(principal_id, day)
        if done is None:
            raise RuntimeError("a delivered day has a row")
        self._receipt(done)
        return ReportNotebookRun("delivered", day)

    def _hold(self, principal_id: str, day: date, reason: str) -> ReportNotebookRun:
        now = self._clock()
        with self._unit_of_work() as unit:
            unit.report_notebooks.hold(principal_id, day, reason, at=now, check_after=now + _WAIT)
        return ReportNotebookRun("held", day, reason)

    def _unconfirmed(
        self, principal_id: str, record: ReportNotebookRecord, reason: str
    ) -> ReportNotebookRun:
        now = self._clock()
        with self._unit_of_work() as unit:
            unit.report_notebooks.unconfirmed(
                principal_id,
                record.operating_date,
                record.fence,
                reason,
                at=now,
                check_after=now + _WAIT,
            )
        return ReportNotebookRun("unconfirmed", record.operating_date, reason)

    # ---- the day's private evidence ---------------------------------------------------

    def _attempt(self, binding: ReportNotebookBinding, fence: int, at: datetime) -> None:
        said = canonical(
            {
                "schema": "tbr-daily-notebook-attempt/1.0",
                "delivery_contract_revision": CONTRACT_REVISION,
                "claimed_at": at.isoformat(),
                "fence": fence,
                "intent": {**asdict(binding), "operating_date": binding.operating_date.isoformat()},
            }
        )
        self._keep(self._path(binding.operating_date, f"NOTEBOOK/ATTEMPT-{fence:03}.json"), said)

    def _receipt(self, record: ReportNotebookRecord) -> None:
        """`DELIVERY.json`, once; made from the ledger alone, so a lost write is made again."""
        binding = record.binding
        if binding is None or record.delivered_at is None:
            raise RuntimeError("a delivered day is bound and dated")
        day = record.operating_date
        path = self._path(day, "DELIVERY.json")
        try:
            self._stores(self._settings.workspace_id).stat(path)
            return
        except FilesRefusal as refusal:
            if refusal.reason is not FilesReason.NOT_FOUND:
                return
        said = canonical(
            {
                "schema_version": "2.0",
                "delivery_contract_revision": CONTRACT_REVISION,
                "status": "DELIVERED",
                "channel": "remarkable_notebook",
                "operating_date": day.isoformat(),
                "report": {
                    "report_id": binding.report_id,
                    "version_id": binding.version_id,
                    "version_number": binding.version_number,
                    "content_sha256": binding.content_sha256,
                    "body_sha256": binding.body_sha256,
                },
                "ready_sha256": binding.ready_sha256,
                "manifest_sha256": binding.manifest_sha256,
                "notebook": {
                    "profile": binding.profile,
                    "layout_sha256": binding.layout_sha256,
                    "pdf_sha256": binding.pdf_sha256,
                    "pages": binding.page_count,
                },
                "cloud": {
                    "folder_id": binding.folder_id,
                    "document_id": record.remote_id,
                    "path": binding.remote_path,
                    "modified_client": record.remote_modified_client,
                },
                "attempts": record.attempts,
                "delivered_at": record.delivered_at.isoformat(),
                "limitations": [
                    "The cloud's PDF was read back with these bytes; whether the tablet has "
                    "synchronized it is not observed."
                ],
            }
        )
        try:
            self._keep(path, said)
        except DailyBriefHold as hold:
            self._log({"event": "report_notebooks.receipt", "reason": hold.code})

    def _keep(self, path: str, data: bytes) -> None:
        """A new file, whole, or the same bytes already there; never another's replaced."""
        try:
            store = self._stores(self._settings.workspace_id)
            with self._unit_of_work() as unit:
                unit.file_workspace.lock_workspace(self._settings.workspace_id)
                try:
                    if store.stat(path, include_sha256=True).sha256 == _sha256(data):
                        return
                    raise DailyBriefHold("evidence_differs")
                except FilesRefusal as refusal:
                    if refusal.reason is not FilesReason.NOT_FOUND:
                        raise
                _folder(store, path.rpartition("/")[0])
                upload_id = issue_identifier(IdKind.FILE_UPLOAD)
                store.begin_upload(upload_id)
                try:
                    store.append_upload(upload_id, 0, (data,), limit=len(data))
                    store.publish_upload(upload_id, path, length=len(data), sha256=_sha256(data))
                finally:
                    store.discard_upload(upload_id)
        except FilesRefusal:
            raise DailyBriefHold("evidence_not_written") from None


def _folder(store: FileWorkspaceStore, path: str) -> None:
    try:
        store.mkdir(path, parents=True)
    except FilesRefusal as refusal:
        if refusal.reason is not FilesReason.EXISTS:
            raise


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
