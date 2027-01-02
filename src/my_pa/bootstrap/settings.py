"""Process configuration.

Settings fail closed. An unknown `MY_PA_` variable, an unparseable value, or an
out-of-range value raises rather than falling back to a default, so a typo in a
security-relevant name cannot silently leave the safe setting in place.

No secret is committed. `database_url` and the origin OAuth operator approval
secrets (production remote MCP and isolated GSQS remote-eval) are the settings
whose values may carry credentials; none has a usable default. The messages this
module composes never echo those values, and the fields are `repr=False` so they
do not ride out in `repr(settings)` either — the channel that mattered most,
because pytest prints the `repr` of a failing assertion's operands.

Two channels were open here and are named rather than left to be found. The first
is closed. Pydantic's own `ValidationError` renders `input_value=`, and for a
model validator that input is the whole settings mapping, so the rendered error
carries the URL; the rendering elides the middle of a long input, which is why
this looked closed when tested with a long URL and was not, since a short URL is
rendered whole. `load_settings` used to attach that error to the `SettingsError`
it raises, putting the URL within reach of anything that prints a traceback.
It now composes its message inside the handler and raises *outside* the `except`
block, so both `__cause__` and `__context__` are `None` and no rendering of the
chain — `traceback.format_exception`, `logging.exception`, an unhandled
traceback — reaches the value. `raise … from None` would not have sufficed: it
clears `__cause__` and sets `__suppress_context__`, which quiets those two
renderers, but leaves the `ValidationError` on `__context__` for anything that
walks the chain itself to read out of. Nothing diagnostic was
traded for this; the composed message still names every rejected field with its
reason. `infrastructure.persistence.search._execute` holds bound query text with
the same idiom, and `tests/unit/test_settings.py` walks the chain rather than
reading `str(exc)`, because reading only the top-level message is what let this
survive a review.

The second channel is open by design: `model_dump` and `model_dump_json` return
those credential-bearing fields. They are asked for explicitly rather than
reached by accident, and callers must not log their output. `repr`, `str` and the
exception chain are the paths something reaches without meaning to, and those are
the ones closed.

`MY_PA_DATABASE_URL` is required rather than defaulted, which resolves
`P00-OD-008`. That decision's stated default was to fail closed when the URL is
absent; a default silently aimed every unconfigured process at the canonical
`my_pa` database. The convenience was illusory, because the canonical database
needs a password supplied out of band anyway — so an unset URL either failed to
connect, or, in the one configuration where it worked, pointed a destructive
operation at the migrated corpus. `apps/cli/migration.py` is that path, and it
now refuses to start rather than choosing a target.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from datetime import date, time
from enum import StrEnum
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Final, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from my_pa.contracts.mcp_database_profiles import (
    MCP_DATABASE_TRANSPORT_QUERY_KEYS,
    MCP_PROFILE_OPT_IN_CAPABILITY_NAMES,
)
from my_pa.contracts.oauth import valid_operator_secret
from my_pa.contracts.v1.base import StrictModel
from my_pa.contracts.v1.capabilities import EffectiveLimits
from my_pa.domain.common.citation import CitationEnforcement
from my_pa.domain.extraction.text import MAX_EXTRACTED_CHARACTERS
from my_pa.domain.files.errors import FilesDomainError
from my_pa.domain.files.paths import parse_path
from my_pa.domain.files.publication_observers import ObserverAssignment, parse_observers
from my_pa.domain.files.workspaces import (
    WorkspaceConfig,
    WorkspaceConfigError,
    WriteMode,
    parse_apply_roots,
    parse_workspaces,
)
from my_pa.domain.identity.binding import LOCAL_OPERATOR_UUID, capture_principal_id
from my_pa.domain.identity.webauthn_relying_party import (
    WebAuthnRelyingParty,
    WebAuthnRelyingPartyError,
    parse_allowed_origins,
)
from my_pa.domain.meeting.context import parse_automated_senders
from my_pa.domain.meeting.prep import parse_client_platforms
from my_pa.domain.meeting.prep_lessons import MAX_GAP_SUBJECTS
from my_pa.domain.meeting.prep_plan import parse_daily_window
from my_pa.domain.meeting.prep_review import MAX_GRADE_CHUNKS, parse_self_review_platforms
from my_pa.domain.meeting.prep_roster import EligibilityRules
from my_pa.domain.meeting.prep_wake_account import WakeMailAccount
from my_pa.domain.meeting.standup_notebook import parse_project_map
from my_pa.domain.project_documents.extraction import CHILD_MARGIN_SECONDS
from my_pa.domain.project_documents.quiet_windows import (
    DEFAULT_QUIET_TIMEZONE,
    DEFAULT_QUIET_WINDOWS,
    QuietWindows,
)
from my_pa.domain.reports.daily_start import MAY_BE_MISSING, Window
from my_pa.domain.source.enrollment import MAX_ENROLLMENT_DEPTH

__all__ = [
    "DATABASE_URL_SCHEME",
    "ENV_PREFIX",
    "MAX_FETCH_BYTES_CEILING",
    "MAX_POLL_SLOTS",
    "AuthMode",
    "Environment",
    "GatewayBindMode",
    "GoodNotesRolloutStage",
    "LogLevel",
    "Settings",
    "SettingsError",
    "compact_chatllm_publication",
    "load_settings",
    "parse_poll_at",
]

ENV_PREFIX: Final = "MY_PA_"

#: The only accepted driver. Pinning the scheme rather than accepting bare
#: `postgresql://` keeps a stray `psycopg2` or `asyncpg` install from silently
#: changing which driver the process talks to.
DATABASE_URL_SCHEME: Final = "postgresql+psycopg"

#: Most bytes `sources.fetch` may be configured to read from one object, derived
#: rather than chosen. `D-35` accepts a provider read inside the database
#: transaction *on the ground that the read is bounded*, so this number is also a
#: bound on how long a transaction stays open, and it has to be one a transaction
#: can survive. A ceiling of a gibibyte does not carry that argument.
#:
#: What the MCV extracts is text and Markdown, and `extract_text` quarantines
#: anything decoding to more than `MAX_EXTRACTED_CHARACTERS` as
#: `RESOURCE_LIMIT_EXCEEDED`. A UTF-8 character is at most four bytes, so four
#: bytes per permitted character is the point past which no additional byte can
#: belong to a document this build could ever extract: a larger fetch reads bytes
#: whose only possible outcome is a quarantine. That makes 16 MiB the widest
#: ceiling with a reason behind it rather than the largest round number.
#:
#: Deliberately expressed as the product and not as `16 * 1024 * 1024`. If the
#: extraction bound moves, this moves with it, and the two cannot drift into
#: disagreeing about what a readable document can be.
MAX_FETCH_BYTES_CEILING: Final = MAX_EXTRACTED_CHARACTERS * 4
#: The normal image decode budget in MiB (`image_raster.MAX_RENDER_BYTES`, pinned
#: by a test): an elevated budget is none (`0`) or at least this.
_NORMAL_RENDER_MB: Final = 1024


class Environment(StrEnum):
    """Deployment environment. There is no production value in Phase 01."""

    LOCAL = "local"
    TEST = "test"


class AuthMode(StrEnum):
    """How the HTTP transport establishes the acting Principal.

    Two values, declared rather than inferred. `local_operator` is `D-30` as it
    has always run: loopback is the trust boundary, the composition root issues
    one durable local principal, and no credential is read. `entra` requires a
    bearer token on every request and derives the Principal from its validated
    `(tid, oid)` claims.

    There is no third value and no inference. A deployment that means to
    authenticate says so, and one that names `entra` without the configuration
    it needs does not start — see `Settings._check`. The failure mode this
    forecloses is the one that matters: a missing tenant ID quietly selecting
    the unauthenticated mode on a process an operator believed was
    authenticating.
    """

    LOCAL_OPERATOR = "local_operator"
    ENTRA = "entra"


class GatewayBindMode(StrEnum):
    """Where the gateway listens: local host or explicitly inside a container."""

    LOOPBACK = "loopback"
    CONTAINER = "container"


class LogLevel(StrEnum):
    """Log verbosity."""

    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class GoodNotesRolloutStage(StrEnum):
    """One current GoodNotes Durable Note rollout stage. Default is observe-only.

    Unknown values fail closed at parse. The optional TBR bridge value is
    representable so the combination can be named, and resolving or enabling it
    still fails closed. Boolean capability gates must be a consistent prefix
    for the selected stage; mismatch fails closed rather than dropping down.
    """

    OBSERVE_ONLY = "observe-only"
    PAGE_IDENTITY_DRY_RUN = "page-identity-dry-run"
    SEMANTIC_PROPOSALS_WITHOUT_CANONICAL_NOTE_WRITES = (
        "semantic-proposals-without-canonical-note-writes"
    )
    CANONICAL_WRITES_WITH_DELIVERY_DISABLED = "canonical-writes-with-delivery-disabled"
    NEW_ONLY_SUMMARY_PREVIEW = "new-only-summary-preview"
    OPERATOR_REVIEWED_DELIVERY_CANARY = "operator-reviewed-delivery-canary"
    BOUNDED_SCHEDULED_OPERATION = "bounded-scheduled-operation"
    OPTIONAL_TBR_BRIDGE = "optional-tbr-bridge"


#: The most fixed daily slots one `*_INGEST_POLL_AT` may name (ruling S-1).
MAX_POLL_SLOTS: Final = 24


def parse_poll_at(raw: str) -> tuple[time, ...]:
    """A `*_INGEST_POLL_AT` value as its local slot times (WP-POLLSCHED ruling S-1).

    Comma-separated `HH:MM` (24-hour, two digits each), blanks around an entry
    ignored; empty is none. Raises `ValueError` for an empty or malformed
    entry, more than `MAX_POLL_SLOTS` entries, or entries not distinct and in
    ascending order.
    """
    if not raw.strip():
        return ()
    entries = [entry.strip() for entry in raw.split(",")]
    if len(entries) > MAX_POLL_SLOTS:
        raise ValueError(f"at most {MAX_POLL_SLOTS} slots")
    slots: list[time] = []
    for entry in entries:
        hours, colon, minutes = entry.partition(":")
        if not (
            colon
            and len(hours) == len(minutes) == 2
            and hours.isascii()
            and minutes.isascii()
            and hours.isdigit()
            and minutes.isdigit()
            and int(hours) < 24
            and int(minutes) < 60
        ):
            raise ValueError("each slot is a 24-hour HH:MM time")
        slots.append(time(int(hours), int(minutes)))
    if any(earlier >= later for earlier, later in pairwise(slots)):
        raise ValueError("slots must be distinct and in ascending order")
    return tuple(slots)


class SettingsError(ValueError):
    """Raised by `load_settings` when configuration is missing, unknown, or invalid.

    Constructing `Settings` directly raises Pydantic's `ValidationError` instead,
    because Pydantic wraps whatever a validator raises. `load_settings` is the
    supported entry point and normalises both cases to this type.
    """


def _parse_database_url(url: str) -> URL:
    """Parse the URL once, reject one the engine could not use, and return the parse.

    The parser here is SQLAlchemy's, and that is the whole point. `create_engine`
    parses whatever string it is handed with `make_url`, so a check performed by
    any other parser is a check on a different reading of the same text: the
    scheme, host and database approved here would not have to be the scheme, host
    and database the process then connects to. Two parsers agreeing on ordinary
    input is not the same as there being one answer.

    So there is one parse. The `URL` this returns is the object the caller hands
    to `create_database_engine`, and `create_engine` returns a `URL` unchanged
    rather than parsing it again — which is what leaves no second reading to
    diverge from the first.

    Names the defect, never the URL: a supplied URL may embed a password.
    `ArgumentError` and `ValueError` are both reachable from `make_url` — a
    string it cannot match, and a match whose port is not a number — and the
    second carries the offending text, so neither is allowed to propagate.
    """
    try:
        parsed = make_url(url)
    except (ArgumentError, ValueError) as exc:
        raise SettingsError(
            f"{ENV_PREFIX}DATABASE_URL is not a URL the engine can parse; it "
            f"must use the {DATABASE_URL_SCHEME} scheme and name a host and a database"
        ) from exc
    if parsed.drivername != DATABASE_URL_SCHEME:
        raise SettingsError(f"{ENV_PREFIX}DATABASE_URL must use the {DATABASE_URL_SCHEME} scheme")
    if not parsed.host:
        raise SettingsError(f"{ENV_PREFIX}DATABASE_URL must name a host")
    if not parsed.database:
        raise SettingsError(f"{ENV_PREFIX}DATABASE_URL must name a database")
    return parsed


def _is_https_origin(value: str) -> bool:
    """True when `value` is an HTTPS origin with no extra path, query, or userinfo."""
    parsed = urlsplit(value.strip())
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
        and parsed.username is None
        and parsed.password is None
    )


def _is_http_url(value: str) -> bool:
    """True when `value` is an http(s) URL with a host, any path, no query or userinfo."""
    try:
        parsed = urlsplit(value)
        port_ok = parsed.port is None or parsed.port > 0
    except ValueError:
        return False
    return (
        parsed.scheme in ("http", "https")
        and bool(parsed.hostname)
        and port_ok
        and not parsed.query
        and not parsed.fragment
        and parsed.username is None
        and parsed.password is None
    )


def _is_runtime_base_url(value: str) -> bool:
    """True when `value` is an http(s) base URL: a host, no path, query or userinfo."""
    try:
        parsed = urlsplit(value)
        port_ok = parsed.port is None or parsed.port > 0
    except ValueError:
        return False
    return (
        parsed.scheme in ("http", "https")
        and bool(parsed.hostname)
        and port_ok
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
        and parsed.username is None
        and parsed.password is None
    )


def _is_https_mcp_resource(value: str) -> bool:
    """True when `value` is an HTTPS origin plus the exact `/mcp` resource path."""
    parsed = urlsplit(value.strip())
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.path == "/mcp"
        and not parsed.query
        and not parsed.fragment
        and parsed.username is None
        and parsed.password is None
    )


def _split_allowlist(raw: str) -> tuple[str, ...]:
    """Split a comma- or space-separated allowlist. Empty input is an empty tuple."""
    return tuple(token for token in raw.replace(",", " ").split() if token)


def compact_chatllm_publication(
    *,
    enabled: bool,
    allowlisted_client_ids: frozenset[str],
    authenticated_client_id: str,
) -> bool:
    """Fail-closed compact `/mcp` publication selector.

    True only when the process flag is on, the allowlist is non-empty, and the
    token-derived client identifier is an exact member. Prefix, suffix, and
    substring similarity do not admit a client.
    """
    return (
        enabled
        and bool(allowlisted_client_ids)
        and authenticated_client_id in allowlisted_client_ids
    )


#: PREPLOOP WP4: the most judge calls per hour `prep_extraction` and
#: `prep_grading` may make together (worst case), beside the index step.
PREP_JUDGE_CALLS_PER_HOUR_CAP: Final = 500
#: PREPLOOP WP5: the most embed calls per hour `prep_lessons` may make (its own
#: slice; it makes no judge calls). Worst case in all: judge 500 + index ~240 +
#: lessons 40 (defaults) = 780, under the ~800/h the local model is sized for.
PREP_LESSON_EMBEDS_PER_HOUR_CAP: Final = 60


def _runtime_context(value: int) -> int:
    """The runtime context a vector call asks for: 0 (none sent) or 512..131072."""
    if 0 < value < 512:
        raise ValueError("the runtime context is 0 (none sent) or 512..131072")
    return value


class Settings(StrictModel):
    """Validated process settings.

    The four limit fields resolve `P00-OD-011` as `D-24` decided it: the values
    Phase 01 published as a module constant become configuration defaults, so an
    operator can change a limit without a code change, and the number published
    by `capabilities.get` is the one the enforcing path reads. They are ordinary
    integers with ordinary bounds; the interesting property is not their range
    but that there is exactly one of each.
    """

    environment: Environment = Environment.LOCAL
    log_level: LogLevel = LogLevel.INFO
    #: Which authentication mode the transport composes. Defaults to the
    #: unauthenticated loopback mode this build has always run, because that is
    #: the behaviour every existing deployment has; selecting `entra` is a
    #: deliberate edit and carries the four fields below with it.
    auth_mode: AuthMode = AuthMode.LOCAL_OPERATOR
    #: The four values `entra` mode requires. Each defaults to empty rather than
    #: to a plausible-looking value, so "unset" and "set to something useless"
    #: are the same startup failure rather than two different ones.
    #:
    #: `repr=False` on all four for the reason `database_url` carries it: these
    #: are the live tenant's own identifiers, `SECURITY.md` treats a real tenant
    #: ID as a value that must not be committed or printed, and pytest renders
    #: the `repr` of a failing assertion's operands. None of them is a
    #: credential — a tenant ID, an application ID, an issuer URL and a JWKS URL
    #: are all public knowledge to anyone holding a token — so this closes a
    #: disclosure channel rather than protecting a secret.
    entra_tenant_id: str = Field(default="", repr=False)
    entra_client_id: str = Field(default="", repr=False)
    entra_issuer: str = Field(default="", repr=False)
    entra_jwks_uri: str = Field(default="", repr=False)
    #: Whether the authenticated remote capture ingress serves at all (WP-10).
    #:
    #: **Off by default, and the default is the fail-closed one.** An
    #: unconfigured process — no variable set, a typo in the name, a `.env` that
    #: was not loaded — serves no remote ingress, because `False` is what the
    #: absent value produces. There is no third state and no inference: the
    #: alternative default would mean a deployment acquires a credential-bearing
    #: ingress by forgetting something, which is the direction `AGENTS.md`
    #: section 5 forbids.
    #:
    #: **It is not the only gate, and it is not the one that reaches a network.**
    #: `apps/gateway.py` binds `127.0.0.1` as a constant with no flag (`D-30`),
    #: so turning this on exposes the ingress to the loopback interface and to
    #: nothing else. Publishing it — a TLS-terminating reverse proxy, a tunnel,
    #: a port forward — is an operator act outside this repository and is
    #: reserved to them under `AGENTS.md` section 8.2.
    #: Where the managed-document write plane stores bytes (WP-27).
    #:
    #: **Empty by default, and empty means there is no managed plane.** A process
    #: that has not been told where managed bytes go composes no byte store, so
    #: an unconfigured or mistyped deployment cannot write a managed document at
    #: all — the fail-closed direction, and the same one `remote_ingress_enabled`
    #: takes. There is no default location and no inference: choosing where a
    #: user's documents live is an operator decision, and a default would put one
    #: in the working directory of whichever process started first.
    #:
    #: **Separate from every source root, and separate by construction rather
    #: than by comparison.** A source root is a `knowledge.sources.native_root`
    #: row an operator registered through `apps/cli/sources.py`; this is process
    #: configuration. Two different channels, so there is no single value that
    #: could be read as both. The overlap check is still made, after full path
    #: resolution, when the store is constructed —
    #: `infrastructure.managed_document_stores.filesystem.store` refuses a
    #: managed root that is, contains, or lies inside a configured source root,
    #: including through a symbolic link.
    #:
    #: **It holds no credential, and that is stated rather than left as an
    #: absence.** The managed store in this build is a local filesystem reached
    #: with the process's own identity, so there is nothing to hold; a remote
    #: managed store is an EXT-10 operator-gated seam and would carry its own
    #: `MY_PA_MANAGED_DOCUMENT_*` credential setting rather than reuse any source
    #: one. Adding an unused credential field today would be the speculative
    #: configuration `AGENTS.md` section 2 rules out.
    managed_document_root: str = ""
    #: Where the report content store holds report content above the inline
    #: threshold (Reports Modernization WP05 C3).
    #:
    #: **Empty by default, and empty means there is no report content store.**
    #: An unset or blank value composes none, which is exactly the WP04
    #: behaviour plus inline `gzip+base64`: every report content object is
    #: stored inline, and decoded content above
    #: `report_content_inline_max_bytes` -- or a `gzip+base64` upload whose
    #: gunzipped bytes are above it -- is refused (`invalid_request`,
    #: `content`, `max_bytes`). There is no default location, for the reason
    #: `managed_document_root` has none: choosing where a user's report bytes
    #: live is an operator decision.
    #:
    #: **Validated where the store is built, not here.** The composition root
    #: (`bootstrap.gateway.report_content_store`) hands it to
    #: `infrastructure.report_content_stores.filesystem`, whose constructor
    #: resolves it and refuses to start when it is missing, not a directory,
    #: itself a symbolic link, or the same tree as, inside, or containing a
    #: configured source root or the managed document root.
    #:
    #: **Not a secret, and it holds no credential**: a local filesystem reached
    #: with the process's own identity. Backward compatible: a deployment that
    #: never sets it behaves as before. `ops/runbooks/managed-document-operations.md`
    #: covers the scan, backup and restore (`apps/cli/report_content.py`).
    report_content_root: str = ""
    #: The decoded size up to which report content is stored inline (WP05 C3/C4).
    #:
    #: Default 524,288 bytes (512 KiB, the identity inline maximum), valid
    #: 1..524,288: settings validation refuses anything else, so the threshold
    #: can only lower the inline bound, never raise it. Content above it is
    #: stored in the report content store when one is configured, else refused.
    #: Not a secret. Backward compatible: the default is the WP04 bound.
    report_content_inline_max_bytes: int = Field(default=524288, ge=1, le=524288)
    #: The files workspace root (ADR-019, files-workspace contract section 9),
    #: env `MY_PA_FILES_WORKSPACE_ROOT`: the absolute container path of the one
    #: writable workspace.
    #:
    #: **Empty by default, and empty means the plane is absent**: no store is
    #: composed, no `files.*` name is served, and the ChatLLM `FILES_WORKSPACE`
    #: prerequisite is false. There is no default location, for the reason
    #: `managed_document_root` has none.
    #:
    #: **Validated where the store is built, not here.** The composition root
    #: (`bootstrap.gateway.files_workspace_store`) hands it to
    #: `infrastructure.file_workspace.store`, whose constructor refuses to start
    #: unless it exists, is a directory, is not a symbolic link, and neither is,
    #: contains nor lies inside a configured source, managed-document or report
    #: content root. Not a secret, holds no credential; backward compatible.
    files_workspace_root: str = ""
    #: The workspace's logical alias (contract section 2), env
    #: `MY_PA_FILES_WORKSPACE_ID`, default `mcp`: a lower-case token, the
    #: pattern the persistence rows enforce (`^[a-z][a-z0-9_]{0,63}$`).
    files_workspace_id: str = Field(default="mcp", pattern=r"^[a-z][a-z0-9_]{0,63}$")
    #: Contract section 8: the per-upload ceiling (default 10 GiB) and the
    #: `statvfs` free-space reserve (default 20 GiB). Not secrets.
    files_max_upload_bytes: int = Field(default=10737418240, ge=1)
    files_disk_reserve_bytes: int = Field(default=21474836480, ge=0)
    #: Contract section 17.2: the host suffixes a native file handle's
    #: `download_url` may name, comma-separated, each with a leading `.`
    #: (`MY_PA_FILES_HANDLE_HOST_SUFFIXES`). Empty composes no handle fetcher,
    #: so a handle is refused `file_handle_unsupported`. Not a secret.
    files_handle_host_suffixes: str = Field(
        default=".blob.core.windows.net,.oaiusercontent.com",
        pattern=r"^\s*(?:\.[a-z0-9-]+(?:\.[a-z0-9-]+)+\s*(?:,\s*\.[a-z0-9-]+(?:\.[a-z0-9-]+)+\s*)*)?$",
    )
    #: Contract section 17.6: the OAuth client ids that get a single-use browser
    #: download link, comma-separated. Empty (the default) is the feature off.
    files_browser_download_client_ids: str = ""
    #: Contract section 17.6: a browser link's lifetime, 60..900 s.
    files_browser_download_ttl_seconds: int = Field(default=300, ge=60, le=900)
    #: Contract section 17.2: one handle fetch's whole deadline, 1..60 s.
    files_handle_fetch_deadline_seconds: int = Field(default=25, ge=1, le=60)
    #: Contract section 18.1 (ADR-019 Amendment 2): the explicit workspace list,
    #: env `MY_PA_FILES_WORKSPACES` (`alias=root;mode=...;state=...`, comma
    #: separated). Empty (the default) composes the one `direct` workspace of
    #: `MY_PA_FILES_WORKSPACE_ROOT`/`_ID`; set, that root must be empty. Parsed
    #: by `domain.files.workspaces.parse_workspaces`; paths are validated where
    #: the stores are built. Not a secret.
    files_workspaces: str = ""
    #: Contract section 18.3: a pending change's lifetime, 60..86400 s.
    files_approval_ttl_seconds: int = Field(default=900, ge=60, le=86400)
    #: BWFP WP6: env `MY_PA_FILES_PUBLICATION_ENABLED` composes the five
    #: `files.publication.*` names over the files workspaces, and their worker
    #: plane. Off (the default) they do not exist. Needs a files workspace.
    files_publication_enabled: bool = False
    #: BWFP WP6: env `MY_PA_FILES_PUBLICATION_ADMITTING` lets a new publication
    #: begin. Off (the default), those that exist still go on, settle and can be
    #: read: turning it off is how the feature is stopped without losing work.
    files_publication_admitting: bool = False
    #: BWFP WP6: how often the `publications` worker plane looks for work, 1..300 s.
    files_publication_poll_seconds: int = Field(default=5, ge=1, le=300)
    #: BWFP WP7: env `MY_PA_FILES_PUBLICATION_OBSERVERS`, which OAuth client may
    #: watch what which other publishes, and under which folder
    #: (`workspace=folder;creator=id;observers=id|id`, comma separated). Empty (the
    #: default): only its creator sees a publication. Not a secret.
    files_publication_observers: str = ""
    #: Contract section 18.5: `alias=path` apply mounts, read only by the
    #: operator apply command; never set on a serving process.
    files_apply_roots: str = ""
    #: Optional trusted SDCR placement config outside the mcp workspace,
    #: env MY_PA_FILES_SDCR_POLICY_FILE. Unset preserves pre-cutover behavior.
    #: Invalid configured files fail startup, never silently disable checking.
    files_sdcr_policy_file: str = ""
    #: PREPLOOP WP1: env `MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID`, the files
    #: workspace alias `meetings.transcript.attach` reads published transcripts
    #: from. Empty (the default) is the attach off: it answers `unavailable`,
    #: while `meetings.record.read` still serves notes and stored transcripts.
    #: Set, it must name a configured files workspace or startup fails (fail
    #: closed: a misspelt alias is never a silently disabled feature).
    meeting_transcripts_workspace_id: str = Field(
        default="", pattern=r"^(?:[a-z][a-z0-9_]{0,63})?$"
    )
    #: PREPLOOP WP1: env `MY_PA_MEETING_TRANSCRIPTS_PREFIX`, the folder inside
    #: that workspace an attach's `workspace_path` is relative to. Validated by
    #: the files plane's own path rules (`domain.files.paths.parse_path`):
    #: relative, no `..`, no empty component, no control character, not the root.
    meeting_transcripts_prefix: str = "My PA/Meetings"
    #: The Frontier MCP surface's kill switch (WP-28).
    #:
    #: **The switch is off by default and the surface serves**, which is the
    #: opposite default from `remote_ingress_enabled` and is the right one for a
    #: different reason. The remote ingress reaches a *network*, so an
    #: unconfigured process must not serve it. This surface reaches a **pipe**:
    #: `apps/gateway.py mcp` is a process an operator starts deliberately, on
    #: stdio, with no socket and no credential (`D-26`, `D-30`), so "serving" is
    #: already an act rather than an accident and a second flag to turn it on
    #: would only mean the operator who started it has to say so twice.
    #:
    #: What this is for is the other direction: **withdrawing** the surface from a
    #: client that is already using it, without stopping the gateway, changing a
    #: source root or touching the database. Engaging it makes `tools/list`
    #: publish nothing *and* `tools/call` refuse — a switch that only hid the
    #: tools would leave every name a client already knows reachable, and a client
    #: that has spoken to this server before knows all of them.
    #:
    #: **A malformed value fails closed by refusing to start.** `_coerce` accepts
    #: only the boolean spellings and raises `SettingsError` for anything else, so
    #: `MY_PA_MCP_SURFACE_DISABLED=maybe` is a process that does not run rather
    #: than a switch silently read as `False`.
    mcp_surface_disabled: bool = False
    remote_mcp_enabled: bool = False
    remote_writes_enabled: bool = False
    # Default off; mappings cannot override durable OAuth or capability grants.
    mcp_database_profiles_enabled: bool = False
    mcp_database_witness_enabled: bool = False
    mcp_database_ro_client_ids: str = Field(default="", repr=False)
    mcp_database_rw_client_ids: str = Field(default="", repr=False)
    mcp_database_ro_password_file: str = Field(default="", repr=False)
    mcp_database_rw_password_file: str = Field(default="", repr=False)
    mcp_database_expected_cluster_id: str = ""
    #: Record lineage S3.1 (S3.1 contract section 7.11): env
    #: `MY_PA_MCP_DATABASE_PROFILE_OPT_INS`, comma- or space-separated names
    #: from the 2 closed opt-in sets that the restricted profiles' ceilings
    #: also admit. **Default empty**, and fails closed: a name outside those
    #: sets, or any name while `MY_PA_MCP_DATABASE_PROFILES_ENABLED` is off, is
    #: a `SettingsError`. It never issues a grant.
    mcp_database_profile_opt_ins: str = ""
    #: Record every remote `/mcp` HTTP exchange, bodies included, in
    #: `observability.mcp_interactions` (`adapters.mcp_interaction_capture`).
    #:
    #: **Off by default**, because `AGENTS.md` section 5 makes "logs exclude
    #: message bodies by default" the rule and full-body capture is an
    #: operator-accepted exception to it, not a property of an unconfigured
    #: process. Turning it on is an explicit operator act; bodies are redacted
    #: and capped before they are written, and the rows expire after 14 days.
    #: Off, `apps/gateway.py mcp-remote` does not wrap the app at all: no
    #: middleware, no writer thread, no extra engine. It has no effect on any
    #: other surface, and an unparseable value refuses to start like every
    #: other boolean here.
    mcp_interaction_log_enabled: bool = False
    #: Compact ChatLLM publication profile on the existing `/mcp` resource.
    #: **Off by default.** True does not change OAuth audience, protected-resource
    #: metadata, grants, or which Principal is acting. It only allows the
    #: authenticated OAuth client IDs in
    #: `mcp_chatllm_gateway_oauth_client_ids` to see the façade tools instead of
    #: the canonical per-capability catalog. An empty allowlist never selects
    #: compact mode, even when this flag is true.
    mcp_chatllm_gateway_enabled: bool = False
    mcp_chatllm_gateway_oauth_client_ids: str = ""
    #: Exact token-derived clients allowed the compact operator publication ceiling.
    #: Empty defaults closed; grants and every application gate remain mandatory.
    mcp_chatllm_operator_oauth_client_ids: str = ""
    #: Process-local gates for GoodNotes Durable Note Ingestion rollout (WP-15).
    #: All default off. True does not ingest, write canonical notes, deliver,
    #: call Abacus, mutate NAS, or change the existing TBR Task.
    #: `bootstrap.goodnotes_rollout` reads the six booleans and the ordered
    #: stage; `bootstrap.goodnotes_durable_note` still reads the intelligence
    #: gate and composes the orchestrator against the resolved stage.
    #: `bootstrap.goodnotes` (bounded OCR/review) and `bootstrap.goodnotes_tbr`
    #: (GN-09 contract) do not. Semantic Agent work dispatch reuses the
    #: existing intelligence gate. The stage defaults to observe-only; unknown
    #: values fail closed. Selecting the TBR bridge stage remains unauthorized.
    goodnotes_durable_note_ingestion_enabled: bool = False
    goodnotes_durable_note_intelligence_enabled: bool = False
    goodnotes_canonical_semantic_writes_enabled: bool = False
    goodnotes_user_facing_summary_delivery_enabled: bool = False
    goodnotes_tbr_bridge_enabled: bool = False
    #: Process-local gate for the relationship-intelligence entity plane
    #: (WP-RI-05, widened through Phase A). Default off. True composes all
    #: fifty-five `entities.` names over the acting Principal's own entities
    #: and publishes the seventeen that read; the thirty-eight that write need the switch
    #: below as well, so this flag on its own serves a read-only plane. It
    #: enables no source traversal, because none exists. Off by default because
    #: the remote MCP profile is derived from the capability set with no
    #: per-capability exclusion list, so "available" and "remotely reachable"
    #: are one decision and this is where it is made.
    #:
    #: **The sentence this comment used to carry — "it enables no write, no
    #: observation" — described the plane before Phase A** and is corrected
    #: rather than left standing: turning this on now composes a write half,
    #: which is exactly why that half has a switch of its own.
    relationship_intelligence_enabled: bool = False
    #: Process-local gate for the entity plane's *write* half. Default off, and
    #: it requires `relationship_intelligence_enabled` as well: a process that
    #: set this while the plane itself was off would be asking to serve writes
    #: over records it does not serve reads of, so `_check` ends the process
    #: rather than resolving the contradiction one way or the other.
    #:
    #: A switch of its own rather than a reuse of the plane flag, on the argument
    #: `relationship_memory_enabled` makes beside it: the two admit different
    #: things. The plane flag publishes seventeen reads over the acting Principal's own
    #: entities. This one is a prerequisite for all thirty-eight writes that decide
    #: who a person is, which external addresses resolve to them, who they report
    #: to, what a source said about them, or stage and apply Phase B governance.
    #: The merge and split preview/apply pairs additionally require the
    #: identity-correction switch; remotely they also require the exact server-resolved
    #: `remote.operator` durable capability set. An operator who wants entity
    #: reads should not have to accept identity authoring to get them.
    #:
    #: **Off is fail-closed on every transport, not only where a tool list is
    #: published.** `ApplicationService.available_capabilities` subtracts
    #: `_ENTITY_WRITE_CAPABILITIES`, which is what `capabilities.get` and the
    #: MCP tool list read — and each write handler asks again through the same execution floor
    #: `_entity_plane()` uses, because the HTTP transport routes by path segment
    #: straight into `_HANDLERS` and consults neither.
    relationship_intelligence_writes_enabled: bool = False
    #: Process-local gate for the Relationship Memory plane. Default off, and it
    #: requires `relationship_intelligence_enabled` as well: a memory binds a
    #: generalized Entity as its subject and the repository proves ownership of
    #: that subject by reading the entity tables, so serving memories without the
    #: plane that owns their subjects would be serving writes it cannot validate.
    #:
    #: A switch of its own rather than a reuse of the entity flag, because the
    #: two admit different things. The entity flag publishes seventeen *read*
    #: capabilities over identity. This one publishes four reads and five
    #: **writes** over the most private records this product holds, and the
    #: remote MCP profile is derived from the capability set with no
    #: per-capability exclusion list — so "available" and "remotely reachable"
    #: are one decision, and an operator who wants entity reads should not have
    #: to accept memory authoring to get them.
    relationship_memory_enabled: bool = False
    #: Process-local gate for the Knowledge Assertion plane (KLP-WP-03). Default
    #: off, and it requires `relationship_intelligence_enabled`: an assertion's
    #: subject may be an Entity, and the plane proves ownership of that subject by
    #: reading the entity tables, so serving it without the plane that owns those
    #: subjects would be serving writes it cannot validate. Off withholds all six
    #: `knowledge.assertions.*` names from `capabilities.get`, the MCP tool list
    #: and the ChatLLM profile, and removes the `knowledge_assertion` family from
    #: `record_events.list` (KLP-AC-083, KLP-AC-141). **Turning it on is a Record
    #: Event cursor-reset condition**: the visible family set is in every cursor
    #: binding, so a consumer's prior cursor answers `conflict(cursor)` and the
    #: consumer re-bootstraps (`ops/runbooks/gateway-operations.md`).
    knowledge_assertions_enabled: bool = False
    #: Record lineage S1 admission switch (ADR-015; S1 contract section 7.5).
    #: Default off. Off withholds every S1 lineage capability from
    #: `capabilities.get`, readiness, the MCP tool list and the ChatLLM profile,
    #: and each S1 handler answers `unsupported` before authority or reservation.
    #: No dependency on another switch; turning it on or off changes no row --
    #: the S1 schema is present and dormant either way. The refusal of an Issue
    #: `situation_id` by the Work and Memory writers holds whatever it says.
    lineage_enabled: bool = False
    #: Record lineage S3 backfill sub-switch (S3 contract section 7.7, R3-F12),
    #: env `MY_PA_LINEAGE_BACKFILL_ENABLED`. Default off, and it widens nothing
    #: alone: the two operator-only backfill capabilities (`records.backfill.plan`
    #: and `records.backfill.report`) are served only while this and
    #: `lineage_enabled` are both on, so enabling lineage never enables a
    #: backfill. Enabling it, or running the dry run against any real database,
    #: is an operator gate (S3 contract section 13).
    lineage_backfill_enabled: bool = False
    #: Record lineage S4 Program-reporting sub-switch (S4 contract section 7.6),
    #: env `MY_PA_PROGRAM_REPORTING_ENABLED`. Default off, and it widens nothing
    #: alone: the 7 S4 capabilities (`programs.members.resolve`,
    #: `programs.overview`, the 4 `commitments.v2.*` reads and
    #: `reports.manifest`) are served only while this and `lineage_enabled` are
    #: both on. On, the gateway also builds the third, 5-connection Program read
    #: pool (`bootstrap/gateway.py`). Report manifests are written for every new
    #: artifact whatever it says (S4 D-21). Enabling it anywhere but a test is an
    #: operator gate (S4 contract section 13).
    program_reporting_enabled: bool = False
    #: CPM Workbench S5b-2 admission switch (worker contract section 3.1), env
    #: `MY_PA_SCHEDULE_ENABLED`. Default off. Off withholds the 7 Schedule
    #: capabilities from `capabilities.get`, readiness, the MCP tool list, the
    #: remote profile and the ChatLLM composition, each Schedule handler answers
    #: `unsupported`, the gateway composes no Schedule unit of work, and
    #: `apps/worker.py` refuses the `schedule` plane. No dependency on another
    #: switch; turning it on or off changes no row. Enabling it anywhere but a
    #: test, or running a schedule worker, is an operator gate (contract 8.3).
    schedule_enabled: bool = False
    #: Schedule Scenarios S6-3 plane switch (schedule-scenarios contract section
    #: 15.8), env `MY_PA_SCHEDULE_SCENARIOS_ENABLED`. Default off, and it widens
    #: nothing alone: the plane is effective only while this and
    #: `schedule_enabled` are both on (and the composition is unrestricted). Off
    #: withholds the 26 plane capabilities from `capabilities.get`, readiness,
    #: the MCP tool list, the remote profile and the ChatLLM composition, each
    #: plane handler answers `unsupported`, the import refuses `series_auto` and
    #: role `baseline`, the gateway composes no plane unit of work, and the
    #: schedule worker's series-match hook admits nothing. Turning it on or off
    #: changes no row. Enabling it anywhere but a test is an operator gate
    #: (contract section 15.17).
    schedule_scenarios_enabled: bool = False
    #: P6 XER import switch (schedule XER import contract section 10.2, S7-3),
    #: env `MY_PA_SCHEDULE_P6_ENABLED`. Default off, and it widens nothing alone:
    #: effective only while this and `schedule_enabled` are both on (and the
    #: composition is unrestricted). Off, the P6 admission (`import_p6`) answers
    #: `unsupported` before reading anything, and the `schedule` worker fails a
    #: `p6_*` publication's job closed as a transient `unavailable` without
    #: parsing. Turning it on or off changes no row. Enabling it anywhere but a
    #: test is an operator gate (contract section 15).
    schedule_p6_enabled: bool = False
    #: P6 XER import S7-4a (schedule XER import contract section 7.7), env
    #: `MY_PA_SCHEDULE_P6_SNAPSHOT_QUOTA_BYTES`: the retained snapshot bytes one
    #: Principal may hold. An import whose new snapshot would pass it answers
    #: `rate_limited(storage_quota)` and writes nothing; bytes already held (the
    #: per-Principal SHA-256 deduplication) never count twice. The default is
    #: the 8 GiB placeholder kept by operator decision 2026-11-23;
    #: operator-adjustable, 1 byte to 1 TiB.
    schedule_p6_snapshot_quota_bytes: int = Field(
        default=8 * 1024 * 1024 * 1024, ge=1, le=1024 * 1024 * 1024 * 1024
    )
    #: Daily cycle scheduler switch (ADR-010 amendment of 2026-11-20), env
    #: `MY_PA_CYCLE_SCHEDULER_ENABLED`. Default off. Off, `apps/worker.py`
    #: refuses the `cycles` plane (exit 2, before an engine is built). It
    #: withholds no capability and changes no row; `reports.begin_cycle` stays
    #: served either way. Enabling it outside a test is an operator decision.
    cycle_scheduler_enabled: bool = False
    #: The scheduler's IANA zone, env `MY_PA_CYCLE_SCHEDULER_TIMEZONE`. The run
    #: is due at local midnight in it. Validated by `zoneinfo` at load.
    cycle_scheduler_timezone: str = "America/New_York"
    #: Communications ingestion poll switch (communications contract section
    #: 19, WP3a Manager ruling M2), env `MY_PA_COMMUNICATIONS_INGEST_ENABLED`.
    #: Default off. On, the `cycles` plane runs the ingestion poll step over
    #: every enabled `ingest_sources` row besides (or instead of) the daily
    #: cycle; with this and `cycle_scheduler_enabled` both off the plane exits
    #: 2. It withholds no capability and changes no row by being set.
    communications_ingest_enabled: bool = False
    #: The constraint signals sweep switch (WP-CSIG), env
    #: `MY_PA_CONSTRAINT_SIGNALS_ENABLED`. Default off. On, the communications
    #: poll step runs one bounded sweep after each poll that flags new mail and
    #: meeting notes for open Constraints (`application.constraint_signals`). It
    #: needs `communications_ingest_enabled`, withholds no capability, writes
    #: only `constraint_signals` and `constraint_signal_scans`, and changes no
    #: Constraint. Turning it off stops the flagging and nothing else.
    constraint_signals_enabled: bool = False
    #: The local-model switch (WP-LMR-1), env `MY_PA_LOCAL_MODEL_ENABLED`. Default
    #: off. On, the `cycles` plane runs its own index step (`vector_index`, under
    #: its own lock) every `MY_PA_LOCAL_MODEL_INDEX_INTERVAL_SECONDS`: one bounded
    #: pass that keeps `embedding_chunks` current from the owner's local model at
    #: `MY_PA_LOCAL_MODEL_URL` (normally the owner's Mac over the tailnet). A model
    #: that is asleep or unreachable is a counted skip, never a failed step. It
    #: withholds no capability, writes only `embedding_chunks`, and with it off
    #: nothing calls the model. Any one of the cycles switches starts the plane.
    local_model_enabled: bool = False
    #: The local model runtime's base URL, env `MY_PA_LOCAL_MODEL_URL`, e.g.
    #: `http://<mac-tailnet-address>:11434`. `http` or `https`, a host, no path,
    #: query or credentials. Required when `local_model_enabled` is on.
    local_model_url: str = Field(default="", repr=False)
    #: The token context every embedding call asks for, env
    #: `MY_PA_LOCAL_MODEL_EMBED_NUM_CTX` (WP-PDI-20e corrective 2), 512..131072,
    #: default 8192: a dense 2000-character chunk is never cut by the runtime's
    #: smaller default context. Every embedding caller of the model sends the
    #: same value (a different one per caller would reload the runner); 0 sends
    #: none, the payload as it was before (corrective 3).
    local_model_embed_num_ctx: Annotated[int, AfterValidator(_runtime_context)] = Field(
        default=8192, ge=0, le=131_072
    )
    #: How long the runtime keeps a model loaded after a sweep's last call, env
    #: `MY_PA_LOCAL_MODEL_KEEP_ALIVE_SECONDS`, 0..3600, default 60 (owner,
    #: 2026-12-21: free the Mac's memory soon after a pass instead of holding a
    #: ~12 GB judge model for the runtime's 5-minute default). Sent on every sweep
    #: embed and judge call; interactive queries keep the runtime default. 0 sends
    #: none, the payload as it was before.
    local_model_keep_alive_seconds: int = Field(default=60, ge=0, le=3600)
    #: The Mac's model-capacity endpoint, env `MY_PA_LOCAL_MODEL_CAPACITY_URL`
    #: (owner, 2026-12-21), e.g. `http://<mac-tailnet-address>:11435/capacity`.
    #: Empty (default): not consulted. Set: every sweep's availability probe asks
    #: it first, and only `{"ok": true}` lets the pass call the model; busy,
    #: unreachable or malformed means the pass is skipped with its work kept.
    local_model_capacity_url: str = Field(default="", repr=False)
    #: The vector model's name in the runtime, env `MY_PA_LOCAL_MODEL_EMBED_MODEL`.
    #: Stored on every indexed chunk; changing it indexes everything again under
    #: the new name, and every pass deletes the rows of any other name (`nearest`
    #: reads only the configured model's rows, so they would be dead weight).
    local_model_embed_model: str = Field(
        default="qwen3-embedding:0.6b", pattern=r"^[A-Za-z0-9._:/-]{1,128}$"
    )
    #: The judgement model's name in the runtime, env `MY_PA_LOCAL_MODEL_JUDGE_MODEL`,
    #: default `gpt-oss:20b` (the comparison run's choice). Called by the semantic
    #: constraint signals pass (WP-LMR-3), which stores it on every signal it writes.
    local_model_judge_model: str = Field(
        default="gpt-oss:20b", pattern=r"^[A-Za-z0-9._:/-]{1,128}$"
    )
    #: The judgement's reasoning level, env `MY_PA_LOCAL_MODEL_JUDGE_THINK`: `low`
    #: (default), `medium` or `high` are sent as the runtime's `think` level (a
    #: reasoning model such as gpt-oss takes a level); `off` sends `false`, for
    #: models that accept only a boolean. Only the answer is read, never the reasoning.
    local_model_judge_think: Literal["off", "low", "medium", "high"] = "low"
    #: One model call's timeout in seconds, env `MY_PA_LOCAL_MODEL_TIMEOUT_S`,
    #: 1..600, default 60. The availability probe never waits more than 3 s.
    local_model_timeout_s: int = Field(default=60, ge=1, le=600)
    #: WP-LMR-2: the deadline for embedding one `knowledge.semantic_search` query,
    #: env `MY_PA_LOCAL_MODEL_QUERY_TIMEOUT_S`, 1..20, default 10. Capped well
    #: below the remote MCP call deadline (30 s), so a sleeping Mac or a cold
    #: model load answers `unavailable` instead of running the call out.
    local_model_query_timeout_s: int = Field(default=10, ge=1, le=20)
    #: The index step's interval in seconds, env
    #: `MY_PA_LOCAL_MODEL_INDEX_INTERVAL_SECONDS`, 60..86,400, default 900.
    local_model_index_interval_seconds: int = Field(default=900, ge=60, le=86_400)
    #: The most sources one index pass indexes, env
    #: `MY_PA_LOCAL_MODEL_INDEX_MAX_ITEMS`, 1..100,000, default 2,000.
    local_model_index_max_items: int = Field(default=2000, ge=1, le=100_000)
    #: The longest one index pass runs, in seconds, env
    #: `MY_PA_LOCAL_MODEL_INDEX_MAX_SECONDS`, 10..3,600, default 120, so a backfill
    #: never holds the cycles plane's other steps for long.
    local_model_index_max_seconds: int = Field(default=120, ge=10, le=3600)
    #: Index capture records and knowledge assertions, env
    #: `MY_PA_LOCAL_MODEL_INDEX_CAPTURES`, default off. OWNER-GATED: capture versions
    #: carry `processing_policy=local_only` ("no model call") under open decision
    #: P00-OD-006; the owner ruled on 2026-12-05 that their Mac over the tailnet is
    #: local, and production sets this true. Off, the sweep neither reads nor embeds
    #: them and deletes any rows it holds for them.
    local_model_index_captures: bool = False
    #: WP-LMR-3: the semantic constraint signals switch, env
    #: `MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_ENABLED`. Default off; requires
    #: `local_model_enabled`. On, the `vector_index` step follows each index pass
    #: with one bounded semantic pass (`application.constraint_semantic_signals`):
    #: mail linked to Projects with open Constraints (by its conversation or its
    #: participants) is shown, with the five nearest open Constraints across those
    #: Projects, to the judge model, and what it names is flagged
    #: as a `semantic` signal for the same review as the title rules' signals. It
    #: writes only `constraint_signals` and `constraint_semantic_scans`, withholds
    #: no capability and changes no Constraint.
    constraint_semantic_signals_enabled: bool = False
    #: The most messages one semantic pass judges, env
    #: `MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_MAX_MESSAGES`, 1..1,000, default 60.
    constraint_semantic_signals_max_messages: int = Field(default=60, ge=1, le=1000)
    #: The longest one semantic pass runs, in seconds, env
    #: `MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_MAX_SECONDS`, 10..3,600, default 240.
    constraint_semantic_signals_max_seconds: int = Field(default=240, ge=10, le=3600)
    #: The most candidate Projects a message linked only by its participants may
    #: have and still be judged, env `MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_MAX_PROJECTS`,
    #: 1..100, default 8. Participants are often on many Projects; above the cap the
    #: message is skipped (`too_many_projects`). A conversation link lifts the cap.
    constraint_semantic_signals_max_projects: int = Field(default=8, ge=1, le=100)
    #: The least cosine the nearest shown Constraint of a message linked only by its
    #: participants needs before the judge is asked, env
    #: `MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_MIN_SCORE`, 0..1, default 0.30. Below it the
    #: message is skipped (`no_close_constraint`), saving the Mac a judgement; a
    #: conversation link lifts it. On the 2026-12-05 eval set every pair the judge
    #: kept scored at least 0.435, so 0.30 skips nothing and 0.40 is the measured
    #: ceiling that loses no judged-relevant pair (ops runbook local-model-index §8).
    constraint_semantic_signals_min_score: float = Field(default=0.30, ge=0.0, le=1.0)
    #: PREPLOOP WP2: which prep platform each remote OAuth client is, env
    #: `MY_PA_PREP_CLIENT_PLATFORMS`: comma-separated `platform=oauth_client_id`
    #: (`chatllm`, `chatgpt`, `grok`, `claude`). `prep.run.submit` derives a run's
    #: platform from the authenticated client through this, never from the
    #: payload; an unlisted remote client is `other`, a local caller `local`.
    prep_client_platforms: str = ""
    #: PREPLOOP WP3: the prep extraction step, env `MY_PA_PREP_EXTRACTION_ENABLED`.
    #: Default off. On (with `local_model_enabled`), the `cycles` plane runs
    #: `prep_extraction` every `MY_PA_PREP_EXTRACTION_INTERVAL_SECONDS`: one
    #: bounded pass that asks the local judge (`MY_PA_LOCAL_MODEL_JUDGE_MODEL`,
    #: task `prep_series_extract`) for the open action items, unresolved topics
    #: and pending decisions of the prior occurrences of upcoming Meetings, and
    #: caches each answer in `prep_extractions`. It withholds no capability and
    #: writes only that ledger; `prep.plan.read` never waits for it.
    prep_extraction_enabled: bool = False
    #: The extraction step's interval, env `MY_PA_PREP_EXTRACTION_INTERVAL_SECONDS`,
    #: 60..86,400, default 900.
    prep_extraction_interval_seconds: int = Field(default=900, ge=60, le=86_400)
    #: How far ahead the step looks for upcoming Meetings, in days, env
    #: `MY_PA_PREP_EXTRACTION_HORIZON_DAYS`, 1..30, default 7.
    prep_extraction_horizon_days: int = Field(default=7, ge=1, le=30)
    #: The most judge calls one pass makes inside the off-hours window, env
    #: `MY_PA_PREP_EXTRACTION_MAX_CALLS`, 1..2,000, default 80 (320/h at the
    #: default interval; PREPLOOP WP4 lowered it from 120 so extraction plus
    #: grading stay within 500/h, beside the index step's ~240/h: under ~800/h).
    #: Keep it at least 80 (`MAX_JUDGE_CHUNKS`), or the longest records wait.
    prep_extraction_max_calls: int = Field(default=80, ge=1, le=2000)
    #: The most judge calls one pass makes outside the window, only for Meetings
    #: starting within 24 hours, env `MY_PA_PREP_EXTRACTION_DAYTIME_MAX_CALLS`,
    #: 0..500, default 20 (0: none by day).
    prep_extraction_daytime_max_calls: int = Field(default=20, ge=0, le=500)
    #: The longest one pass runs, in seconds, env
    #: `MY_PA_PREP_EXTRACTION_MAX_SECONDS`, 10..3,600, default 600.
    prep_extraction_max_seconds: int = Field(default=600, ge=10, le=3600)
    #: Counted failures before the step gives up on a record under its ledger key
    #: (a per-call failure while the model is available, the record alone
    #: outlasting the pass, or every chunk unusable; a sleeping model is never
    #: counted), env `MY_PA_PREP_EXTRACTION_MAX_ATTEMPTS`, 1..20, default 3.
    prep_extraction_max_attempts: int = Field(default=3, ge=1, le=20)
    #: Hours a `gave_up` extraction stands before the step clears it and tries the
    #: record afresh, attempts reset (a fixed judge model recovers on its own), env
    #: `MY_PA_PREP_EXTRACTION_GAVE_UP_RETRY_HOURS`, 1..720, default 24.
    prep_extraction_gave_up_retry_hours: int = Field(default=24, ge=1, le=720)
    #: The off-hours window, env `MY_PA_PREP_EXTRACTION_WINDOW`, `HH:MM-HH:MM`
    #: (may wrap midnight), default `20:00-06:00`.
    prep_extraction_window: str = "20:00-06:00"
    #: The window's zone, env `MY_PA_PREP_EXTRACTION_TIMEZONE`, an IANA zone,
    #: default `America/New_York`.
    prep_extraction_timezone: str = "America/New_York"
    #: PREPLOOP WP4: the local-judge grading step, env `MY_PA_PREP_GRADING_ENABLED`.
    #: Default off. On (with `local_model_enabled`), the `cycles` plane runs
    #: `prep_grading` every `MY_PA_PREP_GRADING_INTERVAL_SECONDS`: one bounded pass
    #: that grades record-ready, gradable prep runs against their transcripts
    #: (task `prep_grade_judge`, prompt `prep-grade-v3`) and stores my-pa's grade
    #: in `prep_grades`. It shares the off-hours window and zone of
    #: `prep_extraction` (`MY_PA_PREP_EXTRACTION_WINDOW`, `..._TIMEZONE`).
    prep_grading_enabled: bool = False
    #: The grading step's interval, env `MY_PA_PREP_GRADING_INTERVAL_SECONDS`,
    #: 60..86,400, default 1,800.
    prep_grading_interval_seconds: int = Field(default=1800, ge=60, le=86_400)
    #: The most judge calls one grading pass makes inside the off-hours window,
    #: env `MY_PA_PREP_GRADING_MAX_CALLS`, 1..2,000, default 90 (180/h at the
    #: default interval). With grading on, Settings refuse an extraction-plus-
    #: grading worst case above `PREP_JUDGE_CALLS_PER_HOUR_CAP` (500), and a value
    #: below `MAX_GRADE_CHUNKS` (60, the longest single-group run's calls).
    prep_grading_max_calls: int = Field(default=90, ge=1, le=2000)
    #: The most judge calls one grading pass makes outside the window, env
    #: `MY_PA_PREP_GRADING_DAYTIME_MAX_CALLS`, 0..500, default 0 (none by day).
    prep_grading_daytime_max_calls: int = Field(default=0, ge=0, le=500)
    #: The longest one grading pass runs, in seconds, env
    #: `MY_PA_PREP_GRADING_MAX_SECONDS`, 10..3,600, default 900.
    prep_grading_max_seconds: int = Field(default=900, ge=10, le=3600)
    #: Counted failures (every judgement unusable, or the run alone outlasting a
    #: pass) before the step gives up on a run under its ledger key, env
    #: `MY_PA_PREP_GRADING_MAX_ATTEMPTS`, 1..20, default 3.
    prep_grading_max_attempts: int = Field(default=3, ge=1, le=20)
    #: Hours after a run's first grade when its grades unseal with one grade
    #: and the run closes to further grades, env
    #: `MY_PA_PREP_REVIEW_DEADLINE_HOURS`, 1..720, default 72.
    prep_review_deadline_hours: int = Field(default=72, ge=1, le=720)
    #: A reviewer lease's lifetime, env `MY_PA_PREP_REVIEW_LEASE_MINUTES`,
    #: 5..240, default 45.
    prep_review_lease_minutes: int = Field(default=45, ge=5, le=240)
    #: Reviewer platforms that may also review a run they prepared themselves
    #: (the owner's 2026-12-16 relaxation of Q-2), env
    #: `MY_PA_PREP_REVIEW_SELF_PLATFORMS`, comma-separated, default empty (Q-2 for all).
    prep_review_self_platforms: str = ""
    #: PREPLOOP WP5: the `prep_lessons` step, env `MY_PA_PREP_LESSONS_ENABLED`.
    #: Default off. On, the `cycles` plane runs it every
    #: `MY_PA_PREP_LESSONS_INTERVAL_SECONDS`: gap search of settled runs (one
    #: embed of each subject, within the shared off-hours window), then lesson
    #: derivation, promotion, expiry, the cap and auto-revert. Lessons are only
    #: listed (`lessons_shadow`) unless `MY_PA_PREP_LESSONS_APPLY` is on too.
    prep_lessons_enabled: bool = False
    #: WP6: apply the active lessons to `prep.plan.read`, env
    #: `MY_PA_PREP_LESSONS_APPLY`. Default off: the plan is the WP5 plan exactly.
    prep_lessons_apply: bool = False
    #: WP-CITE: what a bare my-pa record id in a connected client's submitted
    #: user-facing content does, env `MY_PA_CITATION_ENFORCEMENT`: `refuse`
    #: (nothing written; an `invalid_request` problem naming `bare_record_id`
    #: lists the ids and their citations), `warn` (written, with a
    #: `citation_warning`) or `off`. Default `warn`; the operator moves it to
    #: `refuse` after a clean week.
    citation_enforcement: CitationEnforcement = CitationEnforcement.WARN
    #: Seconds between passes, env `MY_PA_PREP_LESSONS_INTERVAL_SECONDS`,
    #: 60..86,400, default 1,800.
    prep_lessons_interval_seconds: int = Field(default=1800, ge=60, le=86_400)
    #: Subject embeds one off-hours pass may make, env
    #: `MY_PA_PREP_LESSONS_MAX_EMBEDS`, 1..200, default 20 (at least the 20
    #: subjects of the largest run when the step is on).
    prep_lessons_max_embeds: int = Field(default=20, ge=1, le=200)
    #: By day, env `MY_PA_PREP_LESSONS_DAYTIME_MAX_EMBEDS`, 0..200, default 0.
    prep_lessons_daytime_max_embeds: int = Field(default=0, ge=0, le=200)
    #: The longest one pass runs, env `MY_PA_PREP_LESSONS_MAX_SECONDS`,
    #: 10..3,600, default 300 (above `MY_PA_LOCAL_MODEL_TIMEOUT_S`).
    prep_lessons_max_seconds: int = Field(default=300, ge=10, le=3600)
    #: Days a lesson lives without reconfirmation, env
    #: `MY_PA_PREP_LESSON_TTL_DAYS`, 1..730, default 90 (reset when a new
    #: Meeting confirms it).
    prep_lesson_ttl_days: int = Field(default=90, ge=1, le=730)
    #: Live lessons per scope, env `MY_PA_PREP_LESSON_CAP_PER_SCOPE`, 1..100,
    #: default 12; overflow drops the weakest (AC5.4).
    prep_lesson_cap_per_scope: int = Field(default=12, ge=1, le=100)
    #: WP6 auto-revert (AC6.3): settled applied runs before an active lesson is
    #: judged, env `MY_PA_PREP_LESSON_REVERT_MIN_RUNS`, 1..50, default 3.
    prep_lesson_revert_min_runs: int = Field(default=3, ge=1, le=50)
    #: The drop in mean precision or recall that reverts it, env
    #: `MY_PA_PREP_LESSON_REVERT_METRIC_DROP`, 0.01..1.0, default 0.15.
    prep_lesson_revert_metric_drop: float = Field(default=0.15, ge=0.01, le=1.0)
    #: The drop in mean usefulness (1..5) that reverts it, env
    #: `MY_PA_PREP_LESSON_REVERT_USEFUL_DROP`, 0.1..4.0, default 1.0.
    prep_lesson_revert_useful_drop: float = Field(default=1.0, ge=0.1, le=4.0)
    #: WP-RMNB N6: the meeting notebook step, env `MY_PA_MEETING_NOTEBOOKS_ENABLED`.
    #: Default off. On, the `cycles` plane runs the step every tick: it builds a
    #: notebook for each Meeting starting within the lead time that has an
    #: attendee other than the owner, copies it to the files workspace and
    #: uploads it to the reMarkable cloud through rmapi. It withholds no
    #: capability and writes only `meeting_notebook_deliveries` and the NAS copy.
    meeting_notebooks_enabled: bool = False
    #: `MY_PA_MEETING_NOTEBOOKS_LEAD_MINUTES`: how long before the start a
    #: Meeting is due (spec section 1.1: about 60 minutes).
    meeting_notebooks_lead_minutes: int = Field(default=60, ge=5, le=240)
    #: `MY_PA_MEETING_NOTEBOOKS_REMOTE_FOLDER`: the cloud folder of the regular notebooks.
    meeting_notebooks_remote_folder: str = "/TBR/TBR Meetings"
    #: `MY_PA_MEETING_NOTEBOOKS_STANDUP_FOLDER`: retired, no longer used (MPI-DDEP R02:
    #: a standup gets the ordinary notebook). Still accepted, so a deployed overlay loads.
    meeting_notebooks_standup_folder: str = "/TBR/TBR Standup"
    #: `MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID`: the MeetingSeries (`mser_...`)
    #: of the standup, whose notebooks `meeting_notebooks_keep_standup` keeps. The
    #: standup signals also use it when `MY_PA_STANDUP_SIGNALS_SERIES_ID` is empty.
    meeting_notebooks_standup_series_id: str = Field(
        default="", pattern=r"^(?:mser_[A-Za-z0-9]{8,64})?$"
    )
    #: `MY_PA_MEETING_NOTEBOOKS_KEEP_STANDUP`: a standup's notebook, once delivered or
    #: possibly delivered, is never replaced and never gets a second one, whatever
    #: changes (owner decision 2026-12-27). Default on; it needs the series above, and
    #: without it no Meeting is a standup. Off: a standup is handled like any Meeting.
    meeting_notebooks_keep_standup: bool = True
    #: `MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG`: the absolute path of the rmapi
    #: credential file (a secret's location, not a secret; the file is 0600 and
    #: rmapi rewrites it). Required when the step is on.
    meeting_notebooks_rmapi_config: str = ""
    #: `MY_PA_MEETING_NOTEBOOKS_WORKSPACE_ID`: the files workspace the NAS copy
    #: is written to. Must name a
    #: configured files workspace when the step is on.
    meeting_notebooks_workspace_id: str = Field(default="mcp", pattern=r"^[a-z][a-z0-9_]{0,63}$")
    #: `MY_PA_MEETING_NOTEBOOKS_FONT_DIR`: a directory holding `DejaVuSans.ttf` and
    #: `DejaVuSans-Bold.ttf`. Empty: the image's `/usr/share/fonts/truetype/dejavu`
    #: and the other standard places.
    meeting_notebooks_font_dir: str = ""
    #: WP-RMNB review round 1 (finding 3): the wall-clock budget of one notebook tick, in
    #: seconds; once spent, the remaining due Meetings wait for the next tick.
    meeting_notebooks_tick_budget_s: int = Field(default=90, ge=10, le=600)
    #: The hard timeout of one rmapi call, in seconds.
    meeting_notebooks_rmapi_timeout_s: int = Field(default=45, ge=5, le=300)
    #: Finding 4: no replace of a delivered notebook this close to the start, in minutes
    #: (a first delivery is still made up to the start).
    meeting_notebooks_replace_cutoff_minutes: int = Field(default=15, ge=0, le=120)
    #: `MY_PA_REPORT_NOTEBOOKS_ENABLED`: the daily report notebook step (delivery contract
    #: R06). Default off. On, the `cycles` plane sends each operating day's admitted report,
    #: as one notebook, to the folder below. It uses the rmapi credential, workspace, fonts,
    #: tick budget and call timeout of the meeting notebooks, which need not be on.
    report_notebooks_enabled: bool = False
    #: `MY_PA_REPORT_NOTEBOOKS_FIRST_DAY`, `YYYY-MM-DD`: the first day of this contract. No
    #: earlier day is ever sent. Required when the step is on.
    report_notebooks_first_day: date | None = None
    #: `MY_PA_REPORT_NOTEBOOKS_REMOTE_FOLDER` and `..._REMOTE_FOLDER_ID`: the one existing
    #: cloud folder, by path and by the cloud's own id (rmapi `stat`). The step never makes
    #: or guesses a folder. Both required when the step is on.
    report_notebooks_remote_folder: str = ""
    report_notebooks_remote_folder_id: str = Field(
        default="", pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9-]{0,127})?$"
    )
    #: `MY_PA_REPORT_NOTEBOOKS_DAYS_ROOT`: the workspace folder with a folder for each day.
    report_notebooks_days_root: str = (
        "SDCR/30-Features/Strategic Construction Intelligence/EXECUTIVE_BRIEFING/DAYS"
    )
    #: `MY_PA_DAILY_START_ENABLED`: the step that starts the daily briefing once My PA has
    #: confirmed its data after the 2:00 a.m. sync. Default off. On, the `cycles` plane writes
    #: START.json into the day's folder and sends one wake email for each stage, with the
    #: account of `MY_PA_PREP_WAKE_...`; that feature's own switch need not be on.
    daily_start_enabled: bool = False
    #: `MY_PA_DAILY_START_FIRST_DAY`, `YYYY-MM-DD`: no earlier day is started. Required when on.
    daily_start_first_day: date | None = None
    #: `MY_PA_DAILY_START_EARLIEST` and `_LATEST`, `HH:MM` in New York: from when on the day may
    #: start, and when it starts in any case, with what is missing on page 1.
    daily_start_earliest: str = "03:00"
    daily_start_latest: str = "04:00"
    #: `MY_PA_DAILY_START_CALENDAR_ROOT`: where each calendar sync leaves its record.
    daily_start_calendar_root: str = "My PA/Daily Intelligence/calendar-sync"
    #: `MY_PA_DAILY_START_WITHOUT`, comma-separated, of `calendar` and `measures`: a day may be
    #: confirmed although My PA has no source for it; the notebook says that it was not checked.
    #: A source that is there is checked in any case.
    daily_start_without: str = ""
    #: `MY_PA_DAILY_START_ATTACHMENTS_ROOT`: the folder of the mail's workspace with one folder
    #: for each message that has attachments. Empty: attachments are not looked at.
    daily_start_attachments_root: str = "My PA/Daily Intelligence/communications/attachments"
    #: `MY_PA_DAILY_START_RESEARCH_ROOT`: the folder with each day's research results.
    daily_start_research_root: str = (
        "SDCR/30-Features/Strategic Construction Intelligence/EXECUTIVE_BRIEFING/RESEARCH/DAYS"
    )
    #: WP-RMNT-1: the notebook reads step, env `MY_PA_NOTEBOOK_READS_ENABLED`.
    #: Default off. On, the `cycles` plane pulls each notebook WP-RMNB delivered
    #: (15 minutes to 7 days after its Meeting ended) through rmapi, and stores a
    #: new `pending` read with its ink pages as PNGs whenever the handwriting
    #: changed, copying them to the files workspace. It uses the delivery step's
    #: rmapi credential (`MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG`), workspace,
    #: per-call timeout and lock, and writes only the three notebook read tables
    #: and the copies. It withholds no capability: off, nothing new is pending.
    #: The daily report's notebooks have their own switch, below.
    notebook_reads_enabled: bool = False
    #: `MY_PA_REPORT_NOTEBOOK_READS_ENABLED`: the same pull for the delivered daily report
    #: notebooks. Default off, and independent both of the Meetings' switch above and of the
    #: delivery (`MY_PA_REPORT_NOTEBOOKS_ENABLED`). Off, no daily notebook is pulled; what was
    #: pulled before stays, and is still exported once transcribed while either pull runs.
    report_notebook_reads_enabled: bool = False
    #: `MY_PA_NOTEBOOK_READS_INTERVAL_SECONDS`: how often the pull runs (design:
    #: about hourly), for both switches.
    notebook_reads_interval_seconds: int = Field(default=3_600, ge=300, le=86_400)
    #: `MY_PA_NOTEBOOK_READS_RUN_BUDGET_S`: one pull run's wall-clock budget, so
    #: it never holds the notebook lock long enough to starve the delivery step.
    notebook_reads_run_budget_s: int = Field(default=60, ge=10, le=600)
    #: WP-RMNT-2: the transcription append step, env `MY_PA_NOTEBOOK_APPEND_ENABLED`.
    #: Default off. On, the `cycles` plane puts each `transcribed` notebook read's
    #: transcription at the end of its notebook as typed pages, with rmapi
    #: `put --content-only` (the document's own PDF plus those pages; never
    #: `--force`), replacing the pages of an earlier transcription, and checks
    #: the handwriting is unchanged before and after. Uses the delivery step's
    #: rmapi credential, fonts, per-call timeout and lock.
    notebook_append_enabled: bool = False
    #: WP-RMNT-2: the Plaud summary insert, env `MY_PA_NOTEBOOK_SUMMARY_INSERT_ENABLED`.
    #: Default off. On, the `cycles` plane puts the Meeting's own Plaud summary in
    #: front of each delivered notebook (15 minutes to 7 days after its end) by
    #: rebuilding the document, moving the original to
    #: `MY_PA_NOTEBOOK_SUMMARY_ARCHIVE_FOLDER` and uploading the rebuild.
    notebook_summary_insert_enabled: bool = False
    #: `MY_PA_NOTEBOOK_WRITES_INTERVAL_SECONDS`: how often each write step runs.
    notebook_writes_interval_seconds: int = Field(default=3_600, ge=300, le=86_400)
    #: `MY_PA_NOTEBOOK_WRITES_RUN_BUDGET_S`: one write run's wall-clock budget.
    notebook_writes_run_budget_s: int = Field(default=120, ge=10, le=600)
    #: `MY_PA_NOTEBOOK_SUMMARY_ARCHIVE_FOLDER`: the cloud folder the originals go to.
    notebook_summary_archive_folder: str = "/TBR/Archive/_pre-summary originals"
    #: WP-RMNT-2: no summary insert while the notebook was modified on the
    #: tablet this recently (the user may still be writing).
    notebook_summary_quiet_minutes: int = Field(default=60, ge=0, le=1_440)
    #: WP-SUS-1: the standup snapshot step, env `MY_PA_STANDUP_SNAPSHOTS_ENABLED`.
    #: Default off. On, the `cycles` plane looks in the files workspace's meeting
    #: folders for standup tracking list exports (`*standup*tracking*.csv`) and
    #: ingests each new one (by SHA-256) as an immutable snapshot. It withholds no
    #: capability and writes only `standup_list_snapshots` and `standup_items`.
    standup_snapshots_enabled: bool = False
    #: `MY_PA_STANDUP_SNAPSHOTS_WORKSPACE_ID`: the files workspace the meeting
    #: folders are in. Must name a configured files workspace when the step is on.
    standup_snapshots_workspace_id: str = Field(default="mcp", pattern=r"^[a-z][a-z0-9_]{0,63}$")
    #: `MY_PA_STANDUP_SNAPSHOTS_PREFIX`: the folder of the dated meeting folders,
    #: relative to that workspace (the files plane's path rules).
    standup_snapshots_prefix: str = "My PA/Meetings"
    #: `MY_PA_STANDUP_SNAPSHOTS_INTERVAL_SECONDS`: how often the step runs.
    standup_snapshots_interval_seconds: int = Field(default=900, ge=60, le=86_400)
    #: `MY_PA_STANDUP_SNAPSHOTS_LOOKBACK_DAYS`: only meeting folders dated within
    #: this many days are read; `0` reads every dated folder (a backfill).
    standup_snapshots_lookback_days: int = Field(default=45, ge=0, le=3650)
    #: `MY_PA_STANDUP_SNAPSHOTS_MAX_NEW`: the most snapshots one pass writes.
    standup_snapshots_max_new: int = Field(default=20, ge=1, le=500)
    #: `MY_PA_STANDUP_SNAPSHOTS_SETTLE_SECONDS`: a file modified more recently than
    #: this may still be being written; it is read on a later pass.
    standup_snapshots_settle_seconds: int = Field(default=120, ge=0, le=86_400)
    #: FFX: the transcript publication retry step, env `MY_PA_TRANSCRIPT_RETRY_ENABLED`.
    #: Default off. On (with `MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID` set), the
    #: `cycles` plane attaches the complete, not yet attached transcripts of the
    #: recent Meetings folders through `meetings.transcript.attach`, with the
    #: one-time backfill's planner (`application.meeting_transcript_retry`).
    transcript_retry_enabled: bool = False
    #: `MY_PA_TRANSCRIPT_RETRY_INTERVAL_SECONDS`: how often the step runs.
    transcript_retry_interval_seconds: int = Field(default=900, ge=60, le=86_400)
    #: `MY_PA_TRANSCRIPT_RETRY_LOOKBACK_DAYS`: only folders dated within this many days.
    transcript_retry_lookback_days: int = Field(default=14, ge=1, le=90)
    #: `MY_PA_TRANSCRIPT_RETRY_MAX_FOLDERS`: the most transcript files one pass reads.
    transcript_retry_max_folders: int = Field(default=50, ge=1, le=200)
    #: `MY_PA_TRANSCRIPT_RETRY_QUIET_SECONDS`: a file with no completion marker (and
    #: no product history) is attached only once unmodified this long.
    transcript_retry_quiet_seconds: int = Field(default=1_800, ge=0, le=86_400)
    #: `MY_PA_TRANSCRIPT_RETRY_MARKERLESS_ENABLED`: whether such a marker-less,
    #: history-less file may be attached at all. Default OFF (owner decision,
    #: 2026-12-16): every transcript needs its completion marker
    #: (`transcript.complete.json`, written first), else it is `awaiting_marker`
    #: -- a partial file can then never be attached. On is an explicit,
    #: transition-only opt-in for publishers that do not write markers yet; it
    #: reopens one residual (a chunking client that skipped the marker and
    #: stopped after its first call looks like a single-shot write).
    transcript_retry_markerless_enabled: bool = False
    #: `MY_PA_TRANSCRIPT_RETRY_PLAUD_STATE`: the client's `state.json`, relative
    #: to the Meetings folder; empty reads none.
    transcript_retry_plaud_state: str = "_Plaud Sync/state.json"
    #: WP-SUS-2: the standup signal pass, env `MY_PA_STANDUP_SIGNALS_ENABLED`.
    #: Default off; requires `MY_PA_LOCAL_MODEL_ENABLED`. On, the `cycles` plane
    #: follows each vector index pass with one bounded pass that drafts an update
    #: pack for each standup with a current transcript or notebook transcription
    #: and a list snapshot. It writes only `standup_signal_runs` and `standup_signals`.
    standup_signals_enabled: bool = False
    #: `MY_PA_STANDUP_SIGNALS_MAX_ITEMS`: the most list items one pass reads.
    standup_signals_max_items: int = Field(default=40, ge=1, le=1000)
    #: `MY_PA_STANDUP_SIGNALS_MAX_SECONDS`: the longest one pass runs.
    standup_signals_max_seconds: int = Field(default=240, ge=10, le=3600)
    #: `MY_PA_STANDUP_SIGNALS_LOOKBACK_DAYS`: standups started within this many days.
    standup_signals_lookback_days: int = Field(default=14, ge=1, le=365)
    #: `MY_PA_STANDUP_SIGNALS_SERIES_ID`: the standup MeetingSeries (`mser_...`); empty
    #: falls back to `MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID`. A Meeting a list
    #: snapshot was linked to is a standup either way.
    standup_signals_series_id: str = Field(default="", pattern=r"^(?:mser_[A-Za-z0-9]{8,64})?$")
    #: `MY_PA_STANDUP_SIGNALS_WORKSPACE_ID`: the files workspace of the notebook
    #: transcriptions. Must name a configured files workspace when the pass is on.
    standup_signals_workspace_id: str = Field(default="mcp", pattern=r"^[a-z][a-z0-9_]{0,63}$")
    #: `MY_PA_STANDUP_SIGNALS_NOTEBOOK_PREFIX`: the folder of the dated
    #: (`YYYYMMDD` or `YYYY-MM-DD`) annotated-notebook folders in that workspace.
    standup_signals_notebook_prefix: str = "My PA/Notebooks/Annotated"
    #: `MY_PA_STANDUP_SIGNALS_MATCH_THRESHOLD`: the least title similarity (0..1)
    #: that matches a handwritten notebook row or a new action item to a live item.
    standup_signals_match_threshold: float = Field(default=0.6, gt=0.0, le=1.0)
    #: `MY_PA_STANDUP_SIGNALS_MAIL_MIN_SCORE`: the least cosine a linked message
    #: needs to be shown to the mail judge.
    standup_signals_mail_min_score: float = Field(default=0.40, ge=0.0, le=1.0)
    #: `MY_PA_STANDUP_SIGNALS_MAX_MAIL_PER_ITEM`: messages judged per item (0: no mail layer).
    standup_signals_max_mail_per_item: int = Field(default=1, ge=0, le=5)
    #: `MY_PA_STANDUP_SIGNALS_PROJECT_MAP`: the list's Project labels and the codes
    #: or words naming each, `Label=term|term;Label=term` (a term names its label as
    #: a `TERM:` title prefix or as whole words). A label's Projects are those
    #: whose name holds its words (the mail link of a `TBD` item spans them all).
    standup_signals_project_map: str = (
        "Residences=TBRR|residences;Fitness=TBRF|fitness;Golf Maintenance=TBRG|golf"
    )
    #: WP-ELR-1: the entity link step, env `MY_PA_ENTITY_LINKS_ENABLED`. Default off;
    #: needs no local model. On, the `cycles` plane resolves, by exact rules only
    #: (email address, exact full name or alias), which entities each indexed mail,
    #: meeting, transcript, note and standup item mentions. It writes only
    #: `source_entity_links` and `source_entity_link_states`, never an entity.
    entity_links_enabled: bool = False
    #: `MY_PA_ENTITY_LINKS_INTERVAL_SECONDS`: how often the step runs.
    entity_links_interval_seconds: int = Field(default=900, ge=60, le=86_400)
    #: `MY_PA_ENTITY_LINKS_MAX_SOURCES`: the most sources one pass resolves.
    entity_links_max_sources: int = Field(default=2000, ge=1, le=100_000)
    #: `MY_PA_ENTITY_LINKS_MAX_SECONDS`: the longest one pass resolves sources.
    entity_links_max_seconds: int = Field(default=120, ge=5, le=3600)
    #: MPI-DDEP D2: the report-only prep dispatch step, env
    #: `MY_PA_PREP_DISPATCH_REPORT_ENABLED`. Default off. On, the `cycles` plane reads the
    #: native Meetings, keeps `prep_dispatch_jobs` in step and logs counts of what a
    #: dispatcher would do. No setting turns it into one: it can offer, wake and write nothing.
    prep_dispatch_report_enabled: bool = False
    #: `MY_PA_PREP_DISPATCH_REPORT_INTERVAL_SECONDS`: how often the step runs.
    prep_dispatch_report_interval_seconds: int = Field(default=900, ge=300, le=86_400)
    #: `MY_PA_PREP_DISPATCH_EXCLUSIONS`: the standing exclusions, as a JSON object with the
    #: lists `titles` and `series_titles`, and if wanted `series_ids` and `on_dates` (pairs
    #: of a local date and a Meeting id). They name real Meetings, so there is no default:
    #: the step and the command refuse to start without it. `repr=False` for that reason.
    prep_dispatch_exclusions: str = Field(default="", repr=False)
    #: MPI-DDEP D2: the prep dispatcher itself, env `MY_PA_PREP_DISPATCH_ENABLED`. Default
    #: off. On, the `cycles` plane offers a job for each enrolled Meeting, keeps the claims
    #: and settles what ended. It researches nothing, and it can write no prep: My PA's own
    #: submit cannot refuse a write over a newer version, so every commit is refused.
    prep_dispatch_enabled: bool = False
    #: `MY_PA_PREP_DISPATCH_INTERVAL_SECONDS`: how often it looks.
    prep_dispatch_interval_seconds: int = Field(default=60, ge=30, le=900)
    #: MPI-DDEP D2: the wake email, env `MY_PA_PREP_WAKE_ENABLED`. Default off. On, each offered
    #: job sends one small message with a fixed subject and a random word, and nothing else.
    prep_wake_enabled: bool = False
    #: `MY_PA_PREP_WAKE_HOST` and `..._PORT`: the submission server; only STARTTLS is spoken.
    prep_wake_host: str = ""
    prep_wake_port: int = Field(default=587, ge=1, le=65_535)
    #: `MY_PA_PREP_WAKE_SENDER` and `..._RECIPIENT`: two different mailboxes. `..._USERNAME`:
    #: the login; empty, it is the sender. `repr=False`: these are a person's addresses.
    prep_wake_sender: str = Field(default="", repr=False)
    prep_wake_recipient: str = Field(default="", repr=False)
    prep_wake_username: str = Field(default="", repr=False)
    #: `MY_PA_PREP_WAKE_PASSWORD_FILE`: a file that only this process's user can read. It is
    #: read for each message. The password itself is never a setting.
    prep_wake_password_file: str = Field(default="", repr=False)
    #: MPI-DDEP 08: the exchange with the researchers and the synthesizer outside, env
    #: `MY_PA_RESEARCH_EXCHANGE_ENABLED`. Default off. On, each request of a prep worker gets a
    #: folder, and each role that it asks is woken by the wake email with a subject of its own.
    #: The dispatcher then wakes nobody itself.
    research_exchange_enabled: bool = False
    #: `MY_PA_RESEARCH_EXCHANGE_FOLDER`: a path in the files workspace of the notebooks, which
    #: no other step uses. Set without the switch, it is still cleaned (`research_cleaning`).
    research_exchange_folder: str = ""
    #: MPI-DDEP 08: `MY_PA_PREP_RESEARCH_LOGINS_DIR`: the private folder with the password files
    #: `worker`, `controller` and `reader` of the preparation's own database logins
    #: (`infrastructure.database.prep_roles`). Empty by default: then My PA asks nobody for
    #: research about a Meeting. It is no approval of research (`application.real_research`).
    prep_research_logins_dir: str = Field(default="", repr=False)
    #: `MY_PA_PREP_ENROLLED_SERIES_IDS`: the MeetingSeries (`mser_...`, separated by commas)
    #: that the dispatcher prepares and the edition step makes notebooks for. Nothing else is
    #: touched. Empty by default. `all`: every series that has coming Meetings and is not left
    #: out by `MY_PA_PREP_DISPATCH_EXCLUSIONS`, later ones too.
    prep_enrolled_series_ids: str = ""
    #: MPI-DDEP D3: the immutable notebook step, env `MY_PA_NOTEBOOK_EDITIONS_ENABLED`.
    #: Default off. On, the older step (`MY_PA_MEETING_NOTEBOOKS_ENABLED`) leaves the
    #: enrolled series to this one. It needs the dispatcher, whose jobs admit each prep.
    notebook_editions_enabled: bool = False
    #: `MY_PA_NOTEBOOK_EDITIONS_FOLDER` and `..._FOLDER_ID`: the one existing cloud folder for
    #: editions, by path and by the cloud's own id.
    notebook_editions_folder: str = ""
    notebook_editions_folder_id: str = Field(
        default="", pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9-]{0,127})?$"
    )
    #: `MY_PA_NOTEBOOK_EDITIONS_ATTEMPTS_DIR`: the lasting folder of the upload attempts, on a
    #: volume that outlives the container, and `..._ATTEMPTS_STORE_ID`, the id in it
    #: (`edition_rmapi.make_attempt_store`). With another folder in its place nothing is sent.
    notebook_editions_attempts_dir: str = ""
    notebook_editions_attempts_store_id: str = Field(
        default="", pattern=r"^(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})?$"
    )
    #: `MY_PA_NOTEBOOK_EDITIONS_UPLOAD_RULE`: the rule under which editions may be uploaded.
    #: Empty: none is, and each stays held. The one rule there is: never replace a notebook, and
    #: find and report a duplicate (owner, 2026-12-30).
    notebook_editions_upload_rule: str = Field(
        default="", pattern=r"^(?:never_replace_report_duplicates)?$"
    )
    #: `MY_PA_NOTEBOOK_EDITIONS_TEMPLATE_SHA256` and `..._RENDERER_SHA256`: the page template
    #: and renderer that briefs with layout codes were accepted with. Empty, or another one
    #: installed: such a brief gets no notebook.
    notebook_editions_template_sha256: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")
    notebook_editions_renderer_sha256: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")
    #: WP-MPL: the mail project link step, env `MY_PA_MAIL_PROJECT_LINKS_ENABLED`.
    #: Default off; needs no model. On, the `cycles` plane derives, by deterministic
    #: rules only (project number token, title-rule signal, participant
    #: participation, conversation agreement), which Projects each mail message
    #: belongs to. It writes only `communication_project_links` and the mail
    #: chunks' `project_id` column (in place, nothing re-embedded).
    mail_project_links_enabled: bool = False
    #: `MY_PA_MAIL_PROJECT_LINKS_INTERVAL_SECONDS`: how often the step runs.
    mail_project_links_interval_seconds: int = Field(default=3600, ge=60, le=86_400)
    #: `MY_PA_MAIL_PROJECT_LINKS_MAX_PER_PASS`: the most messages one pass examines
    #: (its work budget; one transaction per key range of at most 500 messages).
    mail_project_links_max_per_pass: int = Field(default=5000, ge=1, le=1_000_000)
    #: WP-PDI-1/2: the Project Document Intelligence admission step, env
    #: `MY_PA_PDI_ADMISSION_ENABLED`. Default off; needs no local model. On, the
    #: `cycles` plane polls each enabled registration's INDEX, ENRICHMENT and
    #: CONTENT current pointers in the files workspace and admits validated generations
    #: into the `knowledge.project_document_*` catalog. It never writes the
    #: workspace and never calls a model.
    pdi_admission_enabled: bool = False
    #: `MY_PA_PDI_ADMISSION_POLL_SECONDS`: how often the step runs (and at once on
    #: start). Also the base of a failed unit's exponential backoff.
    pdi_admission_poll_seconds: int = Field(default=900, ge=60, le=86_400)
    #: `MY_PA_PDI_ADMISSION_MAX_UNITS`: the most (project, kind) units one pass visits.
    pdi_admission_max_units: int = Field(default=20, ge=1, le=1000)
    #: `MY_PA_PDI_ADMISSION_MAX_ARTIFACT_BYTES`: the largest single artifact read.
    pdi_admission_max_artifact_bytes: int = Field(
        default=128 * 1024 * 1024, ge=1024 * 1024, le=1024 * 1024 * 1024
    )
    #: `MY_PA_PDI_ADMISSION_MAX_UNIT_BYTES`: the most bytes one unit reads in a
    #: pass; a CONTENT chain over it is admitted as its oldest prefix that fits.
    pdi_admission_max_unit_bytes: int = Field(
        default=512 * 1024 * 1024, ge=1024 * 1024, le=8 * 1024 * 1024 * 1024
    )
    #: `MY_PA_PDI_ADMISSION_MAX_CHAIN_DEPTH`: the most unadmitted CONTENT
    #: generations one chain walk resolves (envelopes only).
    pdi_admission_max_chain_depth: int = Field(default=1024, ge=1, le=100_000)
    #: `MY_PA_PDI_ADMISSION_MAX_PASSAGE_ROWS` (WP-PDI-20e corrective 2): the most
    #: passages one CONTENT object may hold, up to the table ceiling (1,000,000).
    #: The writer refuses a larger object before building it.
    pdi_admission_max_passage_rows: int = Field(default=1_000_000, ge=1, le=1_000_000)
    #: `MY_PA_PDI_ADMISSION_MAX_DECOMPRESSED_BYTES` (corrective 2): the most bytes
    #: one object's passages decompress to. Admission parses an object streamed
    #: but holds its passages (about 1.3x this) with the rest of its unit, inside
    #: the cycle scheduler's 3 GiB: 512 MiB by default, 1 GiB at most.
    pdi_admission_max_decompressed_bytes: int = Field(
        default=512 * 1024 * 1024, ge=1024 * 1024, le=1024 * 1024 * 1024
    )
    #: `MY_PA_PDI_ADMISSION_CONTENT_GENERATIONS_PER_PASS`: the most CONTENT
    #: generations one pass admits (the oldest pending prefix).
    pdi_admission_content_generations_per_pass: int = Field(default=16, ge=1, le=1000)
    #: WP-PDI-9: the NAS mirror reconciliation step, env
    #: `MY_PA_PDI_MIRROR_RECONCILE_ENABLED`. Default off; needs no model. On, the
    #: `cycles` plane reads each enabled mirror root's sync receipt and files
    #: (read only, through the composed files workspace store), hashes settled
    #: files within the budgets below and records source-to-mirror bindings. It
    #: never writes the workspace and never copies an original.
    pdi_mirror_reconcile_enabled: bool = False
    #: WP-NIX-4: `MY_PA_PDI_QUIET_WINDOWS`, the daily local-time windows every PDI
    #: step skips (`HH:MM-HH:MM`, comma separated; empty: never quiet). Default:
    #: around the owner's library sync at 08, 12, 15 and 23 ET.
    pdi_quiet_windows: str = DEFAULT_QUIET_WINDOWS
    #: `MY_PA_PDI_QUIET_TIMEZONE`: the zone those windows are in.
    pdi_quiet_timezone: str = DEFAULT_QUIET_TIMEZONE
    #: WP-NIX-4: `MY_PA_PDI_ROOT_PRIORITY`, mirror root drive ids (comma separated)
    #: whose backlog the mirror and extraction passes serve first, in this order.
    pdi_root_priority: str = ""
    #: `MY_PA_PDI_MIRROR_RECONCILE_SECONDS`: how often the step runs (and at once on start).
    pdi_mirror_reconcile_seconds: int = Field(default=900, ge=60, le=86_400)
    #: `MY_PA_PDI_MIRROR_MAX_FILES_HASHED`: the most files one pass hashes.
    pdi_mirror_max_files_hashed: int = Field(default=200, ge=1, le=100_000)
    #: `MY_PA_PDI_MIRROR_MAX_BYTES_HASHED`: the most bytes one pass reads to hash.
    pdi_mirror_max_bytes_hashed: int = Field(default=2 * 1024**3, ge=1024 * 1024, le=1024**4)
    #: `MY_PA_PDI_MIRROR_MAX_SECONDS`: the wall-clock budget of one pass (listing
    #: and hashing stop there; a file being hashed is abandoned, not recorded).
    pdi_mirror_max_seconds: int = Field(default=120, ge=5, le=3600)
    #: `MY_PA_PDI_MIRROR_MAX_FILE_BYTES`: a larger file is `unsupported` (never hashed).
    #: WP-NIX-3 (full capture): the ceiling, so no NAS file is refused by size; a
    #: file over the pass byte budget is hashed alone by a pass that hashed nothing.
    pdi_mirror_max_file_bytes: int = Field(default=1024**4, ge=1024 * 1024, le=1024**4)
    #: `MY_PA_PDI_MIRROR_SETTLE_SECONDS`: a file is hashed only once its mtime, or
    #: its first sighting at its current version, is at least this old.
    pdi_mirror_settle_seconds: int = Field(default=300, ge=0, le=86_400)
    #: WP-PDI-10: the native extraction and OCR step, env
    #: `MY_PA_PDI_EXTRACTION_ENABLED`. Default off; needs no model. On, the
    #: `cycles` plane turns stably hashed mirror observations into privately
    #: staged passages (read only, through the composed files workspace store),
    #: within the budgets below. Staged passages are never current content.
    pdi_extraction_enabled: bool = False
    #: `MY_PA_PDI_EXTRACTION_SECONDS`: how often the step runs (and at once on start).
    pdi_extraction_seconds: int = Field(default=900, ge=60, le=86_400)
    #: `MY_PA_PDI_EXTRACTION_MAX_FILES`: the most documents one pass extracts.
    pdi_extraction_max_files: int = Field(default=50, ge=1, le=10_000)
    #: `MY_PA_PDI_EXTRACTION_MAX_BYTES`: the most source bytes one pass reads.
    pdi_extraction_max_bytes: int = Field(default=1024**3, ge=1024 * 1024, le=1024**4)
    #: `MY_PA_PDI_EXTRACTION_MAX_PAGES`: the most PDF pages one pass reads.
    pdi_extraction_max_pages: int = Field(default=2000, ge=1, le=1_000_000)
    #: `MY_PA_PDI_EXTRACTION_MAX_OCR_PAGES`: the most pages or images one pass OCRs.
    pdi_extraction_max_ocr_pages: int = Field(default=100, ge=0, le=100_000)
    #: `MY_PA_PDI_EXTRACTION_MAX_SECONDS`: a document is started only within this
    #: wall-clock budget (the document in progress then finishes within its caps).
    pdi_extraction_max_seconds: int = Field(default=120, ge=5, le=3600)
    #: `MY_PA_PDI_EXTRACTION_MAX_FILE_BYTES`: a larger file waits (`exceeds_file_byte_limit`).
    pdi_extraction_max_file_bytes: int = Field(default=256 * 1024**2, ge=1024 * 1024, le=1024**4)
    #: `MY_PA_PDI_EXTRACTION_PAGED_MAX_FILE_BYTES`: the largest PDF or image read
    #: (WP-PDI-20e corrective 1; a pass reads a window of its pages, so the file
    #: size never sizes the work); a larger one waits (`exceeds_file_byte_limit`).
    #: WP-NIX-3 (full capture): 64 GiB, read alone and paced by page windows.
    pdi_extraction_paged_max_file_bytes: int = Field(
        default=64 * 1024**3, ge=1024 * 1024, le=1024**4
    )
    #: `MY_PA_PDI_EXTRACTION_MAX_DOCUMENT_PAGES`: pages of one paged document read in
    #: one pass (WP-PDI-20e: pacing; the rest are `pending`, read by later passes).
    pdi_extraction_max_document_pages: int = Field(default=2000, ge=1, le=1_000_000)
    #: `MY_PA_PDI_EXTRACTION_MAX_DOCUMENT_OCR_PAGES`: OCR units one document spends in
    #: one pass (pacing since WP-PDI-20d).
    pdi_extraction_max_document_ocr_pages: int = Field(default=50, ge=0, le=100_000)
    #: `MY_PA_PDI_EXTRACTION_MAX_PASSAGES`: units of one document read in one pass
    #: (WP-PDI-20e: pacing, never a cut; every unit is staged in the end).
    pdi_extraction_max_passages: int = Field(default=5000, ge=1, le=1_000_000)
    #: `MY_PA_PDI_EXTRACTION_MAX_PASSAGE_CHARS`: characters per passage (longer units split).
    pdi_extraction_max_passage_chars: int = Field(default=20_000, ge=100, le=20_000)
    #: `MY_PA_PDI_EXTRACTION_MAX_DOCUMENT_CHARS`: characters of one document read in
    #: one pass (WP-PDI-20e: pacing, never a cut).
    pdi_extraction_max_document_chars: int = Field(default=2_000_000, ge=1000, le=100_000_000)
    #: `MY_PA_PDI_EXTRACTION_OCR_TIMEOUT_SECONDS`: one page's OCR process timeout.
    pdi_extraction_ocr_timeout_seconds: int = Field(default=60, ge=5, le=600)
    #: `MY_PA_PDI_EXTRACTION_DOCUMENT_SECONDS`: one document's hard wall clock (its
    #: child process is killed on expiry: `extraction_timeout`, deferred and, since
    #: WP-PDI-20d, never counted).
    #: Must exceed the OCR timeout plus `CHILD_MARGIN_SECONDS`: no OCR page starts
    #: later than that before the wall clock. WP-PDI-20: a page tiled into `n`
    #: recognitions starts only with `(n - 1)` more OCR timeouts to spare, so the
    #: default (480) fits the 7 tiles of the largest page at the default limits
    #: (6 x 60 s < 480 - 60 - 2); a page that could never fit is an
    #: `ocr_time_limit` gap (until WP-PDI-20d: such a page now resumes across
    #: children).
    pdi_extraction_document_seconds: int = Field(default=480, ge=5, le=3600)
    #: `MY_PA_PDI_EXTRACTION_OCR_STALL_SECONDS` (WP-PDI-20d B): a recognition (in
    #: libtesseract, progress-monitored) is stopped, split and retried only when it
    #: has not advanced this long; the child is stopped when its heartbeats stop
    #: this long plus `CHILD_STALL_MARGIN_SECONDS`. Must exceed the OCR timeout plus
    #: `CHILD_MARGIN_SECONDS` (a command-line recognition does not beat).
    pdi_extraction_ocr_stall_seconds: int = Field(default=120, ge=10, le=3600)
    #: `MY_PA_PDI_EXTRACTION_OCR_CEILING_SECONDS` (WP-PDI-20d B): the most one
    #: monitored recognition may take however it advances (a backstop); `0` keeps
    #: the command line and its blanket OCR timeout. Each extraction lease covers
    #: the document seconds plus this ceiling.
    pdi_extraction_ocr_ceiling_seconds: int = Field(default=1800, ge=0, le=14_400)
    #: `MY_PA_PDI_EXTRACTION_WORK_STALL_SECONDS` (WP-PDI-20d corrective): the child's
    #: heartbeat stall window outside any recognition (a page's text, plan, render
    #: or decode beat once per stage). Not below `OCR_STALL_SECONDS`; the default
    #: is the old blanket document clock. A stop here is an uncounted deferral that
    #: resumes from the page it stopped on.
    pdi_extraction_work_stall_seconds: int = Field(default=480, ge=60, le=14_400)
    #: `MY_PA_PDI_EXTRACTION_CHILD_MEMORY_MB`: one document's child process address
    #: space (`RLIMIT_AS`; enforced on Linux).
    pdi_extraction_child_memory_mb: int = Field(default=2048, ge=256, le=65_536)
    #: `MY_PA_PDI_EXTRACTION_ELEVATED_MEMORY_MB` (WP-PDI-20d corrective 3): the
    #: `RLIMIT_AS` of a page's one-page retry after it crashed twice, before it may
    #: be settled as `page_render_failed`; at least `CHILD_MEMORY_MB`, or `0` for
    #: no address-space limit (the container's cgroup still bounds it). Corrective
    #: 4: `0` by default; the cgroup is the real bound.
    pdi_extraction_elevated_memory_mb: int = Field(default=0, ge=0, le=131_072)
    #: `MY_PA_PDI_EXTRACTION_ELEVATED_RENDER_MB` (WP-PDI-20d corrective 5): the
    #: image decode budget of an elevated retry, for a page held over the normal
    #: budget (1024 MiB); `0` (the default) for none, the container's cgroup
    #: bounding it; otherwise at least 1024.
    pdi_extraction_elevated_render_mb: int = Field(default=0, ge=0, le=131_072)
    #: `MY_PA_PDI_EXTRACTION_OCR_DPI`: the PDF page rendering resolution for OCR.
    pdi_extraction_ocr_dpi: int = Field(default=200, ge=72, le=600)
    #: `MY_PA_PDI_EXTRACTION_MAX_PAGE_PIXELS` (WP-PDI-20): the most pixels one page
    #: or image is recognised at (in tiles). The default covers an Arch-E sheet at
    #: 200 dpi with margin; a larger image is a gap, a larger PDF page is scaled down.
    pdi_extraction_max_page_pixels: int = Field(default=100_000_000, ge=1_000_000, le=1_000_000_000)
    #: `MY_PA_PDI_EXTRACTION_OCR_TILE_PIXELS`: the most pixels in one OCR tile.
    pdi_extraction_ocr_tile_pixels: int = Field(default=16_000_000, ge=1_000_000, le=100_000_000)
    #: `MY_PA_PDI_EXTRACTION_CHECKPOINT_PAGES`: pages per resumable checkpoint window.
    pdi_extraction_checkpoint_pages: int = Field(default=25, ge=1, le=1000)
    #: `MY_PA_PDI_EXTRACTION_RESUMABLE_OCR_SHARE`: the most of the OCR allowance left
    #: that one resumable (already partly extracted) document may take in a pass.
    pdi_extraction_resumable_ocr_share: float = Field(default=0.5, gt=0.0, le=1.0)
    #: `MY_PA_PDI_EXTRACTION_TESSERACT`: the OCR binary (absent: OCR work is deferred).
    pdi_extraction_tesseract: str = Field(default="tesseract", min_length=1, max_length=256)
    #: `MY_PA_PDI_EXTRACTION_SCRATCH_DIR`: the private scratch directory (default:
    #: `my-pa-pdi-extraction` under the system temporary directory). It holds at
    #: most the one file being extracted and that file's OCR page image.
    pdi_extraction_scratch_dir: str | None = None
    #: WP-PDI-22: `MY_PA_PDI_EXTRACTION_PASSWORD_FILE`, the owner's document
    #: passwords (UTF-8, one per line; blank and `#` lines skipped), default unset.
    #: Used only when it is a regular file owned by the process user with no
    #: group or other access (`0600`/`0400`); read afresh at each use, never
    #: logged. Unset, empty or unusable, encrypted documents wait (`password_required`).
    pdi_extraction_password_file: str | None = Field(
        default=None, min_length=1, max_length=4096, repr=False
    )
    #: WP-PDI-25: `MY_PA_PDI_EXTRACTION_EXTENDED_FORMATS_ENABLED`, default off. On,
    #: files are routed to the extended readers (macro-enabled OOXML, `.msg`,
    #: `.xlsb`, `.zip`, `.xer`, `.mpp`, `.json`/`.xml`/`.url`, `.html`, `.gif`,
    #: legacy `.doc`/`.xls`/`.ppt`, and content sniffing of unknown suffixes);
    #: each changed route is a new extractor profile, so exactly those files are
    #: re-extracted. Off, routing and results are those before WP-PDI-25.
    pdi_extraction_extended_formats_enabled: bool = False
    #: WP-PDI-26: `MY_PA_PDI_EXTRACTION_SCHEDULE_TABLES_ENABLED`, default off. On,
    #: each text-layer PDF page's ruled vector schedules are also kept as one unit
    #: per schedule row (`header: value` facts bound to the row's tag); the page
    #: unit is unchanged. Applies to PDF windows extracted from then on (a PDF
    #: mid-resume restarts, its checkpoint profile changes); nothing is re-queued.
    #: Off, PDF units and checkpoints are exactly those before WP-PDI-26.
    pdi_extraction_schedule_tables_enabled: bool = False
    #: WP-PDI-25: `MY_PA_PDI_EXTRACTION_CONVERTER_SOCKET`, the UNIX socket of the
    #: `pdi-converter` container, which converts `.mpp` and legacy `.doc`/`.xls`/`.ppt`
    #: without a network. Nothing answering there: those documents wait,
    #: `converter_unavailable`. A socket's path is at most 107 bytes on Linux.
    pdi_extraction_converter_socket: str = Field(
        default="/run/my-pa/pdi-converter/converter.sock", min_length=1, max_length=100
    )
    #: WP-PDI-11: the native classification step, env `MY_PA_PDI_CLASSIFICATION_ENABLED`.
    #: Default off. On, the `cycles` plane classifies WP-PDI-10's staged documents
    #: (path and lexical rules, needing no model) into native version-bound records
    #: kept apart from the legacy ENRICHMENT rows, which it never writes.
    pdi_classification_enabled: bool = False
    #: `MY_PA_PDI_CLASSIFICATION_SECONDS`: how often the step runs (and at once on start).
    pdi_classification_seconds: int = Field(default=900, ge=60, le=86_400)
    #: `MY_PA_PDI_CLASSIFICATION_MAX_DOCUMENTS`: the most documents one pass classifies.
    pdi_classification_max_documents: int = Field(default=200, ge=1, le=10_000)
    #: `MY_PA_PDI_CLASSIFICATION_MAX_SECONDS`: a document is started only within this
    #: wall-clock budget; a model call only while `MY_PA_LOCAL_MODEL_TIMEOUT_S` remains.
    pdi_classification_max_seconds: int = Field(default=240, ge=5, le=3600)
    #: `MY_PA_PDI_CLASSIFICATION_MAX_SCAN_CHARS`: staged characters the rules read per document.
    pdi_classification_max_scan_chars: int = Field(default=200_000, ge=1000, le=2_000_000)
    #: `MY_PA_PDI_CLASSIFICATION_MODEL_ENABLED`: the bounded local-model stage, default
    #: off; requires `MY_PA_LOCAL_MODEL_ENABLED` (the owner's own runtime and the
    #: configured judge model; never a cloud model). Off, deterministic classification
    #: runs alone and content documents wait as `not_requested`.
    pdi_classification_model_enabled: bool = False
    #: `MY_PA_PDI_CLASSIFICATION_MODEL_MAX_DOCUMENTS`: model judgements per pass.
    pdi_classification_model_max_documents: int = Field(default=10, ge=0, le=1000)
    #: `MY_PA_PDI_CLASSIFICATION_MODEL_FIRST_PASSAGES`: leading passages always shown.
    pdi_classification_model_first_passages: int = Field(default=3, ge=1, le=20)
    #: `MY_PA_PDI_CLASSIFICATION_MODEL_MAX_PASSAGES`: passages shown per document.
    pdi_classification_model_max_passages: int = Field(default=6, ge=1, le=20)
    #: `MY_PA_PDI_CLASSIFICATION_MODEL_MAX_PASSAGE_CHARS`: characters shown per passage.
    pdi_classification_model_max_passage_chars: int = Field(default=1500, ge=100, le=8000)
    #: `MY_PA_PDI_CLASSIFICATION_MODEL_MAX_CHARS`: characters shown per document.
    pdi_classification_model_max_chars: int = Field(default=6000, ge=100, le=24_000)
    #: EIX-1 (PDI 7b): whole-document enrichment, env `MY_PA_PDI_ENRICHMENT_ENABLED`.
    #: Default off; requires `MY_PA_LOCAL_MODEL_ENABLED` (the owner's own runtime and
    #: the configured judge model; never a cloud model). On, the `cycles` plane writes
    #: a cited model summary, topics, grounded key facts and the coverage of what was
    #: read for every staged document, reading every section across passes.
    pdi_enrichment_enabled: bool = False
    #: `MY_PA_PDI_ENRICHMENT_SECONDS`: how often the step runs (and at once on start).
    pdi_enrichment_seconds: int = Field(default=300, ge=60, le=86_400)
    #: `MY_PA_PDI_ENRICHMENT_MAX_DOCUMENTS`: the most documents one pass works on.
    pdi_enrichment_max_documents: int = Field(default=20, ge=1, le=1000)
    #: `MY_PA_PDI_ENRICHMENT_MAX_CALLS`: the most model calls one pass makes.
    pdi_enrichment_max_calls: int = Field(default=60, ge=1, le=10_000)
    #: `MY_PA_PDI_ENRICHMENT_MAX_SECONDS`: a call starts only while two
    #: `MY_PA_LOCAL_MODEL_TIMEOUT_S` (and a probe) of this wall-clock budget remain.
    pdi_enrichment_max_seconds: int = Field(default=900, ge=30, le=3600)
    #: `MY_PA_PDI_ENRICHMENT_CHUNK_CHARS`: the most document characters one call reads.
    pdi_enrichment_chunk_chars: int = Field(default=16_000, ge=4000, le=64_000)
    #: `MY_PA_PDI_ENRICHMENT_MAX_CALLS_PER_DOCUMENT`: calls one document gets per pass
    #: (the rest of it is read at later passes, never cut).
    pdi_enrichment_max_calls_per_document: int = Field(default=12, ge=1, le=1000)
    #: `MY_PA_PDI_ENRICHMENT_MAX_CHUNKS_PER_DOCUMENT`: a longer document is summarised
    #: once this many chunks are read, with the rest a visible gap, and again at the end.
    pdi_enrichment_max_chunks_per_document: int = Field(default=400, ge=1, le=100_000)
    #: `MY_PA_PDI_ENRICHMENT_NUM_CTX`: the context window, in tokens, each call asks for.
    pdi_enrichment_num_ctx: int = Field(default=16_384, ge=2048, le=131_072)
    #: EIX-1b/1c serving gates (comma- or space-separated). Every stored fact of a
    #: current enrichment is served: as a structured fact (the model's fields,
    #: labelled unverified) when its kind and its document's family qualify, else as
    #: an evidence item (quote, locator, citation, kind; no model field). Summaries,
    #: topics and notes are served for the qualified families, and for every family
    #: when a read asks `include_model_reading`. Stored data is kept; widening a gate
    #: needs no re-run. Defaults from review R03 (2026-12-27): identifiers and dates
    #: of every family structured, no summary. Families: email, image, other, pdf,
    #: schedule, sheet, text, word, zip (`enrichment.family_of`); kinds: the fact
    #: kinds. Parsed where they are used (`enrichment_reads.ServingPolicy.parse`):
    #: an unknown name qualifies nothing.
    #: `MY_PA_PDI_ENRICHMENT_SERVE_FAMILIES`: the families whose qualified kinds are
    #: structured.
    pdi_enrichment_serve_families: str = Field(
        default="email,image,other,pdf,schedule,sheet,text,word,zip", max_length=200
    )
    #: `MY_PA_PDI_ENRICHMENT_SERVE_KINDS`: the fact kinds served structured.
    pdi_enrichment_serve_kinds: str = Field(default="identifier,date", max_length=200)
    #: `MY_PA_PDI_ENRICHMENT_SERVE_SUMMARY_FAMILIES`: the families whose summaries,
    #: topics and notes are served without `include_model_reading` (default none).
    pdi_enrichment_serve_summary_families: str = Field(default="", max_length=200)
    #: WP-PDI-12: the native CONTENT writer, env `MY_PA_PDI_CONTENT_WRITER_ENABLED`.
    #: Default off. On, the `cycles` plane publishes PDI-PUB CONTENT from verified
    #: mirror versions for the projects an operator claimed (`enable`), and admits it.
    pdi_content_writer_enabled: bool = False
    #: `MY_PA_PDI_CONTENT_WRITER_SECONDS`: how often the step runs (and at once on start).
    pdi_content_writer_seconds: int = Field(default=900, ge=60, le=86_400)
    #: `MY_PA_PDI_CONTENT_WRITER_MAX_DOCUMENTS`: the most objects one pass builds
    #: (at most 2500: a generation carries at most 5000 delta rows).
    pdi_content_writer_max_documents: int = Field(default=100, ge=1, le=2_500)
    #: `MY_PA_PDI_CONTENT_WRITER_WORKSPACE_ID`: the one files workspace CONTENT is
    #: written to; a project registered on any other is refused.
    pdi_content_writer_workspace_id: str = Field(default="mcp", pattern=r"^[a-z][a-z0-9_]{0,63}$")
    #: `MY_PA_PDI_CONTENT_WRITER_MAX_BYTES`: the most object bytes one pass writes;
    #: at most half `MY_PA_PDI_ADMISSION_MAX_UNIT_BYTES` (checked at composition).
    pdi_content_writer_max_bytes: int = Field(
        default=64 * 1024 * 1024, ge=1024 * 1024, le=1024 * 1024 * 1024
    )
    #: `MY_PA_PDI_CONTENT_WRITER_MAX_SECONDS`: an object is built only within this budget.
    pdi_content_writer_max_seconds: int = Field(default=120, ge=5, le=3600)
    #: `MY_PA_PDI_CONTENT_WRITER_PARTIAL_REPUBLISH_PAGES` (WP-PDI-20): a document still
    #: being extracted over passes (`pages_pending`) replaces its published object
    #: only once at least this many more pages are inspected, or on completion.
    pdi_content_writer_partial_republish_pages: int = Field(default=100, ge=1, le=100_000)
    #: WP-PDI-4: the PDI passage semantic index, env `MY_PA_PDI_SEMANTIC_ENABLED`.
    #: Default off; requires `MY_PA_LOCAL_MODEL_ENABLED`. On, the `cycles` plane
    #: embeds the current admitted passages of the projects an operator enabled
    #: (`enable`) with the configured embed model, and `project_documents.
    #: content_search` serves `semantic` and `hybrid`. Lexical passage search needs
    #: no switch (it is already gated by the CONTENT kind and the reads' grants).
    pdi_semantic_enabled: bool = False
    #: `MY_PA_PDI_SEMANTIC_SECONDS`: how often the step runs (and at once on start).
    pdi_semantic_seconds: int = Field(default=900, ge=60, le=86_400)
    #: `MY_PA_PDI_SEMANTIC_MAX_PASSAGES`: the most passages one pass indexes.
    pdi_semantic_max_passages: int = Field(default=2000, ge=1, le=100_000)
    #: `MY_PA_PDI_SEMANTIC_MAX_CHARS`: the most characters one pass sends to the
    #: model (the token bound: the embed API reports no tokens).
    pdi_semantic_max_chars: int = Field(default=2_000_000, ge=10_000, le=100_000_000)
    #: `MY_PA_PDI_SEMANTIC_MAX_SECONDS`: one pass's wall-clock budget.
    pdi_semantic_max_seconds: int = Field(default=120, ge=10, le=3600)
    #: WP-PDI-6: project documents in unified retrieval, context and meeting prep,
    #: env `MY_PA_PDI_CONTEXT_ENABLED`. Default off. On: `knowledge.semantic_search`
    #: serves the opt-in `project_document_passage` kind, `context.prepare` the
    #: opt-in `project_document` plane, `prep.plan.read` adds a `project_documents`
    #: section, and `prep.run.submit` accepts `project_document` evidence refs. All
    #: through the existing `project_documents.*` reads and the caller's own grants.
    #: Off, each of them answers exactly as before. Needs no local model (lexical
    #: first; semantic only where `MY_PA_PDI_SEMANTIC_ENABLED` already serves).
    pdi_context_enabled: bool = False
    #: WP-PDI-5: the document family and relation pass, env `MY_PA_PDI_RELATIONS_ENABLED`.
    #: Default off. On, the `cycles` plane derives each registered project's families
    #: and typed relations (no model, no native record write). The two reads
    #: (`project_documents.family` / `.related`) need no switch: they answer
    #: `relations_not_built` until a pass (scheduled, or the operator CLI) has run.
    pdi_relations_enabled: bool = False
    #: `MY_PA_PDI_RELATIONS_SECONDS`: how often the step runs (and at once on start).
    pdi_relations_seconds: int = Field(default=3600, ge=300, le=86_400)
    #: WP-PDI-24: the four pacing settings below shape how many passes one
    #: project's sweep takes, never what it derives (the rest resumes next pass).
    #: `MY_PA_PDI_RELATIONS_MAX_DOCUMENTS`: the most versions one pass reads whole per
    #: project (pacing).
    pdi_relations_max_documents: int = Field(default=20_000, ge=1, le=500_000)
    #: `MY_PA_PDI_RELATIONS_MAX_CHARS_PER_DOCUMENT`: the rules' read window, in captured
    #: characters: a longer version is read in more windows, never cut.
    pdi_relations_max_chars_per_document: int = Field(default=200_000, ge=1000, le=5_000_000)
    #: `MY_PA_PDI_RELATIONS_MAX_TOTAL_CHARS`: the characters one pass reads per project
    #: (pacing; at least one whole version or record).
    pdi_relations_max_total_chars: int = Field(default=50_000_000, ge=100_000, le=1_000_000_000)
    #: `MY_PA_PDI_RELATIONS_MAX_NATIVE_PER_KIND`: the most native records of one kind one
    #: pass reads whole per project (pacing).
    pdi_relations_max_native_per_kind: int = Field(default=5000, ge=1, le=200_000)
    #: `MY_PA_PDI_RELATIONS_MAX_NATIVE_CHARS`: the identifier rules' read window over one
    #: native record's text (read whole; a longer record is more windows, never cut).
    pdi_relations_max_native_chars: int = Field(default=20_000, ge=200, le=1_000_000)
    #: `MY_PA_PDI_RELATIONS_MAX_SECONDS`: one pass's wall-clock budget, from its start:
    #: checked before each project and between the versions and records of a window.
    pdi_relations_max_seconds: int = Field(default=300, ge=10, le=3600)
    #: `MY_PA_ENTITY_LINKS_CROWDED_ORGANIZATION_PERSONS`: an organization with at
    #: least this many affiliated persons is never mentioned by name (its people
    #: link by email and name); 0 turns the rule off.
    entity_links_crowded_organization_persons: int = Field(default=2, ge=0, le=1000)
    #: `MY_PA_ENTITY_LINKS_MENTION_EXCLUDE`: comma-separated `ent_...` ids that no
    #: text mention links to (the owner, the project's own name): too common to
    #: discriminate. Their participant links (email, name) are unaffected.
    entity_links_mention_exclude: str = Field(
        default="", pattern=r"^(ent_[A-Za-z0-9]{8,64})?(,ent_[A-Za-z0-9]{8,64})*$"
    )

    @property
    def entity_links_mention_exclude_ids(self) -> frozenset[str]:
        """`entity_links_mention_exclude` as a set of entity ids (empty when unset)."""
        return frozenset(item for item in self.entity_links_mention_exclude.split(",") if item)

    #: WP-ELR-3a: the entity proposal step, env `MY_PA_ENTITY_PROPOSALS_ENABLED`.
    #: Default off; needs no local model. On, the `cycles` plane files, by exact
    #: rules only, a `bind_constraint_party` proposal for each unresolved constraint
    #: party whose label names exactly one entity and a `bind_meeting_attendee`
    #: proposal for each address of unbound attendees that is exactly one entity's
    #: (one per entity and address, WP-ELR-3b; only the kinds
    #: `MY_PA_ENTITY_PROPOSALS_KINDS` enables),
    #: onto the canonical Review surface. It writes only `entity_proposals`, never
    #: an entity, a party or an attendee; a person accepts or rejects each.
    entity_proposals_enabled: bool = False
    #: `MY_PA_ENTITY_PROPOSALS_INTERVAL_SECONDS`: how often the step runs.
    entity_proposals_interval_seconds: int = Field(default=3600, ge=300, le=86_400)
    #: `MY_PA_ENTITY_PROPOSALS_MAX_PER_PASS`: the most proposals one pass files.
    entity_proposals_max_per_pass: int = Field(default=50, ge=1, le=1000)
    #: `MY_PA_ENTITY_PROPOSALS_EXCLUDE`: comma-separated `ent_...` ids no proposal
    #: binds (the owner, who attends every meeting).
    entity_proposals_exclude: str = Field(
        default="", pattern=r"^(ent_[A-Za-z0-9]{8,64})?(,ent_[A-Za-z0-9]{8,64})*$"
    )

    @property
    def entity_proposals_exclude_ids(self) -> frozenset[str]:
        """`entity_proposals_exclude` as a set of entity ids (empty when unset)."""
        return frozenset(item for item in self.entity_proposals_exclude.split(",") if item)

    #: `MY_PA_ENTITY_PROPOSALS_KINDS` (WP-ELR-3b): comma-separated kinds the pass
    #: files, of `constraint_party` and `meeting_attendee`. Default parties only,
    #: so turning the step on enables parties alone; attendees are added
    #: deliberately. `coverage` reports both kinds whatever this says.
    #:
    #: Kept raw and never validated here: a typo in one step's switch must not
    #: stop every process that loads Settings. It is parsed tolerantly
    #: (`domain.search.entity_proposals.parse_proposal_kinds`) where it is used:
    #: the cycles step falls back to parties only with an
    #: `entity_proposals.kinds_invalid` line, and the CLI refuses with
    #: `kinds_invalid`.
    entity_proposals_kinds: str = Field(default="constraint_party", max_length=200)
    #: WP-ELR-3c: the accepted-binding apply step, env
    #: `MY_PA_ENTITY_PROPOSALS_APPLY_ENABLED`. Default off, so accepting a
    #: `bind_constraint_party` proposal stays reviewed intent only. On, the
    #: `cycles` plane binds each accepted-but-unapplied constraint party to its
    #: entity through Constraint Management's own `update` (a versioned,
    #: receipted, Record-Evented write), after re-checking its preconditions;
    #: accepted proposals from before the switch are applied by the first pass.
    #: Attendee proposals are never applied here (the meeting plane's write).
    entity_proposals_apply_enabled: bool = False

    #: The poll step's interval in seconds, env
    #: `MY_PA_COMMUNICATIONS_INGEST_POLL_SECONDS` (contract section 19: 15
    #: minutes). A file is read once its size and version token held still
    #: across two consecutive polls, so one is ingested 1-2 intervals after
    #: the collector finishes writing it.
    communications_ingest_poll_seconds: int = Field(default=900, ge=60, le=86_400)
    #: The poll step's fixed daily slots (WP-POLLSCHED ruling S-1), env
    #: `MY_PA_COMMUNICATIONS_INGEST_POLL_AT`: comma-separated `HH:MM` local
    #: times in `MY_PA_CYCLE_SCHEDULER_TIMEZONE`, at most 24, distinct and
    #: sorted. Default empty: the interval above. Set, it replaces the
    #: interval for this step (the start-up line says so); each slot is one
    #: slot run (`MY_PA_INGEST_SLOT_*`), and one runs at start. Invalid
    #: refuses to start.
    communications_ingest_poll_at: str = ""
    #: Communications read switch (communications contract section 16, WP4
    #: ruling D7), env `MY_PA_COMMUNICATIONS_ENABLED`. Default off. On, the
    #: `communications.search`, `communications.read` and
    #: `communications.coverage` reads are served (their MCP wiring is WP4-S5);
    #: off, they are withheld and answer the standard disabled refusal. It
    #: changes no row by being set.
    communications_enabled: bool = False
    #: The identifier extractor version the communications reads match and
    #: normalize queries with (WP4 rulings D3, R10), env
    #: `MY_PA_COMMUNICATIONS_IDENTIFIER_VERSION`. Default
    #: `comms_identifiers_v2`, the version ingestion and rederive write.
    #: `comms_identifiers_v1` is a documented rollback lever: it answers only
    #: for messages that still carry v1 rows (nothing is pruned in WP4, ruling R4).
    communications_identifier_version: Literal["comms_identifiers_v1", "comms_identifiers_v2"] = (
        "comms_identifiers_v2"
    )
    #: The owner's automated senders (WP5-2 V2-2), env
    #: `MY_PA_COMMUNICATIONS_AUTOMATED_SENDERS`: comma-separated exact email
    #: addresses, at most 50, each a syntactically valid ASCII address,
    #: case-folded. Default empty (no message is automated). A message from one
    #: sorts after every other in `meetings.context.read` (demoted, never
    #: hidden); `communications.search` is unchanged. An invalid value refuses
    #: to start; the error never names an address.
    communications_automated_senders: str = Field(default="", repr=False)
    #: Project-reports ingestion poll switch (WP3P ruling D5), env
    #: `MY_PA_PROJECT_REPORTS_INGEST_ENABLED`. Default off. On, the `cycles`
    #: plane runs its own step (`project_reports_ingest`, under its own lock):
    #: one stability-gated poll of every enabled project-report source, then
    #: the bounded re-derivation sweep (ruling D9). Any one of the cycles
    #: switches starts the plane. It withholds no capability and changes no
    #: row by being set.
    project_reports_ingest_enabled: bool = False
    #: The project-reports step's interval in seconds, env
    #: `MY_PA_PROJECT_REPORTS_INGEST_POLL_SECONDS` (900 by default, 60..86,400).
    project_reports_ingest_poll_seconds: int = Field(default=900, ge=60, le=86_400)
    #: The project-reports step's fixed daily slots, env
    #: `MY_PA_PROJECT_REPORTS_INGEST_POLL_AT`, exactly as
    #: `communications_ingest_poll_at` (WP-POLLSCHED ruling S-1).
    project_reports_ingest_poll_at: str = ""
    #: In a slot run, the wait before a confirming poll while the last poll
    #: left a file `skipped_unstable` or `skipped_changing` (ruling S-2), env
    #: `MY_PA_INGEST_SLOT_SETTLE_SECONDS`, 5..600, default 60. A minimum: the
    #: confirm runs on the first scheduler poll at or after it.
    ingest_slot_settle_seconds: int = Field(default=60, ge=5, le=600)
    #: The most confirming polls one slot run makes (ruling S-2), env
    #: `MY_PA_INGEST_SLOT_MAX_CONFIRMS`, 1..20, default 5. A file still
    #: changing after them is left for the next slot.
    ingest_slot_max_confirms: int = Field(default=5, ge=1, le=20)
    #: Project-report read switch (WP4P-W1 design section 2.9), env
    #: `MY_PA_PROJECT_REPORTS_ENABLED`. Default off. On, the five
    #: `project_reports.*` reads are served; off, they are withheld and answer
    #: the standard disabled refusal. Independent of the ingest switch: reads
    #: may run over a frozen store, and ingest may run with reads off. It
    #: changes no row by being set.
    project_reports_enabled: bool = False
    #: KLP-WP-04 (R6 section 3.4, KLP-AC-019). The exact OAuth client ids bound
    #: as Knowledge discovery clients. Compared exactly, never by prefix; empty --
    #: the default -- binds no client, so `knowledge.assertions.submit` and
    #: `knowledge.discovery.checkpoint` are refused to everyone. A bound client
    #: is overlaid with exactly its discovery profile
    #: (`bootstrap.knowledge_discovery_profiles`).
    knowledge_discovery_oauth_client_ids: str = ""
    #: KLP-WP-04 (R6 section 3.4). The exact OAuth client ids bound as Knowledge
    #: operator-review clients (`knowledge-operator-review-v1`). Empty by default;
    #: populating it is operator decision KLP-OD-005. Empty means no client is
    #: ever `remote_operator_attested`.
    knowledge_operator_review_oauth_client_ids: str = ""
    #: KLP Step 8. The exact OAuth client ids bound as Knowledge Manager clients.
    #: Compared exactly, never by prefix; empty -- the default -- binds no client.
    #: A Knowledge Manager stays an ordinary broad ChatLLM client and is *not*
    #: narrowed to a profile: its overlay is additive
    #: (`bootstrap.knowledge_discovery_profiles`), so it keeps every grant it
    #: holds, may hold `knowledge.assertions.submit` and
    #: `knowledge.discovery.checkpoint` when granted, passes the service-side
    #: submit/checkpoint gate, and decides Knowledge Review cases as
    #: `remote_operator_attested`. It may overlap the ChatLLM gateway allowlist
    #: but never the discovery or operator-review allowlists, and a non-empty
    #: list requires the checkpoint signing key below.
    knowledge_manager_oauth_client_ids: str = ""
    #: KLP-WP-04 (R6 section 7, KLP-AC-126). The HMAC-SHA256 key sealing every
    #: discovery checkpoint envelope, 32-128 UTF-8 bytes, required whenever the
    #: discovery or Knowledge Manager allowlist is non-empty. Never rendered
    #: (`repr=False`); precedent `goodnotes_pull_cursor_signing_key`.
    knowledge_checkpoint_signing_key: str = Field(default="", repr=False)
    #: KLP-WP-04 (R6 section 7, KLP-AC-155). The seal version every new envelope
    #: carries; an envelope sealed under any other version is unverifiable. An
    #: operator increments it together with a new key (seal rotation).
    knowledge_checkpoint_seal_version: int = Field(default=1, ge=1, le=32767)
    #: Process-local gate for governed identity merge and split (WP-RI-06). Default
    #: off, and it requires **both** switches above it: identity correction is
    #: unavailable unless every lower gate is enabled (operator §18). `_check`
    #: ends the process rather than resolving a contradiction, exactly as the
    #: write switch does.
    #:
    #: A third switch rather than a reuse of the write switch, because the two
    #: admit different things. The write switch gates all thirty-eight Entity
    #: writes; the eighteen Phase A writes each change one record of one entity
    #: and are reversible by their own inverse. This additionally publishes
    #: merge and split preview/apply pairs: merge collapses up to eleven identities
    #: into one and reparents every child they own, while split restores the
    #: recorded inverse. Remotely both pairs still require the exact
    #: server-resolved `remote.operator` durable capability set. An operator who
    #: wants entity authoring should not have to accept identity correction.
    #:
    #: **Off is fail-closed on every transport.**
    #: `ApplicationService.available_capabilities` subtracts
    #: `_IDENTITY_CORRECTION_CAPABILITIES`, which is what `capabilities.get` and
    #: the MCP tool list read, and all four handlers ask again through
    #: `_identity_correction_plane()` because the HTTP transport routes by path
    #: segment straight into `_HANDLERS` and consults neither. Every merge/split
    #: preview/apply capability is operator-only as well, so the flag is the
    #: *second* of two independent gates rather than the only one.
    relationship_identity_correction_enabled: bool = False
    goodnotes_self_improving_optimizer_enabled: bool = False
    goodnotes_pull_enabled: bool = False
    goodnotes_pull_cursor_signing_key: str = Field(default="", repr=False)
    goodnotes_pull_assignment_lease_seconds: int = Field(default=900, ge=60, le=86400)
    goodnotes_rollout_stage: GoodNotesRolloutStage = GoodNotesRolloutStage.OBSERVE_ONLY
    remote_mcp_public_host: str = ""
    #: Isolated GSQS ChatLLM remote-eval MCP process. Not production MCP.
    #:
    #: **Off by default.** An unconfigured process serves `/healthz` only; `/mcp`
    #: is 404 and `/readyz` is 503. Enabling it is an operator act on a separate
    #: process (`apps/gsqs_remote_eval.py`) and does not publish production MCP,
    #: mutate source systems, or admit Phase C.
    #:
    #: **`state_root` is empty by default on purpose.** The intended NAS path is
    #: `/srv/my-pa/gsqs-remote-eval` and is documented on the entrypoint, not
    #: implicit here. Tests must override to a temporary directory and must never
    #: use `/srv`. When the switch is on, an empty root fails closed.
    #:
    #: **Live OAuth secrets are not required to parse Settings while disabled.**
    #: The evaluation audience defaults to the public resource URL; it is not a
    #: credential. Production `oauth_operator_secret` remains the remote-MCP
    #: secret and is not reused here. Enabling requires a dedicated
    #: `gsqs_remote_eval_oauth_operator_secret`; it must not equal the
    #: production secret when both are set.
    gsqs_remote_eval_enabled: bool = False
    gsqs_remote_eval_public_origin: str = ""
    gsqs_remote_eval_port: int = Field(default=8767, ge=1, le=65535)
    gsqs_remote_eval_state_root: str = ""
    gsqs_remote_eval_session_ttl_seconds: int = Field(default=259200, ge=3600, le=259200)
    gsqs_remote_eval_lease_seconds: int = Field(default=3600, ge=900, le=7200)
    gsqs_remote_eval_retention_seconds: int = Field(default=1_209_600, gt=0)
    gsqs_remote_eval_max_image_bytes: int = Field(default=8_388_608, gt=0)
    gsqs_remote_eval_max_result_bytes: int = Field(default=1_048_576, gt=0)
    gsqs_remote_eval_max_concurrency: int = Field(default=1, ge=1, le=1)
    gsqs_remote_eval_oauth_scope: str = "my-pa.gsqs.evaluate"
    gsqs_remote_eval_allowed_origins: str = ""
    gsqs_remote_eval_oauth_audience: str = "https://my-pa-gsqs.bobby-fetting.me/mcp"
    gsqs_remote_eval_oauth_operator_secret: str = Field(default="", repr=False)
    #: Connected-MCP B0 workflow state root. Empty refuses `gsqs.start` /
    #: `gsqs.status`. Not a source root, not a managed-document root, and not
    #: the isolated GSQS remote-eval spool.
    gsqs_b0_workflow_root: str = ""
    #: Legacy Entra verifier inputs remain available only to the dormant
    #: `auth_mode=entra` path. Remote MCP never reads them.
    oauth_issuer: str = Field(default="", repr=False)
    oauth_audience: str = Field(default="", repr=False)
    oauth_jwks_uri: str = Field(default="", repr=False)
    oauth_tenant_id: str = Field(default="", repr=False)
    oauth_authorization_server: str = Field(default="", repr=False)
    oauth_scopes: str = ""
    oauth_operator_secret: str = Field(default="", repr=False)
    #: Which registered capture client this MCP process serves as, or empty for
    #: none (WP-28).
    #:
    #: **Empty is the default and means what it says: no client is bound**, which
    #: is every process this build has ever run. Setting it binds the surface to a
    #: row in `knowledge.capture_clients` — the registry WP-10 built and the same
    #: one `revoke_client` writes to — and the composition root refuses to serve
    #: when that row is absent or revoked. So revoking a client through the
    #: existing operator path withdraws this surface at the next start, with no
    #: second registry and no second revocation vocabulary.
    #:
    #: **It is an identifier and never a secret.** A client identifier is public
    #: to whoever holds it; the secret digest stays in the database and this
    #: process neither reads nor presents one, because stdio carries no
    #: credential (`D-30`). Binding is therefore *identification* and not
    #: authentication, and the module docstring of `bootstrap.gateway` says so
    #: where an operator reads it. Authenticating an external MCP client requires
    #: an ingress that does not exist (EXT-07/EXT-08).
    mcp_client_id: str = ""
    gateway_bind_mode: GatewayBindMode = GatewayBindMode.LOOPBACK
    remote_ingress_enabled: bool = False
    apple_ingress_enabled: bool = False
    #: WebAuthn relying party. Empty rp_id disables ceremony routes (fail closed
    #: at the handler) so an unconfigured process still serves the rest of the
    #: gateway. Origins are exact, comma- or space-separated; wildcards refused.
    webauthn_rp_id: str = ""
    webauthn_rp_name: str = "my-pa"
    webauthn_allowed_origins: str = ""
    webauthn_bff_secret: str = Field(default="", repr=False)
    session_service_secret: str = Field(default="", repr=False)
    redaction_enabled: bool = True
    contract_strict_mode: bool = True
    max_page_size: int = Field(default=200, gt=0, le=1000)
    default_page_size: int = Field(default=50, gt=0, le=1000)
    max_fetch_bytes: int = Field(default=8 * 1024 * 1024, gt=0, le=MAX_FETCH_BYTES_CEILING)
    max_enrollment_depth: int = Field(default=0, ge=0, le=MAX_ENROLLMENT_DEPTH)
    #: `repr=False` because this is the one field that can hold a password, and
    #: `repr` is where it escaped. Pydantic's generated `repr` — which `str` also
    #: uses — printed every field's value, so `Settings(… database_url='…')`
    #: appeared verbatim wherever a `Settings` object was rendered. The channel
    #: that made it more than theoretical is the test suite: pytest's assertion
    #: rewriting prints the `repr` of every operand in a failing comparison, so
    #: one unrelated failing assertion holding a `Settings` would have put a live
    #: DSN into CI output, which `SECURITY.md` treats as disclosure regardless of
    #: how it got there.
    #:
    #: Deliberately not `SecretStr`. That would change the field's type and every
    #: consumer would have to unwrap it — a far wider change than the disclosure
    #: warrants. `repr=False` closes `repr` and `str` and touches nothing else.
    #: It does **not** close `model_dump`/`model_dump_json`, which are asked for
    #: explicitly rather than reached by accident. Pydantic's own
    #: `ValidationError` rendering was the other way out and is closed in
    #: `load_settings`, which raises outside its `except` block; see the module
    #: docstring and the tests.
    database_url: str = Field(repr=False)

    def communications_automated_sender_addresses(self) -> tuple[str, ...]:
        """The automated senders, case-folded, distinct and sorted (validated at load)."""
        return parse_automated_senders(self.communications_automated_senders)

    def mcp_database_ro_clients(self) -> frozenset[str]:
        return frozenset(_split_allowlist(self.mcp_database_ro_client_ids))

    def mcp_database_rw_clients(self) -> frozenset[str]:
        return frozenset(_split_allowlist(self.mcp_database_rw_client_ids))

    def mcp_database_profile_opt_in_set(self) -> frozenset[str]:
        """The opted-in capability names (S3.1 section 7.11); empty by default."""
        return frozenset(_split_allowlist(self.mcp_database_profile_opt_ins))

    def gateway_bind_host(self) -> str:
        """Return the only address admitted for the selected deployment boundary."""
        return (
            "0.0.0.0"  # noqa: S104 - container namespace only; no host publication
            if self.gateway_bind_mode is GatewayBindMode.CONTAINER
            else "127.0.0.1"
        )

    def managed_documents_are_composed(self) -> bool:
        """Whether the managed-document plane is composed.

        True only when a managed root is configured. Callers that only need this
        boolean must not read the path: the path reaches only store constructors,
        where containment and source-root refusal live.
        """
        return bool(self.managed_document_root.strip())

    def files_workspace_is_composed(self) -> bool:
        """Whether the files workspace plane is composed (contract section 9).

        True only when a workspace root is configured. Like
        `managed_documents_are_composed`, callers needing only the boolean must
        not read the path: it reaches only the store constructor.
        """
        return bool(self.files_workspace_root.strip() or self.files_workspaces.strip())

    def files_workspace_configs(self) -> tuple[WorkspaceConfig, ...]:
        """The configured workspaces (contract section 18.1), empty when the plane is absent.

        `MY_PA_FILES_WORKSPACES` when set; otherwise the single `direct`
        workspace of `MY_PA_FILES_WORKSPACE_ROOT`/`_ID` with the global limits
        (backward compatible). Validated once by the model validator.
        """
        if self.files_workspaces.strip():
            return parse_workspaces(
                self.files_workspaces,
                default_max_upload_bytes=self.files_max_upload_bytes,
                default_disk_reserve_bytes=self.files_disk_reserve_bytes,
            )
        root = self.files_workspace_root.strip()
        if not root:
            return ()
        return (
            WorkspaceConfig(
                workspace_id=self.files_workspace_id,
                root=root,
                write_mode=WriteMode.DIRECT,
                max_upload_bytes=self.files_max_upload_bytes,
                disk_reserve_bytes=self.files_disk_reserve_bytes,
            ),
        )

    def files_apply_root_map(self) -> dict[str, str]:
        """Contract section 18.5: alias to apply mount, for the operator apply command only."""
        return parse_apply_roots(self.files_apply_roots)

    #: The single parse of `database_url`, produced by validation and handed on
    #: unchanged. Private because it is not configuration an operator supplies
    #: and must not become a second place a URL can enter from.
    _parsed_database_url: URL = PrivateAttr()

    def _check_meeting_notebooks(self) -> None:
        """WP-RMNB N6: absolute, clean cloud folders always; the rest when the step is on."""
        for env, folder in (
            ("MY_PA_MEETING_NOTEBOOKS_REMOTE_FOLDER", self.meeting_notebooks_remote_folder),
            ("MY_PA_MEETING_NOTEBOOKS_STANDUP_FOLDER", self.meeting_notebooks_standup_folder),
        ):
            parts = folder[1:].split("/") if folder.startswith("/") else []
            if (
                not parts
                or any(part in ("", ".", "..") or part != part.strip() for part in parts)
                or any(ord(char) < 32 or ord(char) == 127 for char in folder)
                or len(folder) > 512
            ):
                raise SettingsError(f"{env} must be an absolute cloud folder such as /TBR/Meetings")
        if not self.meeting_notebooks_enabled:
            return
        config = self.meeting_notebooks_rmapi_config
        if not config or not config.startswith("/") or "\x00" in config:
            raise SettingsError(
                "MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG must be an absolute path when enabled"
            )
        if self.meeting_notebooks_workspace_id not in {
            workspace.workspace_id for workspace in self.files_workspace_configs()
        }:
            raise SettingsError(
                "MY_PA_MEETING_NOTEBOOKS_WORKSPACE_ID names no configured files workspace"
            )

    def _check_daily_start(self) -> None:
        """The step that starts the briefing: a first day and clean folders, or no start."""
        if not self.daily_start_enabled:
            return
        if self.daily_start_first_day is None:
            raise SettingsError("MY_PA_DAILY_START_FIRST_DAY is required when enabled")
        try:
            self.daily_start_window()
        except ValueError as error:
            raise SettingsError(f"MY_PA_DAILY_START_EARLIEST, _LATEST: {error}") from None
        if not self.daily_start_families_without() <= MAY_BE_MISSING:
            raise SettingsError("MY_PA_DAILY_START_WITHOUT names only: calendar, measures")
        for env, path in (
            ("MY_PA_REPORT_NOTEBOOKS_DAYS_ROOT", self.report_notebooks_days_root),
            ("MY_PA_DAILY_START_RESEARCH_ROOT", self.daily_start_research_root),
            ("MY_PA_DAILY_START_CALENDAR_ROOT", self.daily_start_calendar_root),
            # Empty is a choice: attachments are not looked at.
            ("MY_PA_DAILY_START_ATTACHMENTS_ROOT", self.daily_start_attachments_root or "none"),
        ):
            if len(path) > 500 or any(
                part in ("", ".", "..") or part != part.strip() or not part.isprintable()
                for part in path.split("/")
            ):
                raise SettingsError(f"{env} must be a clean path when enabled")
        if self.meeting_notebooks_workspace_id not in {
            workspace.workspace_id for workspace in self.files_workspace_configs()
        }:
            raise SettingsError(
                "MY_PA_MEETING_NOTEBOOKS_WORKSPACE_ID names no configured files workspace"
            )

    def daily_start_families_without(self) -> frozenset[str]:
        said = self.daily_start_without
        return frozenset(one.strip() for one in said.split(",")) if said.strip() else frozenset()

    def daily_start_window(self) -> Window:
        """`ValueError`: these are no two times at which a day can start."""
        said = [parse_poll_at(one) for one in (self.daily_start_earliest, self.daily_start_latest)]
        if [len(one) for one in said] != [1, 1]:
            raise ValueError("one time of day each, as HH:MM")
        return Window(said[0][0], said[1][0])

    def _check_report_notebooks(self) -> None:
        """The daily report notebook step: everything it needs named, or it does not start."""
        if not self.report_notebooks_enabled:
            return
        folder, root = self.report_notebooks_remote_folder, self.report_notebooks_days_root
        for env, path in (
            ("MY_PA_REPORT_NOTEBOOKS_REMOTE_FOLDER", folder.removeprefix("/")),
            ("MY_PA_REPORT_NOTEBOOKS_DAYS_ROOT", root),
        ):
            if len(path) > 500 or any(
                part in ("", ".", "..") or part != part.strip() or not part.isprintable()
                for part in path.split("/")
            ):
                raise SettingsError(f"{env} must be a clean path when enabled")
        if not folder.startswith("/"):
            raise SettingsError("MY_PA_REPORT_NOTEBOOKS_REMOTE_FOLDER must start with /")
        if not self.report_notebooks_remote_folder_id:
            raise SettingsError("MY_PA_REPORT_NOTEBOOKS_REMOTE_FOLDER_ID is required when enabled")
        if self.report_notebooks_first_day is None:
            raise SettingsError("MY_PA_REPORT_NOTEBOOKS_FIRST_DAY is required when enabled")
        config = self.meeting_notebooks_rmapi_config
        if not config.startswith("/") or "\x00" in config:
            raise SettingsError(
                "MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG must be an absolute path when enabled"
            )
        if self.meeting_notebooks_workspace_id not in {
            workspace.workspace_id for workspace in self.files_workspace_configs()
        }:
            raise SettingsError(
                "MY_PA_MEETING_NOTEBOOKS_WORKSPACE_ID names no configured files workspace"
            )

    def _check_notebook_reads(self) -> None:
        """WP-RMNT-1: the delivery step's credential and workspace when the pull is on."""
        if not (self.notebook_reads_enabled or self.report_notebook_reads_enabled):
            return
        config = self.meeting_notebooks_rmapi_config
        if not config or not config.startswith("/") or "\x00" in config:
            raise SettingsError(
                "MY_PA_NOTEBOOK_READS_ENABLED and MY_PA_REPORT_NOTEBOOK_READS_ENABLED need "
                "MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG as an absolute path"
            )
        if self.meeting_notebooks_workspace_id not in {
            workspace.workspace_id for workspace in self.files_workspace_configs()
        }:
            raise SettingsError(
                "MY_PA_MEETING_NOTEBOOKS_WORKSPACE_ID names no configured files workspace"
            )

    def _check_notebook_writes(self) -> None:
        """WP-RMNT-2: the delivery step's credential and an absolute archive folder."""
        if not (self.notebook_append_enabled or self.notebook_summary_insert_enabled):
            return
        config = self.meeting_notebooks_rmapi_config
        if not config or not config.startswith("/") or "\x00" in config:
            raise SettingsError(
                "MY_PA_NOTEBOOK_APPEND_ENABLED and MY_PA_NOTEBOOK_SUMMARY_INSERT_ENABLED need "
                "MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG as an absolute path"
            )
        folder = self.notebook_summary_archive_folder
        if (
            not folder.startswith("/")
            or folder.endswith("/")
            or any(part in ("", ".", "..") for part in folder[1:].split("/"))
            or any(ord(char) < 32 for char in folder)
        ):
            raise SettingsError("MY_PA_NOTEBOOK_SUMMARY_ARCHIVE_FOLDER must be an absolute folder")
        if self.notebook_writes_run_budget_s <= self.meeting_notebooks_rmapi_timeout_s:
            raise SettingsError(
                "MY_PA_NOTEBOOK_WRITES_RUN_BUDGET_S must exceed "
                "MY_PA_MEETING_NOTEBOOKS_RMAPI_TIMEOUT_S: an insert keeps one upload's "
                "timeout in reserve before it moves anything"
            )

    def prep_dispatch_excluded(self) -> EligibilityRules:
        """The standing exclusions. Refuses when they were not stated, or not exactly."""
        found = None
        try:
            stated = json.loads(self.prep_dispatch_exclusions)
            titles, series = stated.pop("titles"), stated.pop("series_titles")
            ids, dated = stated.pop("series_ids", []), stated.pop("on_dates", [])
            if (
                not stated
                and all(isinstance(part, list) for part in (titles, series, ids, dated))
                and all(name and name == " ".join(name.split()) for name in (*titles, *series))
                and all(re.fullmatch(r"mser_[A-Za-z0-9]{8,64}", key) for key in ids)
                and all(re.fullmatch(r"mtg_[A-Za-z0-9]{8,64}", key) for _, key in dated)
            ):
                found = EligibilityRules(
                    excluded_titles=frozenset(titles),
                    excluded_series_titles=frozenset(series),
                    excluded_series_ids=frozenset(ids),
                    excluded_on=frozenset((date.fromisoformat(day), key) for day, key in dated),
                )
        except (ValueError, KeyError, TypeError, AttributeError):
            found = None
        if found is None:
            # The text itself never leaves: it names real Meetings.
            raise SettingsError(
                "MY_PA_PREP_DISPATCH_EXCLUSIONS must be a JSON object with the lists "
                "'titles' and 'series_titles', each name without surplus spaces, and if "
                "wanted 'series_ids' and 'on_dates' (pairs of a date and a Meeting id)"
            )
        return found

    def _check_prep_dispatch_report(self) -> None:
        if (
            self.prep_dispatch_report_enabled
            or self.prep_dispatch_enabled
            or self.prep_dispatch_exclusions
        ):
            self.prep_dispatch_excluded()

    @property
    def prep_enrolls_all(self) -> bool:
        return self.prep_enrolled_series_ids == "all"

    def prep_enrolled_series(self) -> frozenset[str]:
        """The series that are named, or an error when the list is not one. None are named when
        all are wished for (`prep_enrolls_all`)."""
        if not self.prep_enrolled_series_ids or self.prep_enrolls_all:
            return frozenset()
        ids = self.prep_enrolled_series_ids.split(",")
        if len(set(ids)) != len(ids) or not all(
            re.fullmatch(r"mser_[A-Za-z0-9]{8,64}", one) for one in ids
        ):
            raise SettingsError(
                "MY_PA_PREP_ENROLLED_SERIES_IDS must be `all`, or different mser_... ids, "
                "separated by commas without spaces"
            )
        return frozenset(ids)

    def _check_prep_notebooks(self) -> None:
        """MPI-DDEP SI-02: everything a switch needs is named, or nothing starts."""
        enrolled = self.prep_enrolled_series()
        if self.prep_dispatch_enabled and not (enrolled or self.prep_enrolls_all):
            raise SettingsError("MY_PA_PREP_DISPATCH_ENABLED needs MY_PA_PREP_ENROLLED_SERIES_IDS")
        if self.prep_enrolls_all and not self.meeting_notebooks_standup_series_id:
            # Else nobody could tell the standup, and it would get updates like the others.
            raise SettingsError(
                "MY_PA_PREP_ENROLLED_SERIES_IDS=all needs MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID"
            )
        if self.prep_research_logins_dir and not self.prep_research_logins_dir.startswith("/"):
            raise SettingsError("MY_PA_PREP_RESEARCH_LOGINS_DIR must be an absolute path")
        self._check_prep_wake()
        self._check_research_exchange()
        if not self.notebook_editions_enabled:
            return
        if not self.prep_dispatch_enabled:
            raise SettingsError("MY_PA_NOTEBOOK_EDITIONS_ENABLED needs MY_PA_PREP_DISPATCH_ENABLED")
        for env, path in (
            ("MY_PA_NOTEBOOK_EDITIONS_FOLDER", self.notebook_editions_folder),
            ("MY_PA_NOTEBOOK_EDITIONS_ATTEMPTS_DIR", self.notebook_editions_attempts_dir),
        ):
            parts = path[1:].split("/")
            if (
                not path.startswith("/")
                or len(path) > 500
                or any(
                    part in ("", ".", "..") or part != part.strip() or not part.isprintable()
                    for part in parts
                )
            ):
                raise SettingsError(f"{env} must be a clean absolute path when enabled")
        older = {self.meeting_notebooks_remote_folder, self.report_notebooks_remote_folder}
        if self.notebook_editions_folder in older:
            raise SettingsError("MY_PA_NOTEBOOK_EDITIONS_FOLDER must be a folder of its own")
        if not self.notebook_editions_folder_id or not self.notebook_editions_attempts_store_id:
            raise SettingsError(
                "MY_PA_NOTEBOOK_EDITIONS_ENABLED needs MY_PA_NOTEBOOK_EDITIONS_FOLDER_ID and "
                "MY_PA_NOTEBOOK_EDITIONS_ATTEMPTS_STORE_ID"
            )
        config = self.meeting_notebooks_rmapi_config
        if not config.startswith("/") or "\x00" in config:
            raise SettingsError(
                "MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG must be an absolute path when enabled"
            )
        if self.meeting_notebooks_workspace_id not in {
            workspace.workspace_id for workspace in self.files_workspace_configs()
        }:
            raise SettingsError(
                "MY_PA_MEETING_NOTEBOOKS_WORKSPACE_ID names no configured files workspace"
            )

    def _check_research_exchange(self) -> None:
        # The folder without the switch: what is in it is still erased in time.
        if not (self.research_exchange_enabled or self.research_exchange_folder):
            return
        if self.research_exchange_enabled and not (
            self.prep_dispatch_enabled and self.prep_wake_enabled
        ):
            raise SettingsError(
                "MY_PA_RESEARCH_EXCHANGE_ENABLED needs MY_PA_PREP_DISPATCH_ENABLED and "
                "MY_PA_PREP_WAKE_ENABLED"
            )
        try:
            parse_path(self.research_exchange_folder, "research_exchange_folder")
        except FilesDomainError:
            raise SettingsError(
                "MY_PA_RESEARCH_EXCHANGE_FOLDER must be a relative files-workspace path"
            ) from None
        if self.meeting_notebooks_workspace_id not in {
            config.workspace_id for config in self.files_workspace_configs()
        }:
            raise SettingsError(
                "MY_PA_MEETING_NOTEBOOKS_WORKSPACE_ID names no configured files workspace"
            )

    def _check_prep_wake(self) -> None:
        if not (self.prep_wake_enabled or self.daily_start_enabled):
            return
        switch = (
            "MY_PA_PREP_WAKE_ENABLED" if self.prep_wake_enabled else "MY_PA_DAILY_START_ENABLED"
        )
        for env, value in (
            ("MY_PA_PREP_WAKE_HOST", self.prep_wake_host),
            ("MY_PA_PREP_WAKE_SENDER", self.prep_wake_sender),
            ("MY_PA_PREP_WAKE_RECIPIENT", self.prep_wake_recipient),
        ):
            if not value.strip():
                raise SettingsError(f"{switch} needs {env}")
        if not self.prep_wake_password_file.startswith("/"):
            raise SettingsError("MY_PA_PREP_WAKE_PASSWORD_FILE must be an absolute path")
        try:
            self.prep_wake_account()
        except ValueError as error:
            raise SettingsError(
                f"MY_PA_PREP_WAKE_HOST, _SENDER, _RECIPIENT or _USERNAME: {error}"
            ) from None

    def prep_wake_account(self) -> WakeMailAccount:
        """`ValueError`: no such account can wake anybody."""
        return WakeMailAccount(
            host=self.prep_wake_host,
            port=self.prep_wake_port,
            sender=self.prep_wake_sender,
            recipient=self.prep_wake_recipient,
            username=self.prep_wake_username or self.prep_wake_sender,
            password_file=Path(self.prep_wake_password_file),
        )

    def _check_standup_snapshots(self) -> None:
        """WP-SUS-1: a well-formed prefix always; a configured workspace when the step is on."""
        try:
            parse_path(self.standup_snapshots_prefix, "standup_snapshots_prefix")
        except FilesDomainError:
            raise SettingsError(
                "MY_PA_STANDUP_SNAPSHOTS_PREFIX must be a relative files-workspace path"
            ) from None
        if self.standup_snapshots_enabled and self.standup_snapshots_workspace_id not in {
            config.workspace_id for config in self.files_workspace_configs()
        }:
            raise SettingsError(
                "MY_PA_STANDUP_SNAPSHOTS_WORKSPACE_ID names no configured files workspace"
            )

    def _check_standup_signals(self) -> None:
        """WP-SUS-2: a well-formed prefix and project map; a workspace when the pass is on."""
        try:
            parse_path(self.standup_signals_notebook_prefix, "standup_signals_notebook_prefix")
        except FilesDomainError:
            raise SettingsError(
                "MY_PA_STANDUP_SIGNALS_NOTEBOOK_PREFIX must be a relative files-workspace path"
            ) from None
        try:
            parse_project_map(self.standup_signals_project_map)
        except ValueError:
            raise SettingsError(
                "MY_PA_STANDUP_SIGNALS_PROJECT_MAP must be Label=term|term;Label=term"
            ) from None
        if self.standup_signals_enabled and self.standup_signals_workspace_id not in {
            config.workspace_id for config in self.files_workspace_configs()
        }:
            raise SettingsError(
                "MY_PA_STANDUP_SIGNALS_WORKSPACE_ID names no configured files workspace"
            )

    def _check_meeting_transcripts(self) -> None:
        """PREPLOOP WP1: a well-formed prefix, and an attach source that names a workspace."""
        try:
            parse_path(self.meeting_transcripts_prefix, "meeting_transcripts_prefix")
        except FilesDomainError:
            raise SettingsError(
                "MY_PA_MEETING_TRANSCRIPTS_PREFIX must be a relative files-workspace path"
            ) from None
        workspace_id = self.meeting_transcripts_workspace_id
        if workspace_id and workspace_id not in {
            config.workspace_id for config in self.files_workspace_configs()
        }:
            raise SettingsError(
                "MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID names no configured files workspace"
            )
        # FFX: the retry step attaches through that source, and reads `state.json` in it.
        if self.transcript_retry_enabled and not workspace_id:
            raise SettingsError(
                "MY_PA_TRANSCRIPT_RETRY_ENABLED needs MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID"
            )
        if self.transcript_retry_plaud_state:
            try:
                parse_path(self.transcript_retry_plaud_state, "transcript_retry_plaud_state")
            except FilesDomainError:
                raise SettingsError(
                    "MY_PA_TRANSCRIPT_RETRY_PLAUD_STATE must be a relative files-workspace path"
                ) from None

    def files_publication_observer_assignments(self) -> tuple[ObserverAssignment, ...]:
        """BWFP WP7: `MY_PA_FILES_PUBLICATION_OBSERVERS`, one observer to a row."""
        return parse_observers(self.files_publication_observers)

    def _check_files_workspaces(self) -> None:
        """Contract section 18.1: one source of truth, a well-formed list, known apply aliases."""
        if self.files_workspaces.strip() and self.files_workspace_root.strip():
            raise SettingsError(
                "MY_PA_FILES_WORKSPACES and MY_PA_FILES_WORKSPACE_ROOT are mutually exclusive"
            )
        try:
            configs = self.files_workspace_configs()
            apply_roots = self.files_apply_root_map()
        except WorkspaceConfigError as error:
            raise SettingsError(
                f"MY_PA_FILES_WORKSPACES or MY_PA_FILES_APPLY_ROOTS: {error}"
            ) from None
        if self.files_sdcr_policy_file.strip() and not any(
            config.workspace_id == "mcp" and config.write_mode is WriteMode.DIRECT
            for config in configs
        ):
            raise SettingsError("MY_PA_FILES_SDCR_POLICY_FILE requires direct mcp workspace")
        approval = {
            config.workspace_id for config in configs if config.write_mode is WriteMode.APPROVAL
        }
        if not set(apply_roots) <= approval:
            raise SettingsError("MY_PA_FILES_APPLY_ROOTS names only approval workspaces")
        if self.files_publication_enabled and not configs:
            raise SettingsError("MY_PA_FILES_PUBLICATION_ENABLED requires a files workspace")
        if self.files_publication_admitting and not self.files_publication_enabled:
            raise SettingsError(
                "MY_PA_FILES_PUBLICATION_ADMITTING requires MY_PA_FILES_PUBLICATION_ENABLED"
            )
        try:
            observers = self.files_publication_observer_assignments()
        except WorkspaceConfigError as error:
            raise SettingsError(f"MY_PA_FILES_PUBLICATION_OBSERVERS: {error}") from None
        clients = {config.workspace_id: config.clients for config in configs}
        for each in observers:
            admitted = clients.get(each.workspace_id, frozenset())
            if admitted is not None and not (
                {each.creator_client_id, each.observer_client_id} <= admitted
            ):
                raise SettingsError(
                    "MY_PA_FILES_PUBLICATION_OBSERVERS names only configured workspaces, and "
                    "clients they admit"
                )

    @field_validator("pdi_extraction_password_file", mode="before")
    @classmethod
    def _blank_password_file_is_unset(cls, value: object) -> object:
        """WP-PDI-22: `MY_PA_PDI_EXTRACTION_PASSWORD_FILE=` (empty or blank) is unset,
        as an empty scratch directory is: an overlay line left empty never stops
        the settings from loading."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("local_model_url", mode="before")
    @classmethod
    def _strip_local_model_url(cls, value: object) -> object:
        """The one place the runtime URL is trimmed: validation and the adapter then
        see the same value, so stray whitespace can never be a silent `unreachable`."""
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _check(self) -> Settings:
        self._parsed_database_url = _parse_database_url(self.database_url)
        if self.local_model_url and not _is_runtime_base_url(self.local_model_url):
            raise SettingsError(
                "MY_PA_LOCAL_MODEL_URL must be an http(s) base URL with a host and no "
                "path, query or credentials"
            )
        if self.local_model_capacity_url and not _is_http_url(self.local_model_capacity_url):
            raise SettingsError(
                "MY_PA_LOCAL_MODEL_CAPACITY_URL must be an http(s) URL with a host and no "
                "query or credentials"
            )
        if self.local_model_enabled and not self.local_model_url:
            raise SettingsError("MY_PA_LOCAL_MODEL_ENABLED requires MY_PA_LOCAL_MODEL_URL")
        if self.standup_signals_enabled and not self.local_model_enabled:
            raise SettingsError("MY_PA_STANDUP_SIGNALS_ENABLED requires MY_PA_LOCAL_MODEL_ENABLED")
        try:
            QuietWindows.parse(self.pdi_quiet_windows, self.pdi_quiet_timezone)
        except ValueError:
            raise SettingsError(
                "MY_PA_PDI_QUIET_WINDOWS must be HH:MM-HH:MM windows, comma separated, in a "
                "known MY_PA_PDI_QUIET_TIMEZONE"
            ) from None
        if self.pdi_semantic_enabled and not self.local_model_enabled:
            raise SettingsError("MY_PA_PDI_SEMANTIC_ENABLED requires MY_PA_LOCAL_MODEL_ENABLED")
        if self.pdi_classification_model_enabled and not self.local_model_enabled:
            raise SettingsError(
                "MY_PA_PDI_CLASSIFICATION_MODEL_ENABLED requires MY_PA_LOCAL_MODEL_ENABLED"
            )
        if not (
            self.pdi_classification_model_first_passages
            <= self.pdi_classification_model_max_passages
        ) or (
            self.pdi_classification_model_max_chars
            < self.pdi_classification_model_max_passage_chars
        ):
            raise SettingsError(
                "MY_PA_PDI_CLASSIFICATION_MODEL_FIRST_PASSAGES must not exceed MAX_PASSAGES, "
                "and MODEL_MAX_CHARS must hold one passage (MODEL_MAX_PASSAGE_CHARS)"
            )
        if self.pdi_enrichment_enabled and not self.local_model_enabled:
            raise SettingsError("MY_PA_PDI_ENRICHMENT_ENABLED requires MY_PA_LOCAL_MODEL_ENABLED")
        if self.pdi_enrichment_max_calls_per_document > self.pdi_enrichment_max_calls:
            raise SettingsError(
                "MY_PA_PDI_ENRICHMENT_MAX_CALLS_PER_DOCUMENT must not exceed "
                "MY_PA_PDI_ENRICHMENT_MAX_CALLS"
            )
        if self.pdi_enrichment_chunk_chars > 2 * self.pdi_enrichment_num_ctx:
            raise SettingsError(
                "MY_PA_PDI_ENRICHMENT_CHUNK_CHARS must fit MY_PA_PDI_ENRICHMENT_NUM_CTX "
                "(at most two characters per token)"
            )
        if self.pdi_enrichment_enabled and (
            self.pdi_enrichment_max_seconds < 2 * self.local_model_timeout_s + 3
        ):
            raise SettingsError(
                "MY_PA_PDI_ENRICHMENT_MAX_SECONDS must hold one call: twice "
                "MY_PA_LOCAL_MODEL_TIMEOUT_S and a probe"
            )
        if self.constraint_semantic_signals_enabled and not self.local_model_enabled:
            raise SettingsError(
                "MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_ENABLED requires MY_PA_LOCAL_MODEL_ENABLED"
            )
        if (
            self.pdi_extraction_document_seconds
            <= self.pdi_extraction_ocr_timeout_seconds + CHILD_MARGIN_SECONDS
        ):
            raise SettingsError(
                "MY_PA_PDI_EXTRACTION_DOCUMENT_SECONDS must exceed "
                "MY_PA_PDI_EXTRACTION_OCR_TIMEOUT_SECONDS plus "
                f"{CHILD_MARGIN_SECONDS:g} s (the last OCR page must end inside it)"
            )
        if (
            self.pdi_extraction_ocr_stall_seconds
            <= self.pdi_extraction_ocr_timeout_seconds + CHILD_MARGIN_SECONDS
        ):
            raise SettingsError(
                "MY_PA_PDI_EXTRACTION_OCR_STALL_SECONDS must exceed "
                "MY_PA_PDI_EXTRACTION_OCR_TIMEOUT_SECONDS plus "
                f"{CHILD_MARGIN_SECONDS:g} s (a command-line recognition does not beat)"
            )
        if (
            self.pdi_extraction_elevated_memory_mb
            and self.pdi_extraction_elevated_memory_mb < self.pdi_extraction_child_memory_mb
        ):
            raise SettingsError(
                "MY_PA_PDI_EXTRACTION_ELEVATED_MEMORY_MB must be 0 (no limit) or at least "
                "MY_PA_PDI_EXTRACTION_CHILD_MEMORY_MB"
            )
        if 0 < self.pdi_extraction_elevated_render_mb < _NORMAL_RENDER_MB:
            raise SettingsError(
                "MY_PA_PDI_EXTRACTION_ELEVATED_RENDER_MB must be 0 (no cap) or at least "
                f"{_NORMAL_RENDER_MB} (the normal image decode budget)"
            )
        if self.pdi_extraction_work_stall_seconds < self.pdi_extraction_ocr_stall_seconds:
            raise SettingsError(
                "MY_PA_PDI_EXTRACTION_WORK_STALL_SECONDS must not be below "
                "MY_PA_PDI_EXTRACTION_OCR_STALL_SECONDS (a render may beat less often)"
            )
        try:
            parse_automated_senders(self.communications_automated_senders)
        except ValueError as error:
            raise SettingsError(f"MY_PA_COMMUNICATIONS_AUTOMATED_SENDERS: {error}") from None
        for env, raw in (
            ("MY_PA_COMMUNICATIONS_INGEST_POLL_AT", self.communications_ingest_poll_at),
            ("MY_PA_PROJECT_REPORTS_INGEST_POLL_AT", self.project_reports_ingest_poll_at),
        ):
            try:
                parse_poll_at(raw)
            except ValueError as error:
                raise SettingsError(f"{env}: {error}") from None
        try:
            parse_self_review_platforms(self.prep_review_self_platforms)
        except ValueError as error:
            raise SettingsError(f"MY_PA_PREP_REVIEW_SELF_PLATFORMS: {error}") from None
        try:
            parse_client_platforms(self.prep_client_platforms)
        except ValueError as error:
            raise SettingsError(f"MY_PA_PREP_CLIENT_PLATFORMS: {error}") from None
        try:
            parse_daily_window(self.prep_extraction_window)
        except ValueError as error:
            raise SettingsError(f"MY_PA_PREP_EXTRACTION_WINDOW: {error}") from None
        if self.prep_grading_enabled and self.prep_grading_max_calls < MAX_GRADE_CHUNKS:
            # B-4: a single-group run needs up to `MAX_GRADE_CHUNKS` calls; an
            # off-hours allowance below that leaves long meetings ungradable.
            raise SettingsError(
                f"MY_PA_PREP_GRADING_MAX_CALLS must be at least {MAX_GRADE_CHUNKS} "
                "(the judge calls of the longest single-group run) when grading is on"
            )
        if self.prep_grading_enabled:
            # PREPLOOP WP4: extraction plus grading share one judge; their
            # worst-case calls per hour, in and out of the window, stay within
            # the cap beside the index step's ~240/h (under ~800/h in all).
            for window, extraction, grading in (
                ("off-hours", self.prep_extraction_max_calls, self.prep_grading_max_calls),
                (
                    "daytime",
                    self.prep_extraction_daytime_max_calls,
                    self.prep_grading_daytime_max_calls,
                ),
            ):
                hourly = extraction * -(
                    -3600 // self.prep_extraction_interval_seconds
                ) + grading * -(-3600 // self.prep_grading_interval_seconds)
                if hourly > PREP_JUDGE_CALLS_PER_HOUR_CAP:
                    raise SettingsError(
                        "MY_PA_PREP_GRADING_MAX_CALLS: prep extraction plus grading may "
                        f"make at most {PREP_JUDGE_CALLS_PER_HOUR_CAP} judge calls per hour "
                        f"({window})"
                    )
        # N-6: a pass must outlast one model call, or its first slow call always
        # overruns the pass and the deadline never bounds anything.
        for env, enabled, seconds in (
            (
                "MY_PA_PREP_EXTRACTION_MAX_SECONDS",
                self.prep_extraction_enabled,
                self.prep_extraction_max_seconds,
            ),
            (
                "MY_PA_PREP_GRADING_MAX_SECONDS",
                self.prep_grading_enabled,
                self.prep_grading_max_seconds,
            ),
            (
                "MY_PA_PREP_LESSONS_MAX_SECONDS",
                self.prep_lessons_enabled,
                self.prep_lessons_max_seconds,
            ),
        ):
            if enabled and seconds <= self.local_model_timeout_s:
                raise SettingsError(
                    f"{env} must exceed MY_PA_LOCAL_MODEL_TIMEOUT_S when its step is on"
                )
        if self.prep_lessons_enabled:
            if self.prep_lessons_max_embeds < MAX_GAP_SUBJECTS:
                raise SettingsError(
                    f"MY_PA_PREP_LESSONS_MAX_EMBEDS must be at least {MAX_GAP_SUBJECTS} "
                    "(the subjects of the largest run) when the step is on"
                )
            per_pass = max(self.prep_lessons_max_embeds, self.prep_lessons_daytime_max_embeds)
            if per_pass * -(-3600 // self.prep_lessons_interval_seconds) > (
                PREP_LESSON_EMBEDS_PER_HOUR_CAP
            ):
                raise SettingsError(
                    "MY_PA_PREP_LESSONS_MAX_EMBEDS: prep lessons may make at most "
                    f"{PREP_LESSON_EMBEDS_PER_HOUR_CAP} embed calls per hour"
                )
        try:
            ZoneInfo(self.prep_extraction_timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise SettingsError("MY_PA_PREP_EXTRACTION_TIMEZONE must be an IANA zone") from None
        try:
            ZoneInfo(self.cycle_scheduler_timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise SettingsError("MY_PA_CYCLE_SCHEDULER_TIMEZONE must be an IANA zone") from None
        for raw_clients in (self.mcp_database_ro_client_ids, self.mcp_database_rw_client_ids):
            if len(_split_allowlist(raw_clients)) != len(set(_split_allowlist(raw_clients))):
                raise SettingsError("MCP database client mappings must not contain duplicates")
        if self.mcp_database_ro_clients() & self.mcp_database_rw_clients():
            raise SettingsError("MCP database client mappings must be disjoint")
        opt_ins = self.mcp_database_profile_opt_in_set()
        if opt_ins and not self.mcp_database_profiles_enabled:
            raise SettingsError("MCP database profile opt-ins require MCP database profiles")
        if not opt_ins <= MCP_PROFILE_OPT_IN_CAPABILITY_NAMES:
            raise SettingsError("MCP database profile opt-ins name only admissible capabilities")
        if self.mcp_database_witness_enabled and not self.mcp_database_profiles_enabled:
            raise SettingsError("MCP database witness requires database profiles")
        if self.mcp_database_profiles_enabled:
            if not self._parsed_database_url.query.keys() <= MCP_DATABASE_TRANSPORT_QUERY_KEYS:
                raise SettingsError(
                    "MCP profiles refuse unreviewed database transport query options"
                )
            if not all(
                (
                    self.mcp_database_ro_password_file,
                    self.mcp_database_rw_password_file,
                    self.mcp_database_expected_cluster_id.isdecimal(),
                )
            ):
                raise SettingsError(
                    "MCP database profiles require two protected files and cluster ID"
                )
            if self.mcp_database_ro_password_file == self.mcp_database_rw_password_file:
                raise SettingsError("MCP database profiles require distinct protected files")
            if self._parsed_database_url.database != "my_pa":
                raise SettingsError("MCP database profiles require the explicit my_pa target")
        if self.goodnotes_pull_enabled:
            key_bytes = self.goodnotes_pull_cursor_signing_key.encode("utf-8")
            if not 32 <= len(key_bytes) <= 128:
                raise SettingsError(
                    "enabled GoodNotes pull requires a cursor signing key of 32 to 128 UTF-8 bytes"
                )
        if (
            not self.chatllm_operator_oauth_client_id_set()
            <= self.chatllm_gateway_oauth_client_id_set()
        ):
            raise SettingsError(
                "MCP_CHATLLM_OPERATOR_OAUTH_CLIENT_IDS must be a subset of "
                "MCP_CHATLLM_GATEWAY_OAUTH_CLIENT_IDS"
            )
        self._check_knowledge_bindings()
        self._check_auth_mode()
        self._check_files_workspaces()
        self._check_meeting_transcripts()
        self._check_meeting_notebooks()
        self._check_report_notebooks()
        self._check_daily_start()
        self._check_notebook_reads()
        self._check_notebook_writes()
        self._check_prep_dispatch_report()
        self._check_prep_notebooks()
        self._check_standup_snapshots()
        self._check_standup_signals()
        if self.remote_mcp_enabled and not all(
            (
                self.oauth_audience.strip(),
                self.oauth_authorization_server.strip(),
                self.oauth_scopes.strip(),
                valid_operator_secret(self.oauth_operator_secret),
                self.remote_mcp_public_host.strip(),
            )
        ):
            raise SettingsError(
                "remote MCP requires its origin OAuth authorization server, audience, scopes, "
                "generated operator secret, and public host"
            )
        if self.remote_mcp_enabled and self.auth_mode is not AuthMode.LOCAL_OPERATOR:
            raise SettingsError("remote MCP requires the canonical local_operator identity mode")
        if self.remote_mcp_enabled:
            issuer = urlsplit(self.oauth_authorization_server)
            resource = urlsplit(self.oauth_audience)
            if (
                issuer.scheme != "https"
                or not issuer.hostname
                or issuer.path not in ("", "/")
                or issuer.query
                or issuer.fragment
                or issuer.username is not None
                or issuer.password is not None
                or resource.scheme != "https"
                or resource.netloc != issuer.netloc
                or resource.path != "/mcp"
                or resource.query
                or resource.fragment
                or self.remote_mcp_public_host != issuer.hostname
            ):
                raise SettingsError(
                    "remote MCP OAuth requires one exact HTTPS public origin and its /mcp resource"
                )
        self._check_gsqs_remote_eval()
        if self.relationship_intelligence_writes_enabled and (
            not self.relationship_intelligence_enabled
        ):
            # Fail closed, and closed in the direction that says what was meant.
            # The alternatives were to serve the writes anyway — which would put
            # thirty-eight identity writes on a process whose operator turned the
            # plane off — or to ignore the variable, which is the shape where an
            # operator sets a switch, sees no error, and believes a surface is
            # gated when it is not. Neither is better than refusing to start.
            raise SettingsError(
                f"{ENV_PREFIX}RELATIONSHIP_INTELLIGENCE_WRITES_ENABLED requires "
                f"{ENV_PREFIX}RELATIONSHIP_INTELLIGENCE_ENABLED. There is no inference: "
                "the entity plane's writes are not served by a process that does not "
                "serve the plane"
            )
        if self.relationship_identity_correction_enabled and (
            not self.relationship_intelligence_writes_enabled
        ):
            # The second half of operator §18's ordering, and it is checked
            # against the *write* switch rather than the plane switch on
            # purpose. Checking the plane switch alone would admit a process
            # serving governed merges while refusing every ordinary entity
            # write — a build where an operator may collapse two identities and
            # may not correct a misspelled name. The write switch already
            # requires the plane switch above, so this one line makes the whole
            # chain transitive: identity correction is unavailable unless every
            # lower gate is enabled.
            raise SettingsError(
                f"{ENV_PREFIX}RELATIONSHIP_IDENTITY_CORRECTION_ENABLED requires "
                f"{ENV_PREFIX}RELATIONSHIP_INTELLIGENCE_WRITES_ENABLED (which itself "
                f"requires {ENV_PREFIX}RELATIONSHIP_INTELLIGENCE_ENABLED). There is no "
                "inference: a governed merge rewrites the records the entity plane's "
                "writes maintain, and a process that does not serve those writes does "
                "not serve the operation that rewrites them"
            )
        if self.knowledge_assertions_enabled and not self.relationship_intelligence_enabled:
            # The `RELATIONSHIP_INTELLIGENCE_WRITES_ENABLED requires ...` precedent:
            # refuse to start rather than serve a plane whose Entity subjects this
            # process cannot validate, or silently ignore the switch.
            raise SettingsError(
                f"{ENV_PREFIX}KNOWLEDGE_ASSERTIONS_ENABLED requires "
                f"{ENV_PREFIX}RELATIONSHIP_INTELLIGENCE_ENABLED. There is no inference: "
                "the Knowledge Assertion plane is not served by a process that does not "
                "serve the entity plane its subjects belong to"
            )
        if not self.redaction_enabled:
            raise SettingsError(
                "redaction cannot be disabled; debug mode does not bypass redaction"
            )
        if not self.contract_strict_mode:
            raise SettingsError("strict contract parsing cannot be disabled")
        # Built rather than checked field by field: `EffectiveLimits` already
        # holds the one cross-field rule these have, and constructing it here
        # means a configuration that cannot produce a publishable manifest fails
        # at startup instead of at the first `capabilities.get`.
        self.effective_limits()
        return self

    def _check_knowledge_bindings(self) -> None:
        """KLP-AC-147 / KLP-AC-126 / KLP Step 8: role allowlists and a sealing key.

        A client id in two narrowing role allowlists would receive two
        incompatible overlays, so the process refuses to start rather than pick
        one. Discovery, operator-review and ChatLLM gateway stay pairwise
        disjoint. The Knowledge Manager allowlist is disjoint from discovery and
        operator-review (a manager is never a narrow persona) but may overlap the
        ChatLLM gateway allowlist: a manager is an ordinary broad ChatLLM client
        with additive Knowledge authority. The signing key is checked whenever the
        discovery or manager list binds anyone: an unsealed checkpoint is never
        served.
        """
        discovery_name = f"{ENV_PREFIX}KNOWLEDGE_DISCOVERY_OAUTH_CLIENT_IDS"
        review_name = f"{ENV_PREFIX}KNOWLEDGE_OPERATOR_REVIEW_OAUTH_CLIENT_IDS"
        chatllm_name = f"{ENV_PREFIX}MCP_CHATLLM_GATEWAY_OAUTH_CLIENT_IDS"
        manager_name = f"{ENV_PREFIX}KNOWLEDGE_MANAGER_OAUTH_CLIENT_IDS"
        lists = {
            discovery_name: self.knowledge_discovery_oauth_client_id_set(),
            review_name: self.knowledge_operator_review_oauth_client_id_set(),
            chatllm_name: self.chatllm_gateway_oauth_client_id_set(),
            manager_name: self.knowledge_manager_oauth_client_id_set(),
        }
        # Every pair is refused except manager + ChatLLM gateway, the one overlap
        # Step 8 exists to allow.
        allowed_overlaps = {frozenset({manager_name, chatllm_name})}
        names = sorted(lists)
        for index, first in enumerate(names):
            for second in names[index + 1 :]:
                if frozenset({first, second}) in allowed_overlaps:
                    continue
                if lists[first] & lists[second]:
                    raise SettingsError(
                        f"{first} and {second} must be disjoint: one OAuth client cannot "
                        "hold two Knowledge client roles"
                    )
        for trigger in (discovery_name, manager_name):
            if not lists[trigger]:
                continue
            key_bytes = self.knowledge_checkpoint_signing_key.encode("utf-8")
            if not 32 <= len(key_bytes) <= 128:
                raise SettingsError(
                    f"a non-empty {trigger} requires "
                    f"{ENV_PREFIX}KNOWLEDGE_CHECKPOINT_SIGNING_KEY of 32 to 128 UTF-8 bytes"
                )

    def _check_auth_mode(self) -> None:
        """`entra` mode without its configuration refuses to start.

        Fail closed, and closed in the direction that matters: the alternative
        an unconfigured `entra` could have taken is `local_operator`, which
        serves every request as the local operator with no credential at all.
        Downgrading silently would turn one missing environment variable into an
        open gateway, so a missing value ends the process instead.

        The message names the settings and never their values. It is also the
        whole diagnostic — an operator who sets three of four is told which one
        is missing, not merely that something is.
        """
        if self.auth_mode is not AuthMode.ENTRA:
            return
        required = {
            "entra_tenant_id": self.entra_tenant_id,
            "entra_client_id": self.entra_client_id,
            "entra_issuer": self.entra_issuer,
            "entra_jwks_uri": self.entra_jwks_uri,
        }
        missing = sorted(
            f"{ENV_PREFIX}{name.upper()}" for name, value in required.items() if not value.strip()
        )
        if missing:
            raise SettingsError(
                f"{ENV_PREFIX}AUTH_MODE is {AuthMode.ENTRA.value!r} and requires "
                f"{', '.join(missing)}, which {'is' if len(missing) == 1 else 'are'} "
                "unset or blank. There is no inference and no downgrade to "
                f"{AuthMode.LOCAL_OPERATOR.value!r}: an unconfigured authenticated "
                "mode would serve every request as the local operator"
            )

    def _check_gsqs_remote_eval(self) -> None:
        """Fail closed for the isolated eval process. Independent of remote MCP."""
        if self.gsqs_remote_eval_max_concurrency != 1:
            raise SettingsError("GSQS remote-eval max concurrency must equal 1")
        if self.gsqs_remote_eval_lease_seconds > self.gsqs_remote_eval_session_ttl_seconds:
            raise SettingsError(
                "GSQS remote-eval lease seconds must not exceed session ttl seconds"
            )
        origins = self.gsqs_remote_eval_origin_allowlist()
        if any(origin == "*" or "*" in origin for origin in origins):
            raise SettingsError("GSQS remote-eval allowed origins must not contain a wildcard")
        audience = self.gsqs_remote_eval_oauth_audience.strip()
        if not _is_https_mcp_resource(audience):
            raise SettingsError(
                "GSQS remote-eval OAuth audience must be an HTTPS origin with path /mcp"
            )
        public_origin = self.gsqs_remote_eval_public_origin.strip()
        if public_origin and not _is_https_origin(public_origin):
            raise SettingsError(
                "GSQS remote-eval public origin must be an HTTPS origin without "
                "path, query, or fragment"
            )
        if not self.gsqs_remote_eval_oauth_scope.strip():
            raise SettingsError("GSQS remote-eval OAuth scope is required")
        eval_secret = self.gsqs_remote_eval_oauth_operator_secret
        production_secret = self.oauth_operator_secret
        if eval_secret and production_secret and eval_secret == production_secret:
            raise SettingsError(
                "GSQS remote-eval OAuth operator secret must not equal the "
                "production OAuth operator secret"
            )
        if not self.gsqs_remote_eval_enabled:
            return
        if not valid_operator_secret(eval_secret):
            raise SettingsError(
                "GSQS remote-eval requires MY_PA_GSQS_REMOTE_EVAL_OAUTH_OPERATOR_SECRET "
                "as a generated URL-safe operator secret"
            )
        if not public_origin:
            raise SettingsError(
                "GSQS remote-eval requires MY_PA_GSQS_REMOTE_EVAL_PUBLIC_ORIGIN as an "
                "HTTPS origin without path, query, or fragment"
            )
        if not self.gsqs_remote_eval_state_root.strip():
            raise SettingsError(
                "GSQS remote-eval requires MY_PA_GSQS_REMOTE_EVAL_STATE_ROOT; the "
                "intended runtime path is /srv/my-pa/gsqs-remote-eval and tests "
                "must override it"
            )
        origin = urlsplit(public_origin)
        resource = urlsplit(audience)
        if resource.netloc != origin.netloc:
            raise SettingsError(
                "GSQS remote-eval OAuth audience must be the public HTTPS origin with path /mcp"
            )

    def chatllm_gateway_oauth_client_id_set(self) -> frozenset[str]:
        """Exact OAuth client IDs eligible for compact `/mcp` publication.

        Empty is fail-closed: no client is selected. Values are compared exactly
        against the token-derived client identifier; there is no glob or prefix.
        """
        return frozenset(_split_allowlist(self.mcp_chatllm_gateway_oauth_client_ids))

    def chatllm_operator_oauth_client_id_set(self) -> frozenset[str]:
        """Exact compact operator clients; no wildcard, payload identity or grant inference."""
        return frozenset(_split_allowlist(self.mcp_chatllm_operator_oauth_client_ids))

    def compact_operator_publication_for_client(self, authenticated_client_id: str) -> bool:
        """Select the operator ceiling only for an explicitly bound compact client."""
        return self.compact_publication_for_client(authenticated_client_id) and (
            authenticated_client_id in self.chatllm_operator_oauth_client_id_set()
        )

    def knowledge_discovery_oauth_client_id_set(self) -> frozenset[str]:
        """Exact OAuth client ids bound as Knowledge discovery clients. Empty binds none."""
        return frozenset(_split_allowlist(self.knowledge_discovery_oauth_client_ids))

    def knowledge_operator_review_oauth_client_id_set(self) -> frozenset[str]:
        """Exact OAuth client ids bound as Knowledge operator-review clients. Empty binds none."""
        return frozenset(_split_allowlist(self.knowledge_operator_review_oauth_client_ids))

    def knowledge_manager_oauth_client_id_set(self) -> frozenset[str]:
        """Exact OAuth client ids bound as Knowledge Manager clients. Empty binds none."""
        return frozenset(_split_allowlist(self.knowledge_manager_oauth_client_ids))

    def compact_publication_for_client(self, authenticated_client_id: str) -> bool:
        """Whether this process publishes the compact façade to `authenticated_client_id`."""
        return compact_chatllm_publication(
            enabled=self.mcp_chatllm_gateway_enabled,
            allowlisted_client_ids=self.chatllm_gateway_oauth_client_id_set(),
            authenticated_client_id=authenticated_client_id,
        )

    def gsqs_remote_eval_origin_allowlist(self) -> tuple[str, ...]:
        """Exact allowed Origin values. Empty means no browser Origin is admitted."""
        return _split_allowlist(self.gsqs_remote_eval_allowed_origins)

    def gsqs_remote_eval_transport_hosts(self, *, bind_host: str, port: int) -> tuple[str, ...]:
        """Exact Host values for DNS-rebinding protection. No wildcards."""
        hosts: list[str] = [bind_host, f"{bind_host}:{port}"]
        hostname = urlsplit(self.gsqs_remote_eval_public_origin.strip()).hostname
        if hostname:
            hosts.append(hostname)
            hosts.append(f"{hostname}:{port}")
        return tuple(dict.fromkeys(hosts))

    def admissible_client_principal_id(self) -> str | None:
        """The single Principal this process may bind a capture client to, or `None`.

        `local_operator` is the mode that has an answer: the process serves one
        fixed Principal, so a client minted here belongs to that Principal and a
        client row naming any other one is refused — at minting *and* at every
        authentication. That refusal is what keeps a remote credential from
        introducing a **second** Principal holding real data on a web tier that
        `D-15` pins to exactly one, which is the condition WP-08's NOTE 1 names
        as its release blocker. This package's decision is to not create it.

        `entra` has no answer *here*, and `None` says so rather than guessing:
        that mode authenticates real people per request, two real Principals are
        two real datasets, and a client binds to whichever Principal was
        authenticated when it was minted. `domain.capture.client.admit_client_binding`
        reads `None` as "any authenticated Principal", which is the only reading
        that does not either forbid the mode outright or pin it to a Principal
        it never established.

        Derived rather than stored, from the same `domain.identity.binding`
        namespace `bootstrap.gateway.local_principal` derives the process
        principal from — so the two cannot disagree about who the local operator
        is. `tests/unit/test_remote_ingress_settings.py` asserts the equality
        rather than leaving it to this sentence.
        """
        if self.auth_mode is not AuthMode.LOCAL_OPERATOR:
            return None
        return capture_principal_id(LOCAL_OPERATOR_UUID)

    def webauthn_relying_party(self) -> WebAuthnRelyingParty | None:
        """Configured RP, or `None` when ceremony is not enabled."""
        if not self.webauthn_rp_id.strip():
            return None
        try:
            return WebAuthnRelyingParty(
                rp_id=self.webauthn_rp_id,
                rp_name=self.webauthn_rp_name,
                allowed_origins=parse_allowed_origins(self.webauthn_allowed_origins),
            )
        except WebAuthnRelyingPartyError as error:
            raise SettingsError(str(error)) from error

    def parsed_database_url(self) -> URL:
        """`database_url` as validation read it, for `create_database_engine`.

        Returns the stored parse rather than parsing again, so the URL the engine
        is configured with is the same object validation approved and not a
        second reading of the same string. Pass this, not `database_url`, to
        anything that opens a connection.

        Two Pydantic entry points bypass the validator that fills the parse and
        so break this accessor by design, neither of which anything calls:
        `model_copy(update={"database_url": …})` leaves the stored parse
        describing the *old* string, and `model_construct(…)` never sets it at
        all, so this raises `AttributeError`. Build settings with
        `load_settings` or `Settings(...)`.
        """
        return self._parsed_database_url

    def effective_limits(self) -> EffectiveLimits:
        """The configured limits, as the shape `capabilities.get` publishes.

        One object, built from validated configuration and handed to the
        application, which enforces it and publishes it. There is no second copy
        for the published number to drift from (`D-24`).
        """
        try:
            return EffectiveLimits(
                max_page_size=self.max_page_size,
                default_page_size=self.default_page_size,
                max_fetch_bytes=self.max_fetch_bytes,
                max_enrollment_depth=self.max_enrollment_depth,
            )
        except ValidationError as exc:
            # Names the rule, never the values: the message Pydantic produces for
            # this model states only which invariant failed.
            raise SettingsError(
                f"invalid configuration: {'; '.join(error['msg'] for error in exc.errors())}"
            ) from exc


_FIELD_NAMES: Final = frozenset(Settings.model_fields)

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


def _coerce(name: str, raw: str) -> object:
    """Convert one environment string to the type its field expects."""
    # Typed as `object` so identity checks below are plain comparisons rather
    # than type narrowing, which would make the second branch look unreachable.
    annotation: object = Settings.model_fields[name].annotation
    if annotation is bool:
        lowered = raw.strip().lower()
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
        # Name the setting and the expected type, never the supplied value.
        # `database_url` can carry a password, so echoing input here would be a
        # disclosure channel.
        raise SettingsError(f"{ENV_PREFIX}{name.upper()} must be a boolean")
    if annotation is int:
        try:
            return int(raw)
        except ValueError as exc:
            raise SettingsError(f"{ENV_PREFIX}{name.upper()} must be an integer") from exc
    return raw


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Build `Settings` from `environ`, defaulting to the process environment.

    Any `MY_PA_`-prefixed variable that does not name a field is an error.
    Ignoring it would let `MY_PA_REDACTION_ENABLE=false` look accepted while
    redaction stayed on under a different name — or, worse, the reverse.
    """
    source = os.environ if environ is None else environ
    values: dict[str, object] = {}
    unknown: list[str] = []
    #: Migration authority is a separate contract. Application settings must not
    #: store it, and a gateway must still start when only `MY_PA_DATABASE_URL`
    #: is present. The value is skipped here and read only by
    #: `bootstrap.migration_authority`.
    #: `MY_PA_BUILD_COMMIT` is the running image's identity, not configuration: set
    #: from the image's revision label, read only by the benchmark CLI to check the
    #: operator-typed `--commit` (WP-PDI-17).
    not_application_settings = frozenset(
        {f"{ENV_PREFIX}MIGRATION_DATABASE_URL", f"{ENV_PREFIX}BUILD_COMMIT"}
    )

    for key, raw in source.items():
        if key in not_application_settings:
            continue
        if not key.startswith(ENV_PREFIX):
            continue
        name = key[len(ENV_PREFIX) :].lower()
        if name not in _FIELD_NAMES:
            unknown.append(key)
            continue
        values[name] = _coerce(name, raw)

    if unknown:
        raise SettingsError(f"unknown {ENV_PREFIX} settings: {sorted(unknown)}")

    # Composed inside the handler, raised outside it. See the `raise` below.
    message = ""
    try:
        return Settings(**values)  # type: ignore[arg-type]
    except ValidationError as exc:
        # Report which setting failed and why, but not the offending value.
        # `database_url` can carry a password, so echoing inputs here would turn
        # this into a disclosure channel.
        problems = "; ".join(
            f"{ENV_PREFIX}{'.'.join(str(part) for part in error['loc']).upper()}: {error['msg']}"
            for error in exc.errors()
        )
        message = f"invalid configuration: {problems}"
        if any(
            error["type"] == "missing" and error["loc"] == ("database_url",)
            for error in exc.errors()
        ):
            # Appended rather than raised early, so a run that is missing the URL
            # *and* has another bad value reports both. "Field required" alone
            # does not tell an operator what to do, and this is the one they meet
            # at startup. It has no default on purpose; see the module docstring
            # and `P00-OD-008`.
            message += (
                f". {ENV_PREFIX}DATABASE_URL has no default: set it to a "
                f"{DATABASE_URL_SCHEME} URL naming a host and a database, and "
                "supply the password out of band through PGPASSWORD or "
                "~/.pgpass rather than committing one"
            )
    # Outside the `except` block on purpose, and this is the whole disclosure
    # control — the same idiom `infrastructure.persistence.search._execute` uses
    # for bound query text. Pydantic's `ValidationError` renders `input_value=`,
    # and for a model validator that input is the entire settings mapping, so the
    # rendered error contains the DSN verbatim. `raise … from exc` published it on
    # `__cause__`, where `traceback.format_exception` and `logging.exception` both
    # printed it. `raise … from None` is not the fix: it sets
    # `__suppress_context__`, which stops those two printing, but leaves the
    # `ValidationError` on `__context__` for anything that walks the chain itself
    # to read. Leaving the handler before raising is what empties both links.
    # Nothing diagnostic is lost: `message` above already names every rejected
    # field with its reason.
    raise SettingsError(message)
