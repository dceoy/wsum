"""Workspace-facing orchestration for CSV-based web update monitoring."""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import itertools
import json
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic, time_ns
from typing import Any, cast
from urllib.parse import parse_qsl, urlencode, urlsplit

import monitor

_INTERNAL_DIR = "internal"
_OUTPUT_DIR = "output"
_STATE_DIR = "state"
_OBSERVATION_DIR = "observations"
_OBSERVATION_FIELDS = ("last_checked_at", "baseline_updated_at")
_OBSERVATION_BINDINGS = (
    "baseline_sha256",
    "pending_baseline_sha256",
    "pending_baseline_updated_at",
    "baseline_mtime_ns",
    "pending_baseline_mtime_ns",
)
_MAX_OBSERVATION_BYTES = 1024
_BASELINE_DIR = "baselines"
_RUN_DIR = "runs"
_RUN_SCHEMA = "wsum.run/2"
# Earlier manifests were written before a later check marked handed-off
# entries, so their recorded outcomes cannot prove they are still current.
_LEGACY_RUN_SCHEMA = "wsum.run/1"
_MAX_RUN_MANIFEST_BYTES = 4 * 1024 * 1024
_MAX_SNAPSHOT_BYTES = 40 * 1024 * 1024
# Report sections share the snapshot limit; the coverage section closing adds
# renders the run manifest's entries in fewer bytes than the manifest holds.
_MAX_REPORT_BYTES = _MAX_SNAPSHOT_BYTES + _MAX_RUN_MANIFEST_BYTES + 64 * 1024
_OBSERVED_OUTCOMES = frozenset({"baseline_created", "unchanged", "review"})
_UNOBSERVED_OUTCOMES = frozenset({
    "discarded",
    "error",
    "fetch_incomplete",
    "removed",
    "snapshot_conflict",
    "superseded",
})
_HANDED_OFF_OUTCOMES = frozenset({"removed", "superseded"})
_MAX_OUTCOME_REASON_CHARS = 500
_LEGACY_SUPERSEDED = "observed by run "
_FETCH_FIDELITIES = ("verbatim", "partial")
_ITEMS_FIDELITY = "items"
_PAGE_FIDELITIES = (*_FETCH_FIDELITIES, _ITEMS_FIDELITY)
_ITEM_LEDGER_HEADER = "wsum-items/1 copy="
_ITEM_NO_COPY = "unknown"
_ITEM_NONE = "-"
_ITEM_SEPARATOR = " | "
_MAX_ITEMS_FILE_BYTES = 512 * 1024
_MAX_ITEMS_PER_FETCH = 200
_MAX_LEDGER_ITEMS = 1_000
_MAX_ITEM_TITLE_CHARS = 500
_MAX_ITEM_DATE_CHARS = 64
_MAX_ITEM_URL_CHARS = 4_096
_DEFAULT_MAX_COPY_AGE_DAYS = 7
_ITEM_CLOCK_SKEW = timedelta(days=1)
_ITEM_TRACKING_QUERY_RE = re.compile(
    r"^(?:utm_[a-z0-9_]*|fbclid|gclid|mc_cid|mc_eid|ref|ref_src|source)$"
)
_ITEM_TITLE_KEY_RE = re.compile(r"[\W_]+")
_ITEM_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_EVIDENCE_EXCERPTS = 20
_MAX_EVIDENCE_CHARS = 2_000
_REMOVED_PREFIX = "Removed: "
_COVERAGE_START = "<!-- wsum:coverage:start -->"
_COVERAGE_END = "<!-- wsum:coverage:end -->"
_UNRECORDED_HEADING = "## Run coverage not recorded"
_REPORT_DIR = "report"
_PENDING_RECOVERY_DIR = "recovery"
_MAX_CSV_BYTES = 1024 * 1024
_MAX_RECOVERY_RECORD_BYTES = 3 * _MAX_SNAPSHOT_BYTES + 1024 * 1024
_REQUIRED_FIELDS = {"name", "url"}
_INTEREST_TEXT_FIELDS = {"name", "publisher", "category", "keywords"}
_INTEREST_FIELDS = _INTEREST_TEXT_FIELDS | {"priority", "enabled"}
_ALLOWED_FIELDS = _REQUIRED_FIELDS | _INTEREST_FIELDS
_DITTO_TOKENS = {'"', "〃", "同上", "同左"}
_PENDING_BASE_FIELDS = {
    "candidate_sha256",
    "diff_truncated",
    "expected_sha256",
    "revision",
    "run_id",
    "target_id",
}
_PENDING_TEXT_FIELDS = {"diff", "name", "url"}
_DEFAULT_LINK_DEPTH = 1
_MAX_LINKS = 100
_MAX_LINK_BYTES = 2 * 1024 * 1024
_MAX_LINK_TOTAL_BYTES = 10 * 1024 * 1024
_MAX_LINK_TEXT_BYTES = 8192
_MAX_LINK_REVIEW_BYTES = 65_536
_LINK_TIMEOUT = 60.0
_MAX_AGENT_MANIFEST_BYTES = 1024 * 1024
_MAX_AGENT_MANIFEST_ENTRIES = 500
_MAX_AGENT_ERROR_CHARS = 500
_HTTP_FORBIDDEN = 403
_NAVIGATION_HASH_RE = re.compile(
    r"^\[(?:a|area|link):(?:href|url):sha256:([a-f0-9]{64})"
    r"(?::(?:label|text):sha256:[a-f0-9]{64})?\]$",
    re.MULTILINE,
)
_PENDING_FIELDS = _PENDING_BASE_FIELDS | _PENDING_TEXT_FIELDS | {"interests"}
# ``diff_bound`` records which output bound cut the retained diff; reviews
# from earlier versions lack it, so their retained diff counts as possibly cut.
# ``settled_section`` records a person's keep/retract choice for one exact run
# section an earlier version left without an owner.
_PENDING_OPTIONAL_FIELDS = ("diff_bound", "link_review", "settled_section")
_PENDING_FIELD_SETS = tuple(
    frozenset(_PENDING_FIELDS | set(extra))
    for size in range(len(_PENDING_OPTIONAL_FIELDS) + 1)
    for extra in itertools.combinations(_PENDING_OPTIONAL_FIELDS, size)
)
_SECTION_CHOICES = ("keep", "retract")
_DIFF_BOUNDS = (None, "lines", "bytes")
_TARGET_ID_PART_RE = re.compile(r"[^a-z0-9]+")
_TARGET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_RUN_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
_REVISION_RE = re.compile(r"^[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_RECOVERY_RECORD_VERSION = 1
_EVIDENCE_DIR = "evidence"
_ARCHIVE_INTENT_VERSION = 2
_EVIDENCE_SCHEMA = "wsum.evidence/1"
_LINKS_SCHEMA = "wsum.evidence.links/1"
# Per-file ceilings: parent reuses the snapshot bound; the others allow generous
# headroom over the 64 KiB diff and 64 KiB linked-review text the core retains.
_ARCHIVE_PAYLOAD_LIMITS = {
    "parent.txt": _MAX_SNAPSHOT_BYTES,
    "diff.txt": 1024 * 1024,
    "links.json": 1024 * 1024,
}
_MAX_ARCHIVE_METADATA_BYTES = 2 * 1024 * 1024
_MAX_ARCHIVE_REPORT_BYTES = 1024 * 1024
_MAX_ARCHIVE_INTENT_BYTES = 4 * 1024 * 1024
_MAX_ARCHIVE_RECEIPT_BYTES = 64 * 1024
_INTENT_FIELDS = frozenset({
    "archived_at",
    "candidate_sha256",
    "diff",
    "expected_sha256",
    "ingestion_id",
    "kind",
    "metadata",
    "metadata_sha256",
    "report",
    "report_sha256",
    "revision",
    "run_id",
    "target_id",
    "version",
})
_RECEIPT_FIELDS = frozenset({
    "archived_at",
    "ingestion_id",
    "manifest_sha256",
    "material",
    "report_section_sha256",
    "revision",
    "run_id",
    "schema",
    "target_id",
})


class WorkspaceError(RuntimeError):
    """Expected workspace, target, state, or decision error."""


class _UnrenderableReportError(WorkspaceError):
    """A report section that its content alone keeps from ever being stored."""


class _DeferredReportError(WorkspaceError):
    """A report that fits only once other accepted decisions free room."""


class _UnresolvedSectionError(WorkspaceError):
    """A run section an earlier version wrote has no provable owner."""


class _WithdrawnDecisionError(WorkspaceError):
    """An accepted decision whose report can never be written was withdrawn."""


def _workspace(value: str | Path) -> Path:
    path = Path(value)
    try:
        info = path.lstat()
    except OSError as exc:
        raise WorkspaceError("workspace must be an existing directory") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError("workspace must be a non-symlink directory")
    return path.resolve()


def _fsync_directory(path: Path) -> None:
    if not hasattr(os, "O_DIRECTORY"):
        return
    flags = os.O_RDONLY | os.O_DIRECTORY
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    directory_fd = os.open(path, flags)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _ensure_directory(
    path: Path, description: str, *, sync_parent: bool = False
) -> Path:
    try:
        info = path.lstat()
    except FileNotFoundError:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise WorkspaceError(f"{description} is unavailable") from exc
        try:
            info = path.lstat()
        except OSError as exc:
            raise WorkspaceError(f"{description} is unavailable") from exc
    except OSError as exc:
        raise WorkspaceError(f"{description} is unavailable") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError(f"{description} must be a non-symlink directory")
    if sync_parent:
        try:
            _fsync_directory(path.parent)
        except OSError as exc:
            raise WorkspaceError(
                f"cannot fsync parent directory for {description}"
            ) from exc
    return path


def _internal_dir(workspace: Path) -> Path:
    return _ensure_directory(
        workspace / _INTERNAL_DIR,
        "workspace internal directory",
        sync_parent=True,
    )


def _output_dir(workspace: Path) -> Path:
    return _ensure_directory(
        workspace / _OUTPUT_DIR,
        "workspace output directory",
        sync_parent=True,
    )


def _state_dir(workspace: Path) -> Path:
    return _ensure_directory(
        _internal_dir(workspace) / _STATE_DIR,
        "workspace state directory",
        sync_parent=True,
    )


def _report_dir(workspace: Path) -> Path:
    return _ensure_directory(
        _output_dir(workspace) / _REPORT_DIR,
        "workspace report directory",
        sync_parent=True,
    )


def _read_csv(path: Path) -> str:
    try:
        info = path.lstat()
    except OSError as exc:
        raise WorkspaceError("targets CSV is missing") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise WorkspaceError("targets CSV must be a regular non-symlink file")
    if info.st_size <= 0 or info.st_size > _MAX_CSV_BYTES:
        raise WorkspaceError("targets CSV size is invalid")
    try:
        with path.open("rb") as stream:
            data = stream.read(_MAX_CSV_BYTES + 1)
        if len(data) > _MAX_CSV_BYTES:
            raise WorkspaceError("targets CSV size is invalid")
        return data.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkspaceError("targets CSV must be UTF-8 CSV") from exc


def _parse_enabled(value: str, row_number: int) -> bool:
    normalized = value.strip().lower()
    if not normalized or normalized == "true":
        return True
    if normalized == "false":
        return False
    raise WorkspaceError(f"row {row_number}: enabled must be true or false")


def _target_id(url: str) -> str:
    try:
        host = urlsplit(url).hostname or "target"
    except ValueError:
        host = "target"
    prefix = _TARGET_ID_PART_RE.sub("-", host.lower()).strip("-") or "target"
    digest = hashlib.sha256(url.encode()).hexdigest()[:12]
    return f"{prefix[:48]}-{digest}"


def _validate_target_id(value: object) -> str:
    if not isinstance(value, str) or not _TARGET_ID_RE.fullmatch(value):
        raise WorkspaceError("invalid_target_id")
    return value


def _validate_run_id(value: object) -> str:
    if not isinstance(value, str) or not _RUN_ID_RE.fullmatch(value):
        raise WorkspaceError("invalid_run_id")
    return value


def _validate_sha256(
    value: object, field: str, *, allow_none: bool = False
) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise WorkspaceError(f"{field} must be a lowercase hexadecimal SHA-256")
    return value


def _validate_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
    except ValueError as exc:
        raise WorkspaceError("url is invalid") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not host:
        raise WorkspaceError("url must be an absolute HTTP(S) URL")
    if parsed.fragment:
        raise WorkspaceError("url must not contain a fragment")
    if monitor.url_has_credentials(value):
        raise WorkspaceError("url must not contain credentials")
    return value


def _new_run_id() -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{timestamp}-{secrets.token_hex(4)}"


@contextmanager
def _integer_text_limit() -> Generator[None]:
    """Allow decimal metadata within the bounded CSV/pending file limits."""
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(0)
    try:
        yield
    finally:
        sys.set_int_max_str_digits(previous)


def _validate_target_header(fieldnames: list[str] | None) -> list[str]:
    """Validate the supported, unambiguous CSV header."""
    if fieldnames is None or len(fieldnames) != len(set(fieldnames)):
        raise WorkspaceError("targets CSV must have a unique header row")
    fields = set(fieldnames)
    if not _REQUIRED_FIELDS.issubset(fields):
        raise WorkspaceError("targets CSV requires name and url columns")
    if fields - _ALLOWED_FIELDS:
        raise WorkspaceError("targets CSV contains unsupported columns")
    return fieldnames


def _normalize_target_row(
    fieldnames: list[str], row: Sequence[object], row_number: int
) -> tuple[str, dict[str, object]] | None:
    """Validate one interest before grouping, including disabled rows."""
    if len(row) > len(fieldnames):
        raise WorkspaceError(f"row {row_number}: too many columns")
    values: dict[str, str] = {}
    for key, value in zip(fieldnames, row, strict=False):
        if not isinstance(value, str):
            raise WorkspaceError(f"row {row_number}: {key}: invalid CSV value")
        values[key] = value.strip()
    if not any(values.values()):
        return None
    for field in _INTEREST_TEXT_FIELDS | {"url"}:
        if values.get(field) in _DITTO_TOKENS:
            raise WorkspaceError(
                f"row {row_number}: {field}: replace ditto with an explicit value"
            )
    if not values.get("name"):
        raise WorkspaceError(f"row {row_number}: name must be non-empty")
    try:
        url = _validate_url(values.get("url", ""))
    except WorkspaceError as exc:
        raise WorkspaceError(f"row {row_number}: {exc}") from exc
    priority_text = values.get("priority", "")
    priority = None
    if priority_text:
        if not re.fullmatch(r"[0-9]+", priority_text):
            raise WorkspaceError(
                f"row {row_number}: priority must be a positive ASCII decimal integer"
            )
        priority = int(priority_text)
        if priority <= 0:
            raise WorkspaceError(
                f"row {row_number}: priority must be a positive ASCII decimal integer"
            )
    interest: dict[str, object] = {
        field: values.get(field, "") for field in _INTEREST_TEXT_FIELDS
    }
    interest["priority"] = priority
    interest["enabled"] = _parse_enabled(values.get("enabled", ""), row_number)
    return url, interest


def _group_target_interests(
    rows: Sequence[tuple[str, dict[str, object]]],
) -> list[dict[str, object]]:
    """Group exact URLs while preserving URL order and every interest row."""
    groups: dict[str, list[dict[str, object]]] = {}
    for url, interest in rows:
        groups.setdefault(url, []).append(interest)
    targets: list[dict[str, object]] = []
    target_ids: set[str] = set()
    for url, interests in groups.items():
        target_id = _target_id(url)
        if target_id in target_ids:
            raise WorkspaceError("duplicate_target_id")
        target_ids.add(target_id)
        selected = next((item for item in interests if item["enabled"]), interests[0])
        enabled = any(item["enabled"] for item in interests)
        targets.append({
            "target_id": target_id,
            "name": selected["name"],
            "url": url,
            "enabled": enabled,
            "action": "monitor" if enabled else "skip_disabled",
            "interests": interests,
        })
    return targets


def load_targets(targets: str | Path) -> list[dict[str, object]]:
    """Load, validate, and normalize all interests from the supplied CSV file."""
    previous_limit = csv.field_size_limit(_MAX_CSV_BYTES)
    row_number = 1
    try:
        reader = csv.reader(io.StringIO(_read_csv(Path(targets))), strict=True)
        fieldnames = _validate_target_header(next(reader, None))
        rows: list[tuple[str, dict[str, object]]] = []
        with _integer_text_limit():
            for row_number, row in enumerate(reader, start=2):
                normalized = _normalize_target_row(fieldnames, row, row_number)
                if normalized is not None:
                    rows.append(normalized)
    except csv.Error as exc:
        raise WorkspaceError(f"CSV record after {row_number}: {exc}") from exc
    finally:
        csv.field_size_limit(previous_limit)
    if not rows:
        raise WorkspaceError("targets CSV contains no targets")
    return _group_target_interests(rows)


def _existing_pending_paths(state: Path, target_id: str) -> tuple[Path, Path] | None:
    """Resolve the current pending transaction paths without creating them."""
    target_id = _validate_target_id(target_id)
    pending = _ensure_directory(
        state / "pending", "pending directory", sync_parent=True
    )
    target = pending / target_id
    info = _optional_lstat(target, "pending target")
    if info is None:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError("pending target must be a non-symlink directory")
    return target / "state.json", target / "candidate.txt"


def _pending_paths(
    state: Path, target_id: str, *, create: bool = False
) -> tuple[Path, Path]:
    """Resolve pending metadata and candidate paths from one layout."""
    target_id = _validate_target_id(target_id)
    existing = _existing_pending_paths(state, target_id)
    if existing is not None:
        return existing
    if create:
        target = _ensure_directory(
            state / "pending" / target_id,
            "pending target directory",
            sync_parent=True,
        )
        return target / "state.json", target / "candidate.txt"
    raise WorkspaceError("no valid pending decision exists for target")


def _candidate_path(state: Path, target_id: str) -> Path:
    _, candidate = _pending_paths(state, target_id)
    try:
        info = candidate.lstat()
    except OSError as exc:
        raise WorkspaceError("cannot stat candidate") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise WorkspaceError("candidate must be a regular non-symlink file")
    return candidate


def _report_path(reports_dir: Path, run_id: str) -> Path:
    destination = reports_dir / f"{run_id}.md"
    try:
        info = destination.lstat()
    except FileNotFoundError:
        return destination
    except OSError as exc:
        raise WorkspaceError("cannot stat report") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise WorkspaceError("report must be a regular non-symlink file")
    return destination


def _read_optional_report(path: Path) -> bytes | None:
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise WorkspaceError("cannot stat report") from exc
    return _read_text_bytes(path, "report", _MAX_REPORT_BYTES)


def _render_run_report(
    run_id: str,
    target_id: str,
    report: str,
    existing: bytes | None,
) -> str:
    marker_prefix = "<!-- wsum:target "
    if "<!-- wsum:" in report:
        raise _UnrenderableReportError("report contains reserved marker")
    start_marker = f"{marker_prefix}{target_id}:start -->"
    end_marker = f"{marker_prefix}{target_id}:end -->"
    block = f"{start_marker}\n{report.strip()}\n{end_marker}"

    if existing is None:
        return f"# Web Update Monitor Report\n\nRun: `{run_id}`\n\n{block}\n"

    current = existing.decode("utf-8")
    start = current.find(start_marker)
    end = current.find(end_marker)
    if (start < 0) != (end < 0) or (start >= 0 and end < start):
        raise WorkspaceError("report contains invalid managed section")
    if start >= 0:
        if current.find(start_marker, start + len(start_marker)) >= 0:
            raise WorkspaceError("report contains duplicate managed section")
        if current.find(end_marker, end + len(end_marker)) >= 0:
            raise WorkspaceError("report contains duplicate managed section")
        end += len(end_marker)
        return current[:start] + block + current[end:]

    return current.rstrip() + f"\n\n{block}\n"


def _read_text_bytes(path: Path, description: str, limit: int | None = None) -> bytes:
    try:
        info = path.lstat()
    except OSError as exc:
        raise WorkspaceError(f"cannot stat {description}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise WorkspaceError(f"{description} must be a regular non-symlink file")
    if limit is None:
        limit = _MAX_SNAPSHOT_BYTES
    if info.st_size <= 0 or info.st_size > limit:
        raise WorkspaceError(f"{description} size is invalid")
    try:
        data = path.read_bytes()
        data.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkspaceError(f"cannot read {description} as UTF-8") from exc
    return data


def _read_snapshot(path: Path) -> bytes | None:
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise WorkspaceError("cannot stat snapshot") from exc
    return _read_text_bytes(path, "snapshot")


def _write_file_data(descriptor: int, data: bytes) -> None:
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "wb", closefd=False) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _write_temporary_file(destination: Path, data: bytes, description: str) -> Path:
    try:
        descriptor, name = tempfile.mkstemp(
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
        )
    except OSError as exc:
        raise WorkspaceError(f"cannot create temporary {description}") from exc
    path = Path(name)
    completed = False
    try:
        _write_file_data(descriptor, data)
        completed = True
    except OSError as exc:
        raise WorkspaceError(f"cannot write temporary {description}") from exc
    finally:
        os.close(descriptor)
        if not completed:
            with suppress(OSError):
                path.unlink(missing_ok=True)
    return path


def _observation_directory(state: Path, *, create: bool) -> Path | None:
    """Return the safely validated per-target observation directory."""
    path = state / _OBSERVATION_DIR
    if create:
        return _ensure_directory(path, "observation directory", sync_parent=True)
    info = _optional_lstat(path, "observation directory")
    if info is None:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError("observation directory must be a non-symlink directory")
    return path


def _load_observation(state: Path, target_id: str) -> dict[str, str | None]:
    """Read timestamps without inferring unknown historical observations."""
    target_id = _validate_target_id(target_id)
    empty: dict[str, str | None] = dict.fromkeys((
        *_OBSERVATION_FIELDS,
        *_OBSERVATION_BINDINGS,
    ))
    directory = _observation_directory(state, create=False)
    if directory is None:
        return empty
    path = directory / f"{target_id}.json"
    info = _optional_lstat(path, "observation record")
    if info is None:
        return empty
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or not 0 < info.st_size <= _MAX_OBSERVATION_BYTES
    ):
        raise WorkspaceError("observation record is unsafe")
    try:
        value = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise WorkspaceError("cannot read observation record") from exc
    if not isinstance(value, dict):
        raise WorkspaceError("observation record is invalid")
    record = cast("dict[str, object]", value)
    if frozenset(record) not in {
        frozenset(_OBSERVATION_FIELDS),
        frozenset((*_OBSERVATION_FIELDS, *_OBSERVATION_BINDINGS[:3])),
        frozenset((*_OBSERVATION_FIELDS, *_OBSERVATION_BINDINGS)),
    }:
        raise WorkspaceError("observation record is invalid")
    for field in _OBSERVATION_BINDINGS:
        record.setdefault(field, None)
    for field in ("baseline_sha256", "pending_baseline_sha256"):
        _validate_sha256(record[field], field, allow_none=True)
    for field in ("baseline_mtime_ns", "pending_baseline_mtime_ns"):
        stamp = record[field]
        if stamp is not None and (
            not isinstance(stamp, str)
            or not re.fullmatch(r"[0-9]{1,19}", stamp)
            or int(stamp) > 2**63 - 1
        ):
            raise WorkspaceError("observation snapshot identity is invalid")
    if (record["pending_baseline_sha256"] is None) != (
        record["pending_baseline_updated_at"] is None
    ):
        raise WorkspaceError("pending observation is invalid")
    for field in (*_OBSERVATION_FIELDS, "pending_baseline_updated_at"):
        timestamp = record[field]
        if timestamp is None:
            continue
        if not isinstance(timestamp, str):
            raise WorkspaceError("observation timestamp is invalid")
        try:
            parsed = datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=UTC
            )
        except ValueError as exc:
            raise WorkspaceError("observation timestamp is invalid") from exc
        if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != timestamp:
            raise WorkspaceError("observation timestamp is invalid")
    return cast("dict[str, str | None]", record)


def _observation_baseline(
    state: Path, target_id: str, record: Mapping[str, str | None]
) -> tuple[str | None, str | None, str | None]:
    """Match both content and the identity assigned to its promotion."""
    snapshots = state / "snapshots"
    info = _optional_lstat(snapshots, "snapshot directory")
    if info is None:
        return None, None, None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError("snapshot directory must be a non-symlink directory")
    path = snapshots / f"{target_id}.txt"
    snapshot = _read_snapshot(path)
    stamp = None if snapshot is None else str(path.stat().st_mtime_ns)
    digest = None if snapshot is None else hashlib.sha256(snapshot).hexdigest()
    for digest_field, stamp_field, time_field in (
        (
            "pending_baseline_sha256",
            "pending_baseline_mtime_ns",
            "pending_baseline_updated_at",
        ),
        ("baseline_sha256", "baseline_mtime_ns", "baseline_updated_at"),
    ):
        if (
            digest is not None
            and record[digest_field] == digest
            and record[stamp_field] == stamp
        ):
            return digest, stamp, record[time_field]
    return None, None, None


def _read_observation(state: Path, target_id: str) -> dict[str, str | None]:
    record = _load_observation(state, target_id)
    _, _, timestamp = _observation_baseline(state, target_id, record)
    return {
        "last_checked_at": record["last_checked_at"],
        "baseline_updated_at": timestamp,
    }


def _record_observation(
    state: Path,
    target_id: str,
    field: str,
    *,
    candidate_sha256: str | None = None,
    snapshot_mtime_ns: str | None = None,
) -> None:
    """Persist a source timestamp or prepare a digest-bound promotion timestamp."""
    if field not in _OBSERVATION_FIELDS:
        raise WorkspaceError("unsupported observation field")
    target_id = _validate_target_id(target_id)
    record = _load_observation(state, target_id)
    digest, stamp, timestamp = _observation_baseline(state, target_id, record)
    record["baseline_mtime_ns"] = stamp
    record["baseline_sha256"] = digest
    record["baseline_updated_at"] = timestamp
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if field == "baseline_updated_at":
        record["pending_baseline_sha256"] = _validate_sha256(
            candidate_sha256, "candidate_sha256"
        )
        record["pending_baseline_updated_at"] = now
        record["pending_baseline_mtime_ns"] = snapshot_mtime_ns
    else:
        previous = record[field]
        record[field] = max(now, previous) if previous is not None else now
    directory = cast("Path", _observation_directory(state, create=True))
    destination = directory / f"{target_id}.json"
    data = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    temporary = _write_temporary_file(destination, data, "observation record")
    try:
        temporary.replace(destination)
    except OSError as exc:
        raise WorkspaceError("cannot persist observation record") from exc
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
    try:
        _fsync_directory(directory)
    except OSError as exc:
        raise WorkspaceError("cannot fsync observation directory") from exc


def _try_record_observation(
    state: Path,
    target_id: str,
    field: str,
    *,
    candidate_sha256: str | None = None,
    snapshot_mtime_ns: str | None = None,
) -> None:
    """Keep auxiliary metadata failures separate from core monitoring outcomes."""
    try:
        _record_observation(
            state,
            target_id,
            field,
            candidate_sha256=candidate_sha256,
            snapshot_mtime_ns=snapshot_mtime_ns,
        )
    except (WorkspaceError, OSError) as exc:
        print(f"observation warning for {target_id}: {exc}", file=sys.stderr)


def observation_status(
    workspace: str | Path, *, target_id: str | None = None
) -> dict[str, object]:
    """Return locally recorded timestamps without fetching any targets."""
    state = _state_dir(_workspace(workspace))
    if target_id is not None:
        target_id = _validate_target_id(target_id)
        return {"target_id": target_id, **_read_observation(state, target_id)}
    directory = _observation_directory(state, create=False)
    if directory is None:
        return {"targets": []}
    targets: list[dict[str, object]] = []
    for entry in sorted(directory.iterdir(), key=lambda item: item.name):
        if entry.name.startswith(".") and entry.name.endswith(".tmp"):
            info = _optional_lstat(entry, "temporary observation record")
            if info is not None and stat.S_ISREG(info.st_mode):
                continue
        if not entry.name.endswith(".json"):
            raise WorkspaceError("unexpected observation directory entry")
        current_id = _validate_target_id(entry.name[:-5])
        targets.append({
            "target_id": current_id,
            **_read_observation(state, current_id),
        })
    return {"targets": targets}


def _state_subdirectory(state: Path, name: str, *, create: bool) -> Path | None:
    """Return a validated non-symlink state subdirectory, if present."""
    path = state / name
    if create:
        return _ensure_directory(path, f"{name} directory", sync_parent=True)
    info = _optional_lstat(path, f"{name} directory")
    if info is None:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError(f"{name} directory must be a non-symlink directory")
    return path


def _write_state_json(path: Path, value: object, description: str) -> None:
    """Atomically and durably replace one small JSON state file."""
    data = (json.dumps(value, sort_keys=True, ensure_ascii=False) + "\n").encode()
    temporary = _write_temporary_file(path, data, description)
    try:
        temporary.replace(path)
    except OSError as exc:
        raise WorkspaceError(f"cannot persist {description}") from exc
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
    try:
        _fsync_directory(path.parent)
    except OSError as exc:
        raise WorkspaceError(f"cannot fsync {description} directory") from exc


def _baseline_registered(state: Path, target_id: str) -> bool:
    """Return whether the target is known to have an accepted baseline."""
    directory = _state_subdirectory(state, _BASELINE_DIR, create=False)
    if directory is None:
        return False
    info = _optional_lstat(directory / f"{target_id}.json", "baseline record")
    if info is None:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise WorkspaceError("baseline record is unsafe")
    return True


def _register_baseline(state: Path, target_id: str) -> None:
    """Durably record that the target has an accepted baseline snapshot.

    Snapshots are never deleted by the core, so a registered target without
    its snapshot means the workspace lost state; checks then fail closed
    instead of silently creating a new first baseline.
    """
    if _baseline_registered(state, target_id):
        return
    directory = cast("Path", _state_subdirectory(state, _BASELINE_DIR, create=True))
    _write_state_json(
        directory / f"{target_id}.json", {"target_id": target_id}, "baseline record"
    )


def _observed_baseline(state: Path, target_id: str) -> bool:
    """Return whether the observation record bound a promoted baseline.

    ``baseline_sha256`` is written only after it matched a promoted snapshot,
    and ``pending_baseline_sha256`` just before a promotion replaces it, so
    either proves a baseline may exist even in workspaces that predate the
    registry. An unreadable auxiliary record proves nothing.
    """
    try:
        record = _load_observation(state, target_id)
    except WorkspaceError:
        return False
    return (
        record["baseline_sha256"] is not None
        or record["pending_baseline_sha256"] is not None
    )


def _require_baseline_integrity(state: Path, target_id: str, previous: Path) -> None:
    """Adopt an existing snapshot or refuse a lost accepted baseline."""
    if _read_snapshot(previous) is not None:
        _register_baseline(state, target_id)
    elif _baseline_registered(state, target_id) or _observed_baseline(state, target_id):
        raise WorkspaceError(
            "accepted baseline snapshot is missing; restore the workspace "
            "instead of creating a new first baseline"
        )


def _run_manifest_path(state: Path, run_id: str, *, create: bool) -> Path | None:
    directory = _state_subdirectory(state, _RUN_DIR, create=create)
    return None if directory is None else directory / f"{run_id}.json"


def _validate_run_outcome(value: object) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise WorkspaceError("run manifest is invalid")
    outcome = cast("dict[str, object]", value)
    action = outcome.get("action")
    if (
        not set(outcome) <= {"action", "reason", "handed_off_to"}
        or action not in _OBSERVED_OUTCOMES | _UNOBSERVED_OUTCOMES
        or not all(isinstance(item, str) for item in outcome.values())
        or (
            "handed_off_to" in outcome
            and not _RUN_ID_RE.fullmatch(str(outcome["handed_off_to"]))
        )
    ):
        raise WorkspaceError("run manifest is invalid")
    return cast("dict[str, str]", outcome)


def _read_run_manifest(state: Path, run_id: str) -> dict[str, Any] | None:
    """Read the targets a run requested and their terminal outcomes."""
    path = _run_manifest_path(state, run_id, create=False)
    if path is None:
        return None
    info = _optional_lstat(path, "run manifest")
    if info is None:
        return None
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or not 0 < info.st_size <= _MAX_RUN_MANIFEST_BYTES
    ):
        raise WorkspaceError("run manifest is unsafe")
    try:
        value = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise WorkspaceError("cannot read run manifest") from exc
    if not isinstance(value, dict):
        raise WorkspaceError("run manifest is invalid")
    manifest = cast("dict[str, Any]", value)
    targets = manifest.get("targets")
    if (
        set(manifest) != {"schema", "run_id", "targets"}
        or manifest["schema"] not in {_RUN_SCHEMA, _LEGACY_RUN_SCHEMA}
        or manifest["run_id"] != run_id
        or not isinstance(targets, dict)
    ):
        raise WorkspaceError("run manifest is invalid")
    for target_id, entry in cast("dict[str, object]", targets).items():
        _validate_target_id(target_id)
        if not isinstance(entry, dict) or set(cast("dict[str, object]", entry)) != {
            "name",
            "outcome",
        }:
            raise WorkspaceError("run manifest is invalid")
        item = cast("dict[str, object]", entry)
        if not isinstance(item["name"], str):
            raise WorkspaceError("run manifest is invalid")
        _validate_run_outcome(item["outcome"])
    return manifest


def _write_run_manifest(state: Path, manifest: Mapping[str, Any]) -> None:
    path = cast("Path", _run_manifest_path(state, str(manifest["run_id"]), create=True))
    _write_state_json(path, manifest, "run manifest")


def _remove_run_manifest(state: Path, run_id: str) -> None:
    path = cast("Path", _run_manifest_path(state, run_id, create=False))
    try:
        path.unlink()
        _fsync_directory(path.parent)
    except OSError as exc:
        raise WorkspaceError("cannot remove run manifest") from exc


def _open_run_ids(state: Path) -> list[str]:
    directory = _state_subdirectory(state, _RUN_DIR, create=False)
    if directory is None:
        return []
    run_ids: list[str] = []
    for entry in sorted(directory.iterdir(), key=lambda item: item.name):
        if entry.name.startswith(".") and entry.name.endswith(".tmp"):
            continue
        if not entry.name.endswith(".json"):
            raise WorkspaceError("unexpected run directory entry")
        run_id = _validate_run_id(entry.name[:-5])
        _read_run_manifest(state, run_id)
        run_ids.append(run_id)
    return run_ids


def _reconcile_open_runs(
    state: Path, active_ids: set[str], rechecked_ids: set[str], run_id: str
) -> None:
    """Give earlier unfinished runs a terminal outcome for their open targets.

    A target that this check observes again is ``superseded`` by the new run;
    a target no longer active in the configuration is ``removed``.
    """
    for open_run_id in _open_run_ids(state):
        manifest = cast("dict[str, Any]", _read_run_manifest(state, open_run_id))
        changed = False
        for target_id, entry in manifest["targets"].items():
            outcome = entry["outcome"]
            if outcome is not None:
                if (
                    target_id in rechecked_ids
                    and outcome["action"] not in _HANDED_OFF_OUTCOMES
                    and "handed_off_to" not in outcome
                ):
                    # Keep the recorded coverage, but a later ingest into this
                    # run could compare stale content with a newer baseline.
                    outcome["handed_off_to"] = run_id
                    changed = True
                continue
            if target_id not in active_ids:
                entry["outcome"] = {"action": "removed"}
                changed = True
            elif target_id in rechecked_ids:
                entry["outcome"] = {
                    "action": "superseded",
                    "reason": f"requested again by run {run_id}",
                }
                changed = True
        if changed:
            _write_run_manifest(state, manifest)


def _run_target_entry(
    state: Path, run_id: str, target_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return an open run manifest and its entry for one requested target."""
    manifest = _read_run_manifest(state, run_id)
    if manifest is None:
        raise WorkspaceError(
            "run has no open manifest; use the run_id returned by check "
            "(closed runs accept no further outcomes)"
        )
    entry = manifest["targets"].get(target_id)
    if entry is None:
        raise WorkspaceError("target was not requested by this run")
    outcome = entry["outcome"]
    if outcome is not None and outcome["action"] in _HANDED_OFF_OUTCOMES:
        raise WorkspaceError(
            f"target is {outcome['action']} in this run; use the newest run_id"
        )
    if outcome is not None and "handed_off_to" in outcome:
        raise WorkspaceError(
            f"target was requested again by run {outcome['handed_off_to']}; "
            "use the newest run_id"
        )
    if outcome is not None and manifest["schema"] == _LEGACY_RUN_SCHEMA:
        # A later run may have advanced this target's baseline without
        # marking the entry, so a retry could compare stale content.
        raise WorkspaceError(
            "target already has an outcome in a run created by an earlier "
            "version; run check again and use its run_id"
        )
    return manifest, entry


def _record_run_outcome(
    state: Path,
    run_id: str,
    target_id: str,
    action: str,
    *,
    reason: str | None = None,
) -> None:
    """Record a target's terminal outcome; an observation is never downgraded."""
    manifest, entry = _run_target_entry(state, run_id, target_id)
    current = entry["outcome"]
    if (
        current is not None
        and current["action"] in _OBSERVED_OUTCOMES
        and action not in _OBSERVED_OUTCOMES
    ):
        return
    outcome: dict[str, str] = {"action": action}
    if reason:
        outcome["reason"] = reason[:_MAX_OUTCOME_REASON_CHARS]
    entry["outcome"] = outcome
    _write_run_manifest(state, manifest)


def record_failure(
    workspace: str | Path, *, run_id: str, target_id: str, reason: str
) -> dict[str, object]:
    """Record that the agent could not observe a target requested by a run."""
    run_id = _validate_run_id(run_id)
    target_id = _validate_target_id(target_id)
    if not reason.strip():
        raise WorkspaceError("a failure reason is required")
    state = _state_dir(_workspace(workspace))
    _record_run_outcome(state, run_id, target_id, "error", reason=reason.strip())
    manifest = cast("dict[str, Any]", _read_run_manifest(state, run_id))
    return {
        "action": "recorded",
        "run_id": run_id,
        "target_id": target_id,
        "outcome": manifest["targets"][target_id]["outcome"],
    }


def _coverage_section(
    not_observed: Sequence[Mapping[str, object]] | None, requested: int = 0
) -> str:
    """Render the run's coverage; ``None`` means it was never recorded."""
    if not_observed is None:
        body = [
            _UNRECORDED_HEADING,
            "",
            (
                "This run predates run tracking, so which targets it observed "
                "is unknown; targets missing from this report may not have "
                "been checked."
            ),
        ]
        return "\n".join([_COVERAGE_START, *body, _COVERAGE_END])
    if not not_observed:
        body = [
            "## Run coverage",
            "",
            f"All {requested} targets this run requested were observed.",
        ]
        return "\n".join([_COVERAGE_START, *body, _COVERAGE_END])
    lines = [
        _COVERAGE_START,
        "## Targets not observed in this run",
        "",
        (
            "These targets were requested but not observed; this report does "
            "not cover them."
        ),
        "",
    ]
    for item in not_observed:
        detail = str(item["action"]).replace("_", " ")
        reason = " ".join(str(item.get("reason") or "").split())
        if item["action"] == "superseded" and reason.startswith(_LEGACY_SUPERSEDED):
            # Earlier versions claimed a later run observed the target before
            # it had fetched anything; only the request is known.
            reason = "requested again by run " + reason[len(_LEGACY_SUPERSEDED) :]
        if reason:
            detail += f": {reason}"
        lines.append(f"- {' '.join(str(item['name']).split())} ({detail})")
    lines.append(_COVERAGE_END)
    return "\n".join(lines)


def _managed_coverage(report: bytes) -> str:
    """Return the body of the managed coverage section a report contains."""
    text = report.decode("utf-8")
    start = text.index(_COVERAGE_START)
    end = text.find(_COVERAGE_END, start)
    if end < 0:
        raise WorkspaceError("report contains invalid coverage section")
    return text[start + len(_COVERAGE_START) : end].strip("\n")


def _write_coverage(root: Path, run_id: str, section: str) -> str | None:
    """Merge the coverage section into an existing run report, idempotently."""
    destination = _report_path(_report_dir(root), run_id)
    existing = _read_optional_report(destination)
    if existing is None:
        return None
    current = existing.decode("utf-8")
    start = current.find(_COVERAGE_START)
    if start >= 0:
        end = current.find(_COVERAGE_END, start)
        if end < 0:
            raise WorkspaceError("report contains invalid coverage section")
        current = current[:start].rstrip() + current[end + len(_COVERAGE_END) :]
    rendered = f"{current.rstrip()}\n\n{section}\n".encode()
    if rendered != existing:
        _store_report(destination, rendered)
    return str(destination)


def _store_report(destination: Path, data: bytes) -> None:
    """Atomically replace a run report and verify its durable bytes.

    A report the core could not read back is never stored, so the canonical
    file always stays readable.
    """
    if len(data) > _MAX_REPORT_BYTES:
        raise WorkspaceError("report size is invalid")
    temporary = _write_temporary_file(destination, data, "report")
    try:
        temporary.replace(destination)
    except OSError as exc:
        raise WorkspaceError("cannot write report") from exc
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
    try:
        _fsync_directory(destination.parent)
    except OSError as exc:
        raise WorkspaceError("cannot fsync report directory") from exc
    if _read_text_bytes(destination, "report", _MAX_REPORT_BYTES) != data:
        raise WorkspaceError("report read-back mismatch")


def close_run(workspace: str | Path, *, run_id: str) -> dict[str, object]:
    """Close a run once every requested target has a terminal outcome.

    A run is publishable only after this returns ``run_closed``. Targets that
    were requested but not observed are listed in the run report, so a
    report from an interrupted run never reads as complete coverage.
    """
    run_id = _validate_run_id(run_id)
    root = _workspace(workspace)
    state = _state_dir(root)
    # Pending inspection completes interrupted writes, such as a discard that
    # records its outcome, so the manifest is read only after it.
    listing = _collect_pending_reviews(root, None)
    manifest = _read_run_manifest(state, run_id)
    targets: dict[str, Any] = {} if manifest is None else manifest["targets"]
    pending = sorted(
        str(review["target_id"])
        for review in cast("list[dict[str, object]]", listing["reviews"])
        if review.get("run_id") == run_id
    )
    missing = sorted(tid for tid, entry in targets.items() if entry["outcome"] is None)
    blocked = len(cast("list[object]", listing.get("blocked", [])))
    if missing or pending or blocked:
        return {
            "action": "run_incomplete",
            "run_id": run_id,
            "missing": missing,
            "pending": pending,
            "blocked": blocked,
        }
    not_observed = [
        {
            "target_id": tid,
            "name": entry["name"],
            **{
                key: value
                for key, value in entry["outcome"].items()
                if key != "handed_off_to"
            },
        }
        for tid, entry in sorted(targets.items())
        if entry["outcome"]["action"] in _UNOBSERVED_OUTCOMES
    ]
    existing = _read_optional_report(_report_path(_report_dir(root), run_id))
    coverage = "recorded"
    if manifest is not None:
        section = _coverage_section(not_observed, len(targets))
    elif existing is not None and _COVERAGE_START.encode() not in existing:
        # No manifest and no coverage: a run from before run tracking. Say so
        # instead of presenting the report as complete coverage.
        section = _coverage_section(None)
        coverage = "unrecorded"
    else:
        section = None
        if existing is None:
            coverage = "none"
        elif _managed_coverage(existing).startswith(_UNRECORDED_HEADING + "\n"):
            # Only the managed section is authoritative: a material section
            # may quote the same heading from a monitored page.
            coverage = "unrecorded"
    report_path = (
        _write_coverage(root, run_id, section)
        if section is not None
        else None
        if existing is None
        else str(_report_dir(root) / f"{run_id}.md")
    )
    if manifest is not None:
        # Closing removes the manifest: the report already carries its
        # coverage, ingest rejects a run without one, and retained manifests
        # would grow the workspace without bound.
        _remove_run_manifest(state, run_id)
    return {
        "action": "run_closed",
        "run_id": run_id,
        "coverage": coverage,
        "not_observed": not_observed,
        "report_path": report_path,
    }


def _fsync_snapshot_directory(path: Path) -> None:
    try:
        _fsync_directory(path)
    except OSError as exc:
        raise WorkspaceError("cannot fsync snapshot directory") from exc


def _promote_snapshot(
    state: Path,
    *,
    target_id: str,
    expected_sha256: object,
    candidate_sha256: object,
    candidate_source: Path | None = None,
    candidate_data: bytes | None = None,
) -> dict[str, object]:
    """Atomically promote a candidate when its expected baseline matches."""
    state = _workspace(state)
    target_id = _validate_target_id(target_id)
    expected = _validate_sha256(expected_sha256, "expected_sha256", allow_none=True)
    candidate_digest = _validate_sha256(candidate_sha256, "candidate_sha256")
    if candidate_data is None:
        candidate = (
            _candidate_path(state, target_id)
            if candidate_source is None
            else candidate_source
        )
        candidate_data = _read_text_bytes(candidate, "candidate")
    if hashlib.sha256(candidate_data).hexdigest() != candidate_digest:
        raise WorkspaceError("candidate_sha256 does not match candidate")

    snapshots_dir = _ensure_directory(
        state / "snapshots",
        "workspace state/snapshots",
        sync_parent=True,
    )
    destination = snapshots_dir / f"{target_id}.txt"
    current = _read_snapshot(destination)
    current_sha256 = None if current is None else hashlib.sha256(current).hexdigest()
    if current_sha256 == candidate_digest:
        _fsync_snapshot_directory(snapshots_dir)
        _register_baseline(state, target_id)
        return {
            "action": "snapshot_promoted",
            "applied": True,
            "already": True,
            "path": str(destination),
            "sha256": candidate_digest,
        }
    if current_sha256 != expected:
        return {
            "action": "snapshot_conflict",
            "applied": False,
            "current_sha256": current_sha256,
        }

    temporary = _write_temporary_file(destination, candidate_data, "snapshot")
    try:
        previous = _optional_lstat(destination, "snapshot")
        # Whole seconds also work on coarse filesystems. Verify exact readback;
        # this is a promotion identity, never a source for the displayed date.
        stamp = (
            max(time_ns(), 0 if previous is None else previous.st_mtime_ns)
            // 1_000_000_000
            + 1
        ) * 1_000_000_000
        os.utime(temporary, ns=(stamp, stamp))
        if temporary.stat().st_mtime_ns != stamp:
            raise WorkspaceError("snapshot identity precision is unsupported")
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        _try_record_observation(
            state,
            target_id,
            "baseline_updated_at",
            candidate_sha256=candidate_digest,
            snapshot_mtime_ns=str(stamp),
        )
        temporary.replace(destination)
    except OSError as exc:
        raise WorkspaceError("cannot promote snapshot") from exc
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)

    _fsync_snapshot_directory(snapshots_dir)
    durable = _read_snapshot(destination)
    durable_sha256 = None if durable is None else hashlib.sha256(durable).hexdigest()
    if durable_sha256 != candidate_digest:
        raise WorkspaceError("snapshot read-back mismatch")
    _register_baseline(state, target_id)
    return {
        "action": "snapshot_promoted",
        "applied": True,
        "path": str(destination),
        "sha256": candidate_digest,
    }


def _outstanding_sections(
    workspace: Path, run_id: str, target_id: str
) -> list[tuple[str, str | None, str | None]]:
    """Return other targets' accepted, unwritten reports for a run.

    Each is ``(target_id, report, replaces)``; an archive whose receipt is
    durable has already written its section. A non-material decision is
    listed only when it retracts a section (``report`` is ``None``).
    """
    outstanding: list[tuple[str, str | None, str | None]] = []
    if (
        _optional_lstat(workspace / _INTERNAL_DIR / _STATE_DIR, "workspace state")
        is None
    ):
        return outstanding
    state = _state_dir(workspace)
    for other in _pending_target_ids(state):
        if other == target_id:
            continue
        record = _read_recovery_record(state, other)
        if record is None or record["kind"] not in {"decided", "archive"}:
            continue
        report = cast("str | None", record["report"])
        if record["run_id"] != run_id or (
            record["kind"] == "archive"
            and _read_receipt(workspace, str(record["ingestion_id"])) is not None
        ):
            continue
        try:
            replaces = _record_replaces(workspace, state, record)
        except _UnresolvedSectionError:
            # Either choice may still be made; keeping the section needs more.
            replaces = None
        if report is not None or replaces is not None:
            outstanding.append((other, report, replaces))
    return outstanding


def _without_section(report: bytes, target_id: str) -> bytes:
    """Return a run report's bytes with one target's managed section removed."""
    text = report.decode("utf-8")
    start = text.find(f"<!-- wsum:target {target_id}:start -->")
    if start < 0:
        return report
    end_marker = f"<!-- wsum:target {target_id}:end -->"
    end = text.find(end_marker, start)
    if end < 0:
        raise WorkspaceError("report contains invalid managed section")
    return (text[:start].rstrip() + text[end + len(end_marker) :]).encode("utf-8")


def _shrunk_report(
    run_id: str,
    existing: bytes | None,
    outstanding: Sequence[tuple[str, str | None, str | None]],
) -> tuple[bytes | None, list[tuple[str, str]], list[str]]:
    """Return the run report once the accepted decisions shrinking it are written.

    Also returns each outstanding material section as it will be merged, and
    the targets whose decisions shrink the report: a smaller replacement of a
    section, or a non-material retraction of one.
    """
    shrunk = existing
    merged: list[tuple[str, str]] = []
    shrinking: list[str] = []
    for other, other_report, other_replaces in outstanding:
        current = None if existing is None else _section_in(existing, other)
        if other_report is None:
            if current is not None and other_replaces == _text_sha256(current):
                shrunk = _without_section(cast("bytes", shrunk), other)
                shrinking.append(other)
            continue
        section = _merged_section(current, other_report, other_replaces)
        merged.append((other, section))
        if current is None or len(section.encode("utf-8")) >= len(
            current.encode("utf-8")
        ):
            continue
        try:
            rendered = _render_run_report(run_id, other, section, shrunk)
        except _UnrenderableReportError:
            continue
        shrunk = rendered.encode("utf-8")
        shrinking.append(other)
    return shrunk, merged, shrinking


def _rendered_report(
    workspace: Path,
    run_id: str,
    target_id: str,
    report: str,
    replaces: str | None = None,
) -> tuple[Path, bytes]:
    """Return the run report with one accepted report merged, ready to store.

    The target's section becomes :func:`_merged_section`. Raises
    :class:`_UnrenderableReportError` when the content keeps it from being
    stored (a reserved marker, or a run report over the size limit), so a
    decision can be checked before it is accepted. The size limit includes
    the other accepted decisions of the run not yet written, so accepting
    one never leaves another unwritable, and leaves room for the coverage
    section closing the run adds. Those are counted as they will be once
    every one is written, after the replacements and retractions that free
    room: their recovery writes those first (see
    :func:`_withdraw_if_unrenderable`). One that can never be written, even
    alone on that report, is withdrawn when recovered, so nothing is
    reserved for it. A report that fits only once those are written raises
    :class:`_DeferredReportError`: it cannot be written now. Storing a
    report that is already written needs no room.
    """
    workspace = _workspace(workspace)
    run_id = _validate_run_id(run_id)
    target_id = _validate_target_id(target_id)
    report_data = report.encode("utf-8")
    if not report_data or len(report_data) > _MAX_SNAPSHOT_BYTES:
        raise _UnrenderableReportError("report size is invalid")
    destination = _report_path(_report_dir(workspace), run_id)
    existing = _read_optional_report(destination)
    section = _merged_section(
        None if existing is None else _section_in(existing, target_id),
        report,
        replaces,
    )
    report_data = _render_run_report(run_id, target_id, section, existing).encode(
        "utf-8"
    )
    if report_data == existing:
        return destination, report_data
    shrunk, merged, _ = _shrunk_report(
        run_id, existing, _outstanding_sections(workspace, run_id, target_id)
    )
    final = _render_run_report(run_id, target_id, section, shrunk).encode("utf-8")
    for other, other_section in merged:
        try:
            alone = _render_run_report(run_id, other, other_section, shrunk)
            grown = _render_run_report(run_id, other, other_section, final)
        except _UnrenderableReportError:
            continue
        if len(alone.encode("utf-8")) <= _MAX_SNAPSHOT_BYTES:
            final = grown.encode("utf-8")
    if len(final) > _MAX_SNAPSHOT_BYTES:
        raise _UnrenderableReportError("report size is invalid")
    if len(report_data) > _MAX_SNAPSHOT_BYTES:
        raise _DeferredReportError(
            "report size is invalid until the run's other accepted decisions "
            "that free room are written; settle those (see pending), then "
            "repeat the decision"
        )
    return destination, report_data


_SHRINKS_IN_PROGRESS: ContextVar[frozenset[str]] = ContextVar(
    "_SHRINKS_IN_PROGRESS", default=frozenset()
)


def _write_shrinking_decisions(workspace: Path, run_id: str, target_id: str) -> None:
    """Complete the run's other accepted decisions that free report room.

    A decision accepted earlier may fit only after those are written, so they
    are recovered first instead of the decision being withdrawn. Targets
    already doing this are skipped, so recoveries never recurse endlessly.
    One that cannot complete now leaves the waiting decision accepted.
    """
    state = _state_dir(workspace)
    existing = _read_optional_report(_report_path(_report_dir(workspace), run_id))
    _, _, shrinking = _shrunk_report(
        run_id, existing, _outstanding_sections(workspace, run_id, target_id)
    )
    active = _SHRINKS_IN_PROGRESS.get()
    token = _SHRINKS_IN_PROGRESS.set(active | {target_id, *shrinking})
    try:
        for other in shrinking:
            if other not in active:
                # A failure is reported by that target's own recovery; this
                # decision then waits (see :class:`_DeferredReportError`).
                with suppress(WorkspaceError):
                    _recover_pending(state, other)
    finally:
        _SHRINKS_IN_PROGRESS.reset(token)


def _write_report(
    workspace: Path,
    run_id: str,
    target_id: str,
    report: str,
    replaces: str | None = None,
) -> Path:
    """Atomically merge one accepted report into its run-level report."""
    destination, report_data = _rendered_report(
        workspace, run_id, target_id, report, replaces
    )
    _store_report(destination, report_data)
    return destination


def _remove_report_section(root: Path, run_id: str, target_id: str) -> None:
    """Remove a target's managed section, if present, from an existing run report."""
    destination = _report_path(_report_dir(root), run_id)
    data = _read_text_bytes(destination, "report", _MAX_REPORT_BYTES)
    remaining = _without_section(data, target_id)
    if remaining is data:
        return
    if b"<!-- wsum:target " in remaining:
        _store_report(destination, remaining)
        return
    # Without any section the run reported no material change, and such a
    # run has no report: a header alone must never be delivered.
    try:
        destination.unlink()
        _fsync_directory(destination.parent)
    except OSError as exc:
        raise WorkspaceError("cannot remove report") from exc


def _monitor_target_from_source(
    state: Path,
    target: Mapping[str, object],
    run_id: str,
    source_arguments: Sequence[str],
    *,
    link_depth: int = _DEFAULT_LINK_DEPTH,
    max_links: int = _MAX_LINKS,
    agent_documents: Mapping[str, Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """Run one target through the normal transaction flow from any safe source."""
    target_id = _validate_target_id(target["target_id"])
    _recover_pending(state, target_id)
    snapshots = _ensure_directory(
        state / "snapshots", "snapshot directory", sync_parent=True
    )
    previous = snapshots / f"{target_id}.txt"
    _require_baseline_integrity(state, target_id, previous)
    candidate_data: bytes | None = None
    with tempfile.TemporaryDirectory(prefix=".monitor-", dir=state) as staging:
        candidate = Path(staging) / "candidate.txt"
        arguments = [*source_arguments, "--output", str(candidate)]
        if previous.exists():
            arguments.extend(["--previous", str(previous)])
        namespace = monitor._parser().parse_args(  # pyright: ignore[reportPrivateUsage]
            arguments
        )
        result = monitor.run(namespace)
        link_collection = result.get("links")
        has_links = (
            bool(link_collection)
            or bool(getattr(link_collection, "omitted_hashes", ()))
            or bool(getattr(link_collection, "overflow_count", 0))
        )
        if link_depth > 0 and result.get("status") == "changed" and has_links:
            link_review = _follow_added_links(
                result,
                _read_snapshot(previous) or b"",
                source_url=str(target["url"]),
                link_depth=link_depth,
                max_links=max_links,
                agent_documents=agent_documents,
            )
            missing = link_review.pop("missing", None)
            if missing:
                # Nothing is recorded until the agent supplies every needed URL.
                return {"action": "agent_links_required", "urls": missing}
            result["link_review"] = link_review
        if result.get("status") in {"baseline", "changed"} or result.get(
            "baseline_upgrade"
        ):
            candidate_data = _read_text_bytes(candidate, "candidate")
    return _handle_monitor_result(
        state, target, result, run_id, candidate_data=candidate_data
    )


def _monitor_target(
    state: Path,
    target: Mapping[str, object],
    run_id: str,
    *,
    link_depth: int = _DEFAULT_LINK_DEPTH,
    max_links: int = _MAX_LINKS,
) -> dict[str, object]:
    return _monitor_target_from_source(
        state,
        target,
        run_id,
        ["--url", str(target["url"])],
        link_depth=link_depth,
        max_links=max_links,
    )


def _validate_link_options(link_depth: int, max_links: int) -> None:
    """Validate configurable link traversal limits."""
    if type(link_depth) is not int or link_depth < 0:
        raise WorkspaceError("link_depth must be a non-negative integer")
    if type(max_links) is not int or not 1 <= max_links <= _MAX_LINKS:
        raise WorkspaceError(f"max_links must be an integer from 1 to {_MAX_LINKS}")


def _follow_added_links(  # ruff: ignore[too-many-locals, too-many-statements]
    result: Mapping[str, object],
    previous: bytes,
    *,
    source_url: str = "",
    link_depth: int = _DEFAULT_LINK_DEPTH,
    max_links: int = _MAX_LINKS,
    agent_documents: Mapping[str, Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """Fetch newly added navigation links breadth-first within shared budgets.

    With ``agent_documents`` nothing is fetched: documents come from the host
    agent's manifest, and URLs it does not cover are returned as ``missing``.
    """
    _validate_link_options(link_depth, max_links)
    if link_depth == 0:
        return {"documents": [], "omitted": 0, "incomplete": False}

    link_collection = result["links"]
    links = cast("dict[str, str]", link_collection)
    previous_hashes = set(_NAVIGATION_HASH_RE.findall(previous.decode("utf-8")))
    omitted_hashes = set(getattr(link_collection, "omitted_hashes", ()))
    existing_urls = {url for digest, url in links.items() if digest in previous_hashes}
    source_urls = {str(result["source_url"]).split("#", 1)[0], source_url}
    added = sorted(set(links.values()) - existing_urls - source_urls)
    queue = [(url, 1) for url in added[:max_links]]
    seen = set(source_urls)
    seen.update(url for url, _depth in queue)
    scheduled = len(queue)
    documents: list[dict[str, object]] = []
    omitted = len(omitted_hashes - previous_hashes)
    omitted += getattr(link_collection, "overflow_count", 0)
    omitted += max(0, len(added) - max_links)
    incomplete = omitted > 0
    deadline = monotonic() + _LINK_TIMEOUT
    remaining_bytes = _MAX_LINK_TOTAL_BYTES
    review_bytes = _MAX_LINK_REVIEW_BYTES
    index = 0
    missing: list[str] = []
    while index < len(queue):
        remaining_time = deadline - monotonic()
        if remaining_time <= 0 or remaining_bytes <= 0 or review_bytes <= 0:
            omitted += len(queue) - index
            incomplete = True
            break
        url, depth = queue[index]
        index += 1
        entry: dict[str, object] = {"url": url}
        byte_limit = min(remaining_bytes, _MAX_LINK_BYTES)
        supplied = None if agent_documents is None else agent_documents.get(url)
        if agent_documents is not None and supplied is None:
            missing.append(url)
            continue
        try:
            child_links = monitor.LinkCollection() if depth < link_depth else None
            if supplied is None:
                document = monitor.fetch_document(
                    url, timeout=min(remaining_time, 30.0), max_bytes=byte_limit
                )
                text = _linked_document_text(document, links=child_links)
            else:
                document, text = _agent_linked_document(
                    url, supplied, max_bytes=byte_limit, links=child_links
                )
                # Extracted text carries no links of its own: without a link
                # list, deeper traversal from this document was not possible.
                incomplete = incomplete or (
                    child_links is not None
                    and "links" not in supplied
                    and str(supplied["content_type"]).split(";", 1)[0].strip().lower()
                    in {"", "text/plain"}
                )
            bounded = monitor._utf8_prefix(  # pyright: ignore[reportPrivateUsage]
                text, min(review_bytes, _MAX_LINK_TEXT_BYTES)
            )
            truncated = bounded != text
            entry.update({
                "source_url": document.source_url,
                "text": bounded,
                "truncated": truncated,
                "fidelity": "verbatim",
            })
            review_bytes -= len(bounded.encode("utf-8"))
            incomplete = incomplete or truncated
            byte_limit = len(document.body)
            if child_links is not None:
                child_omitted = (
                    len(child_links.omitted_hashes) + child_links.overflow_count
                )
                omitted += child_omitted
                incomplete = incomplete or child_omitted > 0
                seen.add(document.source_url.split("#", 1)[0])
                for nested_url in sorted(set(child_links.values())):
                    if nested_url in seen:
                        continue
                    seen.add(nested_url)
                    if scheduled >= max_links:
                        omitted += 1
                        incomplete = True
                        continue
                    queue.append((nested_url, depth + 1))
                    scheduled += 1
        except (monitor.MonitorError, OSError, ValueError) as exc:
            entry["error"] = str(exc)
            incomplete = True
        # Reserve the full allowance for failed requests, actual bytes on success.
        remaining_bytes -= byte_limit
        documents.append(entry)
    review: dict[str, object] = {
        "documents": documents,
        "omitted": omitted,
        "incomplete": incomplete,
    }
    if missing:
        review["missing"] = missing
    return review


def _read_agent_linked_documents(path: Path) -> dict[str, dict[str, object]]:
    """Read the host agent's manifest of linked documents it fetched.

    The manifest is a JSON array of ``{"url", "input", "content_type",
    "fidelity"}`` objects (optionally with ``source_url`` and a ``links``
    JSON-array path)
    or ``{"url", "error"}`` objects for URLs the agent could not fetch.
    """
    try:
        data = monitor._read_regular_file_limited(  # pyright: ignore[reportPrivateUsage]
            path, _MAX_AGENT_MANIFEST_BYTES, "--linked-documents"
        )
        with _integer_text_limit():
            value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceError("--linked-documents must be a UTF-8 JSON array") from exc
    if not isinstance(value, list) or len(cast("list[object]", value)) > (
        _MAX_AGENT_MANIFEST_ENTRIES
    ):
        raise WorkspaceError("--linked-documents must be a JSON array of entries")
    documents: dict[str, dict[str, object]] = {}
    for raw in cast("list[object]", value):
        if not isinstance(raw, dict):
            raise WorkspaceError("--linked-documents entry is invalid")
        entry = cast("dict[str, object]", raw)
        keys = set(entry)
        if (
            not (
                keys == {"url", "error"}
                or {"url", "input", "content_type", "fidelity"}
                <= keys
                <= {"url", "input", "content_type", "fidelity", "source_url", "links"}
            )
            or not all(isinstance(item, str) for item in entry.values())
            or entry.get("fidelity", "verbatim") not in _FETCH_FIDELITIES
        ):
            raise WorkspaceError("--linked-documents entry is invalid")
        url = _validate_url(str(entry["url"]))
        if url in documents:
            raise WorkspaceError("--linked-documents repeats a URL")
        documents[url] = entry
    return documents


def _agent_linked_document(
    url: str,
    supplied: Mapping[str, object],
    *,
    max_bytes: int,
    links: monitor.LinkCollection | None,
) -> tuple[monitor.Document, str]:
    """Read one agent-fetched linked document and its optional link list."""
    if "error" in supplied:
        message = f"agent fetch failed: {supplied['error']}"[:_MAX_AGENT_ERROR_CHARS]
        raise monitor.MonitorError(message)
    if supplied["fidelity"] != "verbatim":
        # A summarized child is not source text and must never be quotable.
        message = "agent fetch was partial (summarized or truncated)"
        raise monitor.MonitorError(message)
    try:
        source_url = _validate_url(str(supplied.get("source_url", url)))
    except WorkspaceError as exc:
        # A rejected agent-supplied URL fails only this linked document.
        raise monitor.MonitorError(str(exc)) from exc
    document = monitor.read_document(
        Path(str(supplied["input"])),
        source_url=source_url,
        content_type=str(supplied["content_type"]),
        max_bytes=max_bytes,
    )
    text = _linked_document_text(document, links=links)
    if links is not None and "links" in supplied:
        for destination in monitor._read_navigation_links(  # pyright: ignore[reportPrivateUsage]
            Path(str(supplied["links"]))
        ):
            monitor._collect_link(links, destination)  # pyright: ignore[reportPrivateUsage]
    return document, text


def _linked_document_text(
    document: monitor.Document, *, links: dict[str, str] | None = None
) -> str:
    """Normalize child content and reject empty extraction."""
    text = monitor.normalize_document(document, links=links)
    if not text:
        raise monitor.MonitorError("normalization produced empty content")
    return text


def _validate_link_review(value: object) -> dict[str, object]:
    """Validate the bounded persisted child-document review context."""
    if not isinstance(value, dict):
        raise WorkspaceError("pending link review is invalid")
    review = cast("dict[str, object]", value)
    if set(review) != {
        "documents",
        "omitted",
        "incomplete",
    }:
        raise WorkspaceError("pending link review is invalid")
    documents = review["documents"]
    omitted = review["omitted"]
    if (
        not isinstance(documents, list)
        or len(cast("list[object]", documents)) > _MAX_LINKS
        or type(omitted) is not int
        or omitted < 0
        or type(review["incomplete"]) is not bool
    ):
        raise WorkspaceError("pending link review is invalid")
    for entry in cast("list[object]", documents):
        if not isinstance(entry, dict):
            raise WorkspaceError("pending link review is invalid")
        item = cast("dict[str, object]", entry)
        # Entries without ``fidelity`` predate the child fidelity contract;
        # they stay readable but their text is never admissible evidence.
        if (
            set(item)
            not in (
                {"url", "error"},
                {"url", "source_url", "text", "truncated"},
                {"url", "source_url", "text", "truncated", "fidelity"},
            )
            or item.get("fidelity", "verbatim") != "verbatim"
        ):
            raise WorkspaceError("pending link review is invalid")
        for field in set(item) - {"truncated"}:
            if not isinstance(item[field], str):
                raise WorkspaceError("pending link review is invalid")
        _validate_url(str(item["url"]))
        if "truncated" in item and type(item["truncated"]) is not bool:
            raise WorkspaceError("pending link review is invalid")
    return review


def _optional_lstat(path: Path, description: str) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise WorkspaceError(f"cannot stat {description}") from exc


def _remove_pending(state: Path, target_id: str) -> None:
    pending = _ensure_directory(
        state / "pending", "pending directory", sync_parent=True
    )
    target_id = _validate_target_id(target_id)
    target = pending / target_id
    info = _optional_lstat(target, "pending target")
    if info is not None and (
        stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode)
    ):
        raise WorkspaceError("pending target must be a non-symlink directory")
    try:
        if info is not None:
            shutil.rmtree(target)
        _fsync_directory(pending)
    except OSError as exc:
        raise WorkspaceError("cannot remove pending transaction") from exc


def _serialize_pending(payload: Mapping[str, object]) -> bytes:
    """Preflight the complete escaped transaction against its backup ceiling."""
    _validate_pending_context(payload)
    with _integer_text_limit():
        data = (json.dumps(payload, sort_keys=True) + "\n").encode()
    if len(data) > _MAX_SNAPSHOT_BYTES:
        raise WorkspaceError("pending decision size is invalid")
    return data


def _write_pending_file(destination: Path, payload: Mapping[str, object]) -> None:
    data = _serialize_pending(payload)
    temporary = _write_temporary_file(destination, data, "pending state")
    try:
        temporary.replace(destination)
    except OSError as exc:
        raise WorkspaceError("cannot persist pending decision state") from exc
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
    try:
        _fsync_directory(destination.parent)
    except OSError as exc:
        raise WorkspaceError("cannot fsync pending directory") from exc


def _recovery_directory(state: Path, *, create: bool) -> Path | None:
    path = state / _PENDING_RECOVERY_DIR
    if create:
        directory = _ensure_directory(
            path,
            "pending recovery directory",
            sync_parent=True,
        )
    else:
        info = _optional_lstat(path, "pending recovery directory")
        if info is None:
            return None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise WorkspaceError(
                "pending recovery directory must be a non-symlink directory"
            )
        directory = path
    try:
        mode = stat.S_IMODE(directory.lstat().st_mode)
    except OSError as exc:
        raise WorkspaceError("cannot stat pending recovery directory") from exc
    if mode & 0o077:
        raise WorkspaceError("pending recovery directory must be private")
    return directory


def _decode_recovery_backup(value: object) -> bytes | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise WorkspaceError("pending recovery record is invalid")
    try:
        data = base64.b64decode(value.encode("ascii"), validate=True)
    except (UnicodeEncodeError, ValueError) as exc:
        raise WorkspaceError("pending recovery record is invalid") from exc
    if len(data) > _MAX_SNAPSHOT_BYTES:
        raise WorkspaceError("pending recovery record is too large")
    return data


def _validate_decision_record(record: Mapping[str, object]) -> None:
    revision = record.get("revision")
    report = record.get("report")
    run_id = record.get("run_id")
    valid_ids = (
        isinstance(revision, str)
        and _REVISION_RE.fullmatch(revision) is not None
        and isinstance(run_id, str)
        and _RUN_ID_RE.fullmatch(run_id) is not None
    )
    if (
        set(record) - {"replaces"}
        != {"kind", "report", "revision", "run_id", "target_id", "version"}
        or not valid_ids
        or not (report is None or (isinstance(report, str) and report))
    ):
        raise WorkspaceError("pending recovery record is invalid")
    replaces = record.get("replaces")
    if replaces is not None and (
        not isinstance(replaces, str) or not _SHA256_RE.fullmatch(replaces)
    ):
        raise WorkspaceError("pending recovery record is invalid")


def _validate_recovery_record(value: object, target_id: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise WorkspaceError("pending recovery record is invalid")
    record = cast("dict[str, object]", value)
    kind = record.get("kind")
    if kind == "archive":
        if (
            record.get("version") != _ARCHIVE_INTENT_VERSION
            or record.get("target_id") != target_id
        ):
            raise WorkspaceError("pending recovery record is invalid")
        return _validate_archive_intent(record)
    if (
        type(record.get("version")) is not int
        or record["version"] != _RECOVERY_RECORD_VERSION
        or record.get("target_id") != target_id
    ):
        raise WorkspaceError("pending recovery record is invalid")
    if kind == "replace":
        if set(record) != {
            "group_dir_existed",
            "kind",
            "old_candidate",
            "old_state",
            "target_id",
            "version",
        }:
            raise WorkspaceError("pending recovery record is invalid")
        if not isinstance(record.get("group_dir_existed"), bool):
            raise WorkspaceError("pending recovery record is invalid")
        _decode_recovery_backup(record.get("old_state"))
        _decode_recovery_backup(record.get("old_candidate"))
    elif kind == "commit":
        if set(record) != {"kind", "revision", "target_id", "version"}:
            raise WorkspaceError("pending recovery record is invalid")
        if not isinstance(record.get("revision"), str) or not _REVISION_RE.fullmatch(
            cast("str", record.get("revision"))
        ):
            raise WorkspaceError("pending recovery record is invalid")
    elif kind == "decided":
        _validate_decision_record(record)
    elif kind == "cleanup":
        purpose = record.get("purpose")
        if set(record) - {"section"} != {
            "kind",
            "material",
            "purpose",
            "report_sha256",
            "revision",
            "run_id",
            "target_id",
            "version",
        } or ("section" in record and purpose != "discard"):
            raise WorkspaceError("pending recovery record is invalid")
        if purpose == "discard":
            if any(
                record.get(field) is not None
                for field in ("material", "report_sha256", "revision", "run_id")
            ) or record.get("section") not in {None, "keep", "retract"}:
                raise WorkspaceError("pending recovery record is invalid")
        elif purpose == "finalize":
            revision = record.get("revision")
            material = record.get("material")
            report_sha256 = record.get("report_sha256")
            run_id = record.get("run_id")
            if (
                not isinstance(revision, str)
                or not _REVISION_RE.fullmatch(revision)
                or not isinstance(material, bool)
                or not isinstance(run_id, str)
                or not _RUN_ID_RE.fullmatch(run_id)
            ):
                raise WorkspaceError("pending recovery record is invalid")
            if material:
                if not isinstance(report_sha256, str) or not _SHA256_RE.fullmatch(
                    report_sha256
                ):
                    raise WorkspaceError("pending recovery record is invalid")
            elif report_sha256 is not None:
                raise WorkspaceError("pending recovery record is invalid")
        else:
            raise WorkspaceError("pending recovery record is invalid")
    else:
        raise WorkspaceError("pending recovery record is invalid")
    return record


def _read_recovery_file(
    path: Path, target_id: str, description: str
) -> dict[str, object] | None:
    info = _optional_lstat(path, description)
    if info is None:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise WorkspaceError(f"{description} must be a regular non-symlink file")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise WorkspaceError(f"{description} must be private")
    if info.st_size <= 0 or info.st_size > _MAX_RECOVERY_RECORD_BYTES:
        raise WorkspaceError(f"{description} size is invalid")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceError(f"{description} is invalid") from exc
    return _validate_recovery_record(value, target_id)


def _recovery_record_path(state: Path, target_id: str) -> Path | None:
    directory = _recovery_directory(state, create=False)
    if directory is None:
        return None
    return directory / f"{_validate_target_id(target_id)}.json"


def _commit_record_path(state: Path, target_id: str) -> Path | None:
    directory = _recovery_directory(state, create=False)
    if directory is None:
        return None
    # Appending the suffix avoids collisions with another target ID containing dots.
    return directory / f"{_validate_target_id(target_id)}.json.commit"


def _read_recovery_record(state: Path, target_id: str) -> dict[str, object] | None:
    target_id = _validate_target_id(target_id)
    path = _recovery_record_path(state, target_id)
    if path is None:
        return None
    record = _read_recovery_file(path, target_id, "pending recovery record")
    if record is not None and record.get("kind") == "commit":
        raise WorkspaceError("pending recovery record is invalid")
    return record


def _read_commit_record(state: Path, target_id: str) -> dict[str, object] | None:
    target_id = _validate_target_id(target_id)
    path = _commit_record_path(state, target_id)
    if path is None:
        return None
    record = _read_recovery_file(path, target_id, "pending commit record")
    if record is not None and record.get("kind") != "commit":
        raise WorkspaceError("pending commit record is invalid")
    return record


def _write_recovery_record_at(
    state: Path, record: Mapping[str, object], *, commit: bool
) -> None:
    target_id = _validate_target_id(record.get("target_id"))
    normalized = _validate_recovery_record(dict(record), target_id)
    if commit and normalized.get("kind") != "commit":
        raise WorkspaceError("pending commit record is invalid")
    data = (json.dumps(normalized, sort_keys=True) + "\n").encode()
    if not data or len(data) > _MAX_RECOVERY_RECORD_BYTES:
        raise WorkspaceError("pending recovery record size is invalid")
    directory = _recovery_directory(state, create=True)
    if directory is None:
        raise WorkspaceError("pending recovery directory is unavailable")
    path = directory / (f"{target_id}.json.commit" if commit else f"{target_id}.json")
    description = "pending commit record" if commit else "pending recovery record"
    current = _optional_lstat(path, description)
    if current is not None and (
        stat.S_ISLNK(current.st_mode)
        or not stat.S_ISREG(current.st_mode)
        or stat.S_IMODE(current.st_mode) & 0o077
    ):
        raise WorkspaceError(f"{description} is unsafe")
    temporary = _write_temporary_file(path, data, description)
    try:
        temporary.replace(path)
    except OSError as exc:
        raise WorkspaceError(f"cannot persist {description}") from exc
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
    try:
        _fsync_directory(directory)
    except OSError as exc:
        raise WorkspaceError(f"cannot fsync {description} directory") from exc


def _write_recovery_record(state: Path, record: Mapping[str, object]) -> None:
    _write_recovery_record_at(state, record, commit=False)


def _write_commit_record(state: Path, record: Mapping[str, object]) -> None:
    _write_recovery_record_at(state, record, commit=True)


def _retire_recovery_file(
    state: Path,
    target_id: str,
    *,
    commit: bool,
    ignore_errors: bool,
) -> None:
    directory = _recovery_directory(state, create=False)
    if directory is None:
        return
    target_id = _validate_target_id(target_id)
    path = directory / (f"{target_id}.json.commit" if commit else f"{target_id}.json")
    description = "pending commit record" if commit else "pending recovery record"
    info = _optional_lstat(path, description)
    if info is None:
        return
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise WorkspaceError(f"{description} is unsafe")
    try:
        path.unlink()
        _fsync_directory(directory)
    except OSError as exc:
        if not ignore_errors:
            raise WorkspaceError(f"cannot retire {description}") from exc


def _retire_recovery_record(
    state: Path, target_id: str, *, ignore_errors: bool = False
) -> None:
    _retire_recovery_file(state, target_id, commit=False, ignore_errors=ignore_errors)


def _retire_commit_record(
    state: Path, target_id: str, *, ignore_errors: bool = False
) -> None:
    _retire_recovery_file(state, target_id, commit=True, ignore_errors=ignore_errors)


def _read_transaction_backup(path: Path, description: str) -> bytes | None:
    info = _optional_lstat(path, description)
    if info is None:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise WorkspaceError(f"{description} must be a regular non-symlink file")
    return _read_text_bytes(path, description)


def _capture_pending_replacement(state: Path, target_id: str) -> dict[str, object]:
    pending = _ensure_directory(
        state / "pending", "pending directory", sync_parent=True
    )
    existing = _existing_pending_paths(state, target_id)
    if existing is None:
        old_state = old_candidate = None
    else:
        old_state = _read_transaction_backup(existing[0], "pending decision")
        old_candidate = _read_transaction_backup(existing[1], "candidate")
    group_dir = pending / target_id
    group_info = _optional_lstat(group_dir, "pending target")
    group_dir_existed = group_info is not None
    if group_dir_existed and (
        stat.S_ISLNK(group_info.st_mode) or not stat.S_ISDIR(group_info.st_mode)
    ):
        raise WorkspaceError("pending target must be a non-symlink directory")
    return {
        "group_dir_existed": group_dir_existed,
        "kind": "replace",
        "old_candidate": (
            None if old_candidate is None else base64.b64encode(old_candidate).decode()
        ),
        "old_state": (
            None if old_state is None else base64.b64encode(old_state).decode()
        ),
        "target_id": target_id,
        "version": _RECOVERY_RECORD_VERSION,
    }


def _write_pending_candidate(destination: Path, data: bytes) -> None:
    temporary = _write_temporary_file(destination, data, "pending candidate")
    try:
        temporary.replace(destination)
    except OSError as exc:
        raise WorkspaceError("cannot persist pending candidate") from exc
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
    try:
        _fsync_directory(destination.parent)
    except OSError as exc:
        raise WorkspaceError("cannot fsync pending candidate directory") from exc
    if _read_text_bytes(destination, "candidate") != data:
        raise WorkspaceError("pending candidate read-back mismatch")


def _restore_transaction_file(path: Path, data: bytes | None, description: str) -> None:
    info = _optional_lstat(path, description)
    if data is None:
        if info is None:
            return
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise WorkspaceError(f"{description} must be a regular non-symlink file")
        try:
            path.unlink()
        except OSError as exc:
            raise WorkspaceError(f"cannot restore {description}") from exc
        return
    _ensure_directory(path.parent, f"{description} directory", sync_parent=True)
    if info is not None and (
        stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
    ):
        raise WorkspaceError(f"{description} must be a regular non-symlink file")
    temporary = _write_temporary_file(path, data, description)
    try:
        temporary.replace(path)
    except OSError as exc:
        raise WorkspaceError(f"cannot restore {description}") from exc
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
    try:
        _fsync_directory(path.parent)
    except OSError as exc:
        raise WorkspaceError(f"cannot fsync {description} directory") from exc
    if _read_text_bytes(path, description) != data:
        raise WorkspaceError(f"{description} read-back mismatch")


def _remove_pending_write_temporaries(directory: Path) -> None:
    try:
        entries = tuple(directory.iterdir())
    except OSError as exc:
        raise WorkspaceError("cannot inspect pending target directory") from exc
    prefixes = (".candidate.txt.", ".state.json.")
    for path in entries:
        if not path.name.endswith(".tmp") or not path.name.startswith(prefixes):
            continue
        info = _optional_lstat(path, "pending temporary file")
        if info is None:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise WorkspaceError("pending temporary file must be regular")
        try:
            path.unlink()
        except OSError as exc:
            raise WorkspaceError("cannot remove pending temporary file") from exc


def _restore_pending_replacement(state: Path, record: Mapping[str, object]) -> None:
    target_id = _validate_target_id(record.get("target_id"))
    pending = _ensure_directory(
        state / "pending", "pending directory", sync_parent=True
    )
    target = pending / target_id
    target_info = _optional_lstat(target, "pending target")
    if target_info is not None and (
        stat.S_ISLNK(target_info.st_mode) or not stat.S_ISDIR(target_info.st_mode)
    ):
        raise WorkspaceError("pending target must be a non-symlink directory")

    old_state = _decode_recovery_backup(record.get("old_state"))
    old_candidate = _decode_recovery_backup(record.get("old_candidate"))
    if record["group_dir_existed"]:
        target = _ensure_directory(target, "pending target directory", sync_parent=True)
        _remove_pending_write_temporaries(target)
        _restore_transaction_file(target / "candidate.txt", old_candidate, "candidate")
        _restore_transaction_file(target / "state.json", old_state, "pending decision")
        try:
            _fsync_directory(target)
        except OSError as exc:
            raise WorkspaceError("cannot fsync restored pending transaction") from exc
    elif target_info is not None:
        _remove_pending_write_temporaries(target)
        _restore_transaction_file(target / "candidate.txt", None, "candidate")
        _restore_transaction_file(target / "state.json", None, "pending decision")
        try:
            target.rmdir()
        except OSError as exc:
            raise WorkspaceError("cannot restore pending target directory") from exc

    try:
        _fsync_directory(pending)
    except OSError as exc:
        raise WorkspaceError("cannot fsync restored pending transaction") from exc


def _finalize_cleanup_record(
    target_id: str,
    revision: str,
    material: bool,
    report: str | None,
    run_id: str,
) -> dict[str, object]:
    return {
        "kind": "cleanup",
        "material": material,
        "purpose": "finalize",
        "report_sha256": (
            None
            if report is None
            else hashlib.sha256(report.encode("utf-8")).hexdigest()
        ),
        "revision": revision,
        "run_id": _validate_run_id(run_id),
        "target_id": _validate_target_id(target_id),
        "version": _RECOVERY_RECORD_VERSION,
    }


def _complete_cleanup_record(state: Path, record: Mapping[str, object]) -> None:
    target_id = _validate_target_id(record.get("target_id"))
    if record.get("purpose") == "discard":
        _settle_discarded_review(state, target_id, record.get("section"))
    _remove_pending(state, target_id)
    _retire_recovery_record(state, target_id, ignore_errors=True)


def _replacement_matches_commit(
    state: Path, target_id: str, commit: Mapping[str, object]
) -> bool:
    target_id = _validate_target_id(target_id)
    state_info = _optional_lstat(state, "workspace state directory")
    if (
        state_info is None
        or stat.S_ISLNK(state_info.st_mode)
        or not stat.S_ISDIR(state_info.st_mode)
    ):
        raise WorkspaceError("workspace state must be a non-symlink directory")
    pending_dir = state / "pending"
    target_dir = state / "pending" / target_id
    for directory, description in (
        (pending_dir, "pending directory"),
        (target_dir, "pending target directory"),
    ):
        info = _optional_lstat(directory, description)
        if info is None:
            return False
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise WorkspaceError(f"{description} must be a non-symlink directory")
    state_path = target_dir / "state.json"
    candidate_path = target_dir / "candidate.txt"
    state_info = _optional_lstat(state_path, "pending decision")
    candidate_info = _optional_lstat(candidate_path, "candidate")
    if state_info is None or candidate_info is None:
        return False
    if stat.S_ISLNK(state_info.st_mode) or not stat.S_ISREG(state_info.st_mode):
        raise WorkspaceError("pending decision must be a regular non-symlink file")
    if stat.S_ISLNK(candidate_info.st_mode) or not stat.S_ISREG(candidate_info.st_mode):
        raise WorkspaceError("candidate must be a regular non-symlink file")
    try:
        pending = _read_pending_json(state_path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, WorkspaceError):
        return False
    if not isinstance(pending, dict):
        return False
    pending = cast("dict[str, object]", pending)
    if frozenset(pending) not in _PENDING_FIELD_SETS:
        return False
    if pending.get("target_id") != target_id or pending.get("revision") != commit.get(
        "revision"
    ):
        return False
    run_id = pending.get("run_id")
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        return False
    if type(pending.get("diff_truncated")) is not bool:
        return False
    try:
        _validate_pending_context(pending)
    except WorkspaceError:
        return False
    candidate_data = _read_text_bytes(candidate_path, "candidate")
    try:
        candidate_sha256 = _validate_sha256(
            pending.get("candidate_sha256"), "candidate_sha256"
        )
        _validate_sha256(
            pending.get("expected_sha256"), "expected_sha256", allow_none=True
        )
    except WorkspaceError:
        return False
    return hashlib.sha256(candidate_data).hexdigest() == candidate_sha256


def _replacement_previous_revision(record: Mapping[str, object]) -> str | None:
    old_state = _decode_recovery_backup(record.get("old_state"))
    if old_state is None:
        return None
    try:
        with _integer_text_limit():
            value = json.loads(old_state.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceError("pending recovery record is invalid") from exc
    if not isinstance(value, dict):
        raise WorkspaceError("pending recovery record is invalid")
    _validate_pending_context(cast("dict[str, object]", value))
    previous = cast("dict[str, object]", value).get("revision")
    if not isinstance(previous, str) or not _REVISION_RE.fullmatch(previous):
        raise WorkspaceError("pending recovery record is invalid")
    return previous


def _recover_pending(
    state: Path, target_id: str, *, revision: str | None = None
) -> dict[str, object] | None:
    target_id = _validate_target_id(target_id)
    record = _read_recovery_record(state, target_id)
    if record is not None and record["kind"] == "archive":
        # An archive obligation completes (or stays blocked) before any other
        # recovery, discard, or replacement may touch the pending evidence.
        with suppress(_WithdrawnDecisionError):
            _complete_archive(state.parent.parent, state, record)
        return None
    commit = _read_commit_record(state, target_id)
    if commit is not None:
        if record is None:
            # The undo record is retired only after the commit marker is durable.
            _retire_commit_record(state, target_id)
            return None
        if record.get("kind") != "replace":
            raise WorkspaceError("pending recovery records conflict")
        if revision is None:
            raise WorkspaceError(
                "pending replacement recovery requires a decision revision"
            )
        if revision == commit.get("revision"):
            if not _replacement_matches_commit(state, target_id, commit):
                raise WorkspaceError("pending committed replacement is incomplete")
            _retire_recovery_record(state, target_id)
            _retire_commit_record(state, target_id)
            return None
        if revision != _replacement_previous_revision(record):
            raise WorkspaceError("decision revision does not match pending replacement")
        # Remove the commit marker durably before restoring the prior review. If
        # this fails, leave both records intact so finalize can choose by revision.
        _retire_commit_record(state, target_id)
        _restore_pending_replacement(state, record)
        _retire_recovery_record(state, target_id)
        return None
    if record is None:
        return None
    kind = record["kind"]
    if kind == "replace":
        _restore_pending_replacement(state, record)
        _retire_recovery_record(state, target_id)
        return None
    if kind == "decided":
        # An accepted decision is never dropped: discard, replacement, and
        # reads complete it exactly as the interrupted finalize would have.
        with suppress(_WithdrawnDecisionError):
            _complete_decision(state.parent.parent, state, record)
        return None
    _complete_cleanup_record(state, record)
    return record


def _install_pending_replacement(
    state: Path,
    payload: Mapping[str, object],
    candidate_data: bytes,
) -> None:
    target_id = _validate_target_id(payload.get("target_id"))
    pending = _ensure_directory(
        state / "pending", "pending directory", sync_parent=True
    )
    target = _ensure_directory(
        pending / target_id,
        "pending target directory",
        sync_parent=True,
    )
    _write_pending_candidate(target / "candidate.txt", candidate_data)
    _write_pending_file(target / "state.json", payload)

    durable_candidate = _read_text_bytes(target / "candidate.txt", "candidate")
    if durable_candidate != candidate_data:
        raise WorkspaceError("pending candidate read-back mismatch")
    durable_state = _read_pending(state, target_id)
    if durable_state != dict(payload):
        raise WorkspaceError("pending decision read-back mismatch")

    _write_commit_record(
        state,
        {
            "kind": "commit",
            "revision": payload["revision"],
            "target_id": target_id,
            "version": _RECOVERY_RECORD_VERSION,
        },
    )


def _write_pending_transaction(
    state: Path, payload: Mapping[str, object], candidate_data: bytes
) -> None:
    _serialize_pending(payload)
    target_id = _validate_target_id(payload.get("target_id"))
    _recover_pending(state, target_id)
    undo = _capture_pending_replacement(state, target_id)
    _write_recovery_record(state, undo)
    try:
        _install_pending_replacement(state, payload, candidate_data)
    except (OSError, WorkspaceError):
        try:
            # Keep the undo record untouched until the separate commit marker is
            # durably removed. A failed rollback can then replay this backup.
            _retire_commit_record(state, target_id)
            _restore_pending_replacement(state, undo)
            _retire_recovery_record(state, target_id)
        except (OSError, WorkspaceError) as recovery_exc:
            raise WorkspaceError(
                "pending update failed and rollback could not be completed"
            ) from recovery_exc
        raise
    try:
        _retire_recovery_record(state, target_id)
    except WorkspaceError:
        # The durable commit marker keeps a returned replacement recoverable if
        # undo retirement cannot be confirmed.
        return
    _retire_commit_record(state, target_id, ignore_errors=True)


def _decision_record(
    target_id: str,
    revision: str,
    report: str | None,
    run_id: str,
    replaces: str | None = None,
) -> dict[str, object]:
    """Return the durable record of an accepted, not yet completed decision.

    ``replaces`` is the digest of a stale section the decision supersedes.
    """
    return {
        "kind": "decided",
        "replaces": replaces,
        "report": report,
        "revision": revision,
        "run_id": _validate_run_id(run_id),
        "target_id": _validate_target_id(target_id),
        "version": _RECOVERY_RECORD_VERSION,
    }


def _inferred_bound(diff: str) -> str | None:
    """Return which default output bound may have cut a diff, from its size.

    Reviews always list changes with the monitor's default bounds. A byte cut
    leaves the listing within a UTF-8 character of the byte bound; otherwise
    a listing at the line bound was cut there, with every line whole.
    """
    if len(diff.encode("utf-8")) >= monitor._DEFAULT_MAX_DIFF_BYTES - 3:  # pyright: ignore[reportPrivateUsage]
        return "bytes"
    if len(diff.splitlines()) >= monitor._DEFAULT_MAX_DIFF_LINES:  # pyright: ignore[reportPrivateUsage]
        return "lines"
    return None


def _restore_frozen_diff(state: Path, intent: Mapping[str, object]) -> None:
    """Give a review back the changed lines its archive intent froze, durably.

    An intent's diff differs from the review's only when the review kept an
    omission notice and the lines were listed from the old baseline with the
    default bounds, so whether those cut the listing shows in its size. A
    review already showing the frozen diff may come from a restore whose
    directory sync failed, so that sync is repeated before anything relies on
    the restored copy.
    """
    target_id = _validate_target_id(intent.get("target_id"))
    paths = _existing_pending_paths(state, target_id)
    if paths is None or _optional_lstat(paths[0], "pending decision") is None:
        return
    pending = _read_pending(state, target_id)
    diff = str(intent["diff"])
    if pending["revision"] != intent["revision"]:
        return
    if pending["diff"] != diff:
        _write_pending_file(
            paths[0], {**pending, "diff": diff, "diff_bound": _inferred_bound(diff)}
        )
        return
    try:
        _fsync_directory(paths[0].parent)
    except OSError as exc:
        raise WorkspaceError("cannot fsync pending directory") from exc


def _withdraw_if_unrenderable(
    root: Path, state: Path, record: Mapping[str, object]
) -> None:
    """Withdraw an accepted decision whose report its content keeps unwritable.

    Earlier versions accepted (or froze for archival) decisions before
    rendering them. One that can never be written is withdrawn, so its review
    stays pending for a corrected decision instead of blocking every read. Only
    the report's own content justifies that: a failure to read or sync the run
    report is transient, and the decision then stays accepted. A report that
    fits once the run's other accepted decisions free room is written after
    them, never withdrawn.

    The review keeps how the decision settled an existing section (kept, or
    replaced as this review's draft), so a corrected decision or a discard
    never mistakes that section for this review's committed report.
    """
    target_id = _validate_target_id(record.get("target_id"))
    report = record["report"]
    if not isinstance(report, str):
        return
    run_id = str(record["run_id"])
    replaces = _record_replaces(root, state, record)
    try:
        try:
            _rendered_report(root, run_id, target_id, report, replaces)
        except _DeferredReportError:
            _write_shrinking_decisions(root, run_id, target_id)
            _rendered_report(root, run_id, target_id, report, replaces)
    except _UnrenderableReportError as exc:
        section = _report_section(root, run_id, target_id)
        if section is not None:
            _record_section_choice(
                state,
                target_id,
                "retract" if replaces == _text_sha256(section) else "keep",
            )
        if record.get("kind") == "archive":
            # The frozen diff may hold the only changed lines left once the
            # baseline advanced; the review keeps them. Its staged bundle has
            # no receipt, so it was never accepted; a corrected archive of the
            # same revision stages its own.
            _restore_frozen_diff(state, record)
            _remove_staged_evidence(root, str(record["ingestion_id"]))
        _retire_recovery_record(state, target_id)
        raise _WithdrawnDecisionError(
            f"the accepted decision was withdrawn: {exc}; submit a corrected decision"
        ) from exc


# How far before a run's start second a promotion stamp may still be in it.
_PROMOTION_STAMP_SLACK_SECONDS = 1

_UNRESOLVED_SECTION = (
    "this run's report has a section for this target that an earlier version "
    "wrote without recording whose it is: it is either this review's "
    "unaccepted report or an earlier revision's accepted one. Read it in the "
    "run report, then discard this review with section 'keep' (an earlier "
    "revision's report) or 'retract' (this review's), and run check again"
)


def _section_owner(state: Path, pending: Mapping[str, object]) -> str:
    """Return whose a review's existing run section is, if it has one.

    Decisions are recorded before any section is written, but earlier versions
    wrote the section first, so a section can lack a decision. It is the
    review's own committed report (``"review"``) when this review's baseline
    already advanced. While the baseline is still the one the review
    replaces, it is this review's unbacked section (``"stale"``) if that
    baseline was promoted clearly before the run started: promotion stamps are
    never earlier than the start of the run promoting them, less the stamps'
    granularity and clock lag. A baseline promoted in or just before the run
    is ``"unresolved"``: before a run refused a later
    changed revision of a target it had reported, the section may also be an
    earlier revision's accepted report, and nothing recorded tells them apart.
    """
    target_id = str(pending["target_id"])
    path = state / "snapshots" / f"{target_id}.txt"
    snapshot = _read_snapshot(path)
    digest = None if snapshot is None else hashlib.sha256(snapshot).hexdigest()
    if digest == pending["candidate_sha256"]:
        return "review"
    if snapshot is None or digest != pending["expected_sha256"]:
        # A baseline a concurrent writer moved shows no ownership either way.
        return "stale"
    started = datetime.strptime(
        str(pending["run_id"])[:15] + "+0000", "%Y%m%dT%H%M%S%z"
    )
    # The snapshot was just read, so it exists (or the stat fails closed).
    promoted = cast("os.stat_result", _optional_lstat(path, "snapshot"))
    # File stamps may be truncated to whole seconds or lag the clock the run
    # ID was taken from, so an in-run promotion can carry a stamp at or just
    # before the run's start second; any stamp that close stays unresolved.
    cutoff = (int(started.timestamp()) - _PROMOTION_STAMP_SLACK_SECONDS) * 10**9
    if promoted.st_mtime_ns >= cutoff:
        return "unresolved"
    return "stale"


def _settled_choice(pending: Mapping[str, object], section: str | None) -> str | None:
    """Return the keep/retract choice recorded for exactly this run section."""
    settled = pending.get("settled_section")
    if section is None or not isinstance(settled, dict):
        return None
    settled = cast("dict[str, str]", settled)
    return settled["choice"] if settled["sha256"] == _text_sha256(section) else None


def _record_section_choice(state: Path, target_id: str, choice: str) -> None:
    """Durably record a person's keep/retract choice for the review's section.

    It binds the section as it is now, so it outlives a withdrawn decision:
    the corrected decision, or a discard, then honors it instead of reading
    the section as this review's committed report.
    """
    paths = _existing_pending_paths(state, target_id)
    if paths is None or _optional_lstat(paths[0], "pending decision") is None:
        return
    pending = _read_pending(state, target_id)
    section = _report_section(state.parent.parent, str(pending["run_id"]), target_id)
    if section is None or _settled_choice(pending, section) == choice:
        return
    settled = {"choice": choice, "sha256": _text_sha256(section)}
    _write_pending_file(paths[0], {**pending, "settled_section": settled})


def _retract_settled_section(state: Path, target_id: str) -> None:
    """Remove the review's section if a person chose to retract it."""
    pending = _read_pending(state, target_id)
    run_id = str(pending["run_id"])
    root = state.parent.parent
    if _settled_choice(pending, _report_section(root, run_id, target_id)) == (
        "retract"
    ):
        _remove_report_section(root, run_id, target_id)


def _is_unresolved(
    state: Path, pending: Mapping[str, object], section: str | None
) -> bool:
    """Return whether only a person can tell whose this run section is."""
    return (
        section is not None
        and _settled_choice(pending, section) is None
        and _section_owner(state, pending) == "unresolved"
    )


def _require_resolved_section(state: Path, target_id: str) -> None:
    """Refuse to settle a review whose section's owner only a person can tell."""
    paths = _existing_pending_paths(state, target_id)
    if paths is None or _optional_lstat(paths[0], "pending decision") is None:
        return
    pending = _read_pending(state, target_id)
    root = state.parent.parent
    if _is_unresolved(
        state, pending, _report_section(root, str(pending["run_id"]), target_id)
    ):
        raise _UnresolvedSectionError(_UNRESOLVED_SECTION)


_UNRESOLVED_DECISION_SECTION = (
    "this run's report has a section for this target that an earlier version "
    "wrote without recording whose it is: it is either an unaccepted draft of "
    "this review or an earlier revision's accepted report, and this review's "
    "accepted decision cannot complete until that is settled. Read it in the "
    "run report, then discard this review with section 'keep' (an earlier "
    "revision's report) or 'retract' (this review's draft); the accepted "
    "decision then completes"
)


def _record_replaces(
    root: Path,
    state: Path,
    record: Mapping[str, object],
    section_choice: str | None = None,
) -> str | None:
    """Return the digest of the stale section an accepted decision replaces.

    Current records carry it. A record from an earlier version was accepted
    before its owner check was recorded: a section already showing its report
    needs none, and a section shown to be stale is replaced. Any other
    section may be this review's unaccepted draft or an earlier revision's
    accepted report; once the baseline advanced, even a non-material
    decision cannot tell them apart. Only ``section_choice`` (``"keep"`` or
    ``"retract"``, given now or recorded on the review for this section)
    settles that; without it this raises :class:`_UnresolvedSectionError`.
    """
    if "replaces" in record:
        return cast("str | None", record["replaces"])
    target_id = _validate_target_id(record.get("target_id"))
    section = _report_section(root, str(record["run_id"]), target_id)
    if section is None:
        return None
    report = record["report"]
    if isinstance(report, str) and _merged_section(section, report, None) == section:
        return None
    pending = _read_pending(state, target_id)
    section_choice = section_choice or _settled_choice(pending, section)
    if _section_owner(state, pending) == "stale" or section_choice == "retract":
        return _text_sha256(section)
    if section_choice == "keep":
        return None
    raise _UnresolvedSectionError(_UNRESOLVED_DECISION_SECTION)


def _merged_section(existing: str | None, report: str, replaces: str | None) -> str:
    """Return a target's run section once an accepted report is in it.

    A section already showing the report is kept; a stale one the decision
    replaces gives way. Any other section reports an earlier revision, so the
    report follows it and neither is lost.
    """
    text = report.strip()
    if existing is None or (
        replaces is not None and _text_sha256(existing) == replaces
    ):
        return text
    if existing == text or existing.endswith("\n\n" + text):
        return existing
    return f"{existing}\n\n{text}"


def _complete_decision(
    root: Path, state: Path, record: Mapping[str, object]
) -> dict[str, object] | None:
    """Promote an accepted decision, then expose (or retract) its section.

    The decision is durable before anything is exposed, so the section never
    outlives it. Returns the finalize cleanup record, or ``None`` when the
    baseline moved: the decision is then withdrawn before any exposure.
    """
    target_id = _validate_target_id(record.get("target_id"))
    pending = _read_pending(state, target_id)
    if pending["revision"] != record["revision"]:
        raise WorkspaceError("pending recovery records conflict")
    run_id = str(record["run_id"])
    report = record["report"]
    section = _report_section(root, run_id, target_id)
    if "replaces" not in record:
        # An earlier version's record: whose an existing section is must be
        # settled durably first, while the unpromoted baseline can show it.
        record = {**record, "replaces": _record_replaces(root, state, record)}
        _write_recovery_record(state, record)
    replaces = cast("str | None", record["replaces"])
    _withdraw_if_unrenderable(root, state, record)
    if (
        not isinstance(report, str)
        and section is not None
        and _text_sha256(section) == replaces
    ):
        _remove_report_section(root, run_id, target_id)
    promoted = _promote_snapshot(
        state,
        target_id=target_id,
        expected_sha256=pending["expected_sha256"],
        candidate_sha256=pending["candidate_sha256"],
    )
    if promoted["action"] == "snapshot_conflict":
        # Only a concurrent writer can move the baseline.
        _retire_recovery_record(state, target_id)
        return None
    if isinstance(report, str):
        _write_report(root, run_id, target_id, report, replaces)
    cleanup = _finalize_cleanup_record(
        target_id,
        str(record["revision"]),
        isinstance(report, str),
        cast("str | None", report),
        run_id,
    )
    _write_recovery_record(state, cleanup)
    _complete_cleanup_record(state, cleanup)
    return cleanup


def _settle_discarded_review(
    state: Path, target_id: str, section_choice: object = None
) -> None:
    """Retract or report what a discarded review leaves behind; idempotent.

    Earlier versions wrote the report before promoting and recording the
    decision, so an interruption left a section no decision backs: that
    section is retracted. A committed section (see :func:`_section_owner`)
    was reported, so it stays and coverage keeps the review's outcome;
    otherwise the change was not reported and the run's coverage says so. A
    section whose owner is unresolved is kept or retracted only as the
    discard's ``section_choice`` (or the choice recorded on the review for
    that section) says; such a choice also overrides a committed reading, as
    it does for a withdrawn decision whose baseline already advanced.
    The discard intent is durable first, so an interruption can only finish
    this discard, never let the review be finalized afterwards.
    """
    paths = _existing_pending_paths(state, target_id)
    if paths is None or _optional_lstat(paths[0], "pending decision") is None:
        return
    pending = _read_pending(state, target_id)
    run_id = str(pending["run_id"])
    root = state.parent.parent
    section = _report_section(root, run_id, target_id)
    if section is not None:
        if section_choice not in _SECTION_CHOICES:
            # A choice made for this section before a decision was withdrawn.
            section_choice = _settled_choice(pending, section)
        owner = _section_owner(state, pending)
        if owner == "review" and section_choice is None:
            return
        if owner == "unresolved" and section_choice is None:
            raise _UnresolvedSectionError(_UNRESOLVED_SECTION)
        if owner == "stale" or section_choice == "retract":
            _remove_report_section(root, run_id, target_id)
    manifest = _read_run_manifest(state, run_id)
    entry = None if manifest is None else manifest["targets"].get(target_id)
    outcome = None if entry is None else cast("dict[str, str] | None", entry["outcome"])
    if entry is None or outcome is None or outcome["action"] != "review":
        return
    # A review counts as an observation, but discarding it drops the only
    # captured copy of the change undecided; if the page reverts, no later
    # check sees it. The run's coverage then names the target and any linked
    # document left unread instead of reading as complete.
    reason = "the review was discarded undecided; its change was not reported"
    unread = _unverified_links(pending)
    if unread:
        reason += "; unread linked documents: " + ", ".join(unread)
    entry["outcome"] = {
        **outcome,
        "action": "discarded",
        "reason": reason[:_MAX_OUTCOME_REASON_CHARS],
    }
    _write_run_manifest(state, cast("dict[str, Any]", manifest))


def _discard_pending(
    state: Path, target_id: str, section_choice: str | None = None
) -> None:
    target_id = _validate_target_id(target_id)
    _recover_pending(state, target_id)
    if section_choice is None:
        # The intent is durable before it is settled, so it must be settleable.
        _require_resolved_section(state, target_id)
    record = {
        "kind": "cleanup",
        "material": None,
        "purpose": "discard",
        "report_sha256": None,
        "revision": None,
        "run_id": None,
        "section": section_choice,
        "target_id": target_id,
        "version": _RECOVERY_RECORD_VERSION,
    }
    _write_recovery_record(state, record)
    _complete_cleanup_record(state, record)


def _handle_monitor_result(
    state: Path,
    target: Mapping[str, object],
    result: Mapping[str, object],
    run_id: str,
    *,
    candidate_source: Path | None = None,
    candidate_data: bytes | None = None,
) -> dict[str, object]:
    target_id = str(target["target_id"])
    status = result.get("status")
    if status == "unchanged":
        if result.get("baseline_upgrade") is True:
            # Same content, newer link-label representation: adopt it so later
            # runs compare labelled links.
            upgraded = _promote_snapshot(
                state,
                target_id=target_id,
                expected_sha256=result.get("previous_sha256"),
                candidate_sha256=result.get("sha256"),
                candidate_source=candidate_source,
                candidate_data=candidate_data,
            )
            if upgraded.get("action") != "snapshot_promoted":
                return {"action": "snapshot_conflict", "target_id": target_id}
        _discard_pending(state, target_id)
        return {"action": "unchanged", "target_id": target_id, "name": target["name"]}
    if status == "baseline":
        promoted = _promote_snapshot(
            state,
            target_id=target_id,
            expected_sha256=None,
            candidate_sha256=result.get("sha256"),
            candidate_source=candidate_source,
            candidate_data=candidate_data,
        )
        if promoted.get("action") != "snapshot_promoted":
            return {"action": "snapshot_conflict", "target_id": target_id}
        _discard_pending(state, target_id)
        return {
            "action": "baseline_created",
            "target_id": target_id,
            "name": target["name"],
        }
    if status != "changed":
        raise WorkspaceError("monitor returned an unsupported status")
    if _report_section(state.parent.parent, run_id, target_id) is not None:
        # The section is this run's accepted report for the target; a later
        # revision's decision would replace or retract it.
        raise WorkspaceError(
            "target already has a reported change in this run; "
            "run check again and use its run_id"
        )

    diff = result.get("diff", "")
    diff_bound = result.get("diff_bound")
    if not isinstance(diff, str) or diff_bound not in _DIFF_BOUNDS:
        raise WorkspaceError("monitor returned an invalid diff")
    pending = {
        "target_id": target_id,
        "run_id": run_id,
        "revision": secrets.token_hex(16),
        "expected_sha256": result.get("previous_sha256"),
        "candidate_sha256": result.get("sha256"),
        "diff_truncated": result.get("diff_truncated") is True,
        "diff_bound": diff_bound,
        "name": str(target["name"]),
        "url": str(target.get("url", "")),
        "diff": diff,
        "interests": _enabled_interests(target),
    }
    if "link_review" in result:
        link_review = _validate_link_review(result["link_review"])
        pending["link_review"] = link_review
        if link_review["incomplete"]:
            pending["diff_truncated"] = True
    if candidate_data is None:
        candidate = (
            _candidate_path(state, target_id)
            if candidate_source is None
            else candidate_source
        )
        candidate_data = _read_text_bytes(candidate, "candidate")
    candidate_digest = _validate_sha256(pending["candidate_sha256"], "candidate_sha256")
    if hashlib.sha256(candidate_data).hexdigest() != candidate_digest:
        raise WorkspaceError("candidate_sha256 does not match candidate")
    _write_pending_transaction(state, pending, candidate_data)
    return {
        "action": "review",
        "run_id": run_id,
        "target_id": target_id,
        "revision": pending["revision"],
        "name": target["name"],
        "url": target["url"],
        "interests": pending["interests"],
        "diff": diff,
        "diff_truncated": pending["diff_truncated"],
        **({"link_review": pending["link_review"]} if "link_review" in pending else {}),
    }


def _compact_review(review: Mapping[str, object]) -> dict[str, object]:
    """Return the small review handle used by orchestration layers."""
    keys = (
        "action",
        "run_id",
        "target_id",
        "revision",
        "name",
        "diff_truncated",
    )
    return {key: review[key] for key in keys}


def _close_resolved_runs(root: Path, state: Path) -> list[dict[str, object]]:
    """Close earlier runs that are now fully resolved; return their coverage.

    Runs with no report close too, so their manifests never accumulate; their
    coverage is returned, since a run without a report carries none.
    """
    closed_runs: list[dict[str, object]] = []
    for open_run_id in _open_run_ids(state):
        closed = close_run(root, run_id=open_run_id)
        if closed["action"] == "run_closed":
            closed_runs.append(closed)
    return closed_runs


def check(
    workspace: str | Path,
    targets: str | Path,
    *,
    compact: bool = False,
    link_depth: int = _DEFAULT_LINK_DEPTH,
    max_links: int = _MAX_LINKS,
    agent_fetch: bool = False,
) -> dict[str, object]:
    """Check targets without refetching any target that already has a review.

    With ``agent_fetch`` this process fetches nothing: every due target is
    returned as an ``agent_fetch_required`` handle for the host agent's Web
    fetch tool, whose result is fed back through :func:`ingest_agent_fetch`.
    """
    _validate_link_options(link_depth, max_links)
    root = _workspace(workspace)
    configured_targets = load_targets(targets)
    active_ids = {
        str(target["target_id"])
        for target in configured_targets
        if target["action"] != "skip_disabled"
    }
    existing = _collect_pending_reviews(
        root, _target_review_contexts(configured_targets)
    )
    # Reviews of disabled or removed targets are never discarded implicitly:
    # the candidate may be the only copy of a transient change, and only an
    # explicit discard returns what is dropped (and its coverage) to the caller.
    retained_reviews = [
        review
        if review["target_id"] in active_ids
        else {**review, "target_inactive": True}
        for review in cast("list[dict[str, object]]", existing["reviews"])
    ]
    # A blocked recovery keeps its target out of this run: nothing may be
    # fetched or ingested for it until the blocked transaction is settled.
    blocked = {
        str(item["target_id"]): str(item["error"])
        for item in cast("list[dict[str, object]]", existing.get("blocked", []))
    }
    pending_ids = {str(review["target_id"]) for review in retained_reviews} | set(
        blocked
    )

    state = _state_dir(root)
    run_id = _new_run_id()
    _reconcile_open_runs(state, active_ids, active_ids - pending_ids, run_id)
    closed_runs = _close_resolved_runs(root, state)
    outcomes: list[dict[str, object]] = list(retained_reviews)
    for target in configured_targets:
        if str(target["target_id"]) in blocked:
            outcomes.append({
                "action": "error",
                "target_id": target["target_id"],
                "name": target["name"],
                "error": blocked[str(target["target_id"])],
            })
            continue
        if str(target["target_id"]) in pending_ids:
            continue
        if target["action"] == "skip_disabled":
            outcomes.append({
                "action": "skipped",
                "target_id": target["target_id"],
                "name": target["name"],
            })
            continue
        if agent_fetch:
            outcomes.append({
                "action": "agent_fetch_required",
                "reason": "agent_fetch",
                "run_id": run_id,
                "target_id": target["target_id"],
                "name": target["name"],
                "url": target["url"],
                "link_depth": link_depth,
                "max_links": max_links,
            })
            continue
        try:
            outcome = _monitor_target(
                state,
                target,
                run_id,
                link_depth=link_depth,
                max_links=max_links,
            )
            if outcome.get("action") in {"baseline_created", "unchanged", "review"}:
                _try_record_observation(
                    state, str(target["target_id"]), "last_checked_at"
                )
            outcomes.append(
                _compact_review(outcome)
                if compact and outcome.get("action") == "review"
                else outcome
            )
        except (monitor.HTTPStatusError, monitor.EgressDeniedError) as exc:
            if exc.status == _HTTP_FORBIDDEN:
                outcomes.append({
                    "action": "agent_fetch_required",
                    "reason": (
                        "egress_denied"
                        if isinstance(exc, monitor.EgressDeniedError)
                        else "http_403"
                    ),
                    "run_id": run_id,
                    "target_id": target["target_id"],
                    "name": target["name"],
                    "url": exc.source_url or target["url"],
                    "status": exc.status,
                    "link_depth": link_depth,
                    "max_links": max_links,
                })
            else:
                outcomes.append({
                    "action": "error",
                    "target_id": target["target_id"],
                    "name": target["name"],
                    "error": str(exc),
                })
        except (monitor.MonitorError, OSError, WorkspaceError) as exc:
            outcomes.append({
                "action": "error",
                "target_id": target["target_id"],
                "name": target["name"],
                "error": str(exc),
            })
    requested = {
        str(item["target_id"]): {"name": str(item["name"]), "outcome": None}
        for item in outcomes
        if item.get("action") == "agent_fetch_required"
    }
    if requested:
        _write_run_manifest(
            state,
            {
                "schema": _RUN_SCHEMA,
                "run_id": run_id,
                "targets": requested,
            },
        )
    result: dict[str, object] = {"run_id": run_id, "targets": outcomes}
    if closed_runs:
        result["closed_runs"] = closed_runs
    return result


def _item_text(value: object, field: str, limit: int) -> str:
    """Return one single-line item field with ``|`` and ``<`` neutralized.

    The ledger is stored as ``text/plain``, whose content is sniffed: a ``<``
    would let a title such as ``Fix <script> loading`` turn it into HTML or a
    feed, corrupting the baseline.
    """
    if not isinstance(value, str):
        raise WorkspaceError(f"item {field} must be a string")
    text = " ".join(value.split()).replace("|", "/").replace("<", "&lt;")
    if not text or len(text) > limit or _ITEM_CONTROL_RE.search(text):
        raise WorkspaceError(f"item {field} is empty, too long, or invalid")
    return text


def _item_url(value: object) -> str | None:
    """Validate an optional absolute HTTP(S) item link and drop its fragment."""
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > _MAX_ITEM_URL_CHARS:
        raise WorkspaceError("item url must be a string within the size limit")
    text = value.strip()
    try:
        parts = urlsplit(text)
        _ = parts.port
    except ValueError as exc:
        raise WorkspaceError("item url must be an absolute HTTP(S) URL") from exc
    if (
        parts.scheme.lower() not in {"http", "https"}
        or not parts.hostname
        or monitor.url_has_credentials(text)
        or any(character.isspace() for character in text)
        or _ITEM_CONTROL_RE.search(text)
    ):
        raise WorkspaceError("item url must be an absolute HTTP(S) URL")
    return (
        parts
        ._replace(fragment="")
        .geturl()
        .replace("|", "%7C")
        .replace("<", "%3C")
        .replace(">", "%3E")
    )


def _item_title_key(title: str) -> str:
    """Return a title's identity, ignoring case, punctuation, and spacing."""
    return _ITEM_TITLE_KEY_RE.sub(" ", title.casefold()).strip()


def _item_url_key(url: str) -> str:
    """Return a link's identity without fragment, trailing slash, or tracking."""
    parts = urlsplit(url)
    query = urlencode([
        (name, value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if not _ITEM_TRACKING_QUERY_RE.fullmatch(name.lower())
    ])
    path = parts.path.rstrip("/") or "/"
    host = (parts.hostname or "").lower()
    port = f":{parts.port}" if parts.port else ""
    return f"{host}{port}{path}" + (f"?{query}" if query else "")


def _item_keys(
    items: Sequence[Mapping[str, str | None]], page_url: str
) -> list[tuple[str | None, str]]:
    """Return each item's (link key, title key).

    A link identifies an item only when it is the item's own: one that is not
    the monitored page and that no other item in the same list shares (a page
    whose entries all point at one overview page is identified by titles).
    """
    page_key = _item_url_key(page_url)
    url_keys = [
        None if item["url"] is None else _item_url_key(item["url"]) for item in items
    ]
    return [
        (
            None if key is None or key == page_key or url_keys.count(key) > 1 else key,
            _item_title_key(str(item["title"])),
        )
        for item, key in zip(items, url_keys, strict=True)
    ]


def _parse_copy_time(value: object) -> datetime | None:
    """Parse a fetch tool's ``retrieved_at`` (ISO 8601 or ``YYYY-MM-DD HH:MM UTC``)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise WorkspaceError("retrieved_at must be a string or null")
    text = value.strip()
    if text.endswith(" UTC"):
        text = text[:-4] + "+00:00"
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise WorkspaceError("retrieved_at is not a UTC timestamp") from exc
    if parsed.tzinfo is None:
        raise WorkspaceError("retrieved_at must include a UTC offset")
    return parsed.astimezone(UTC).replace(second=0, microsecond=0)


def _format_copy_time(value: datetime | None) -> str:
    return _ITEM_NO_COPY if value is None else value.strftime("%Y-%m-%dT%H:%MZ")


def _read_items(path: Path) -> tuple[list[dict[str, str | None]], datetime | None]:
    """Read the agent's ``{"items": [...], "retrieved_at": ...}`` extraction."""
    document = _json_object(
        _read_limited(path, _MAX_ITEMS_FILE_BYTES, "items file"), "items file"
    )
    raw_items = document.get("items")
    if (
        not set(document) <= {"items", "retrieved_at"}
        or not isinstance(raw_items, list)
        or len(cast("list[object]", raw_items)) > _MAX_ITEMS_PER_FETCH
    ):
        raise WorkspaceError(
            f"items file must hold an items array of at most {_MAX_ITEMS_PER_FETCH}"
        )
    items: list[dict[str, str | None]] = []
    for raw in cast("list[object]", raw_items):
        if not isinstance(raw, dict) or not set(cast("dict[str, object]", raw)) <= {
            "title",
            "date",
            "url",
        }:
            raise WorkspaceError("each item must be an object of title, date, url")
        entry = cast("dict[str, object]", raw)
        date = entry.get("date")
        items.append({
            "title": _item_text(entry.get("title"), "title", _MAX_ITEM_TITLE_CHARS),
            "date": None
            if date is None
            else _item_text(date, "date", _MAX_ITEM_DATE_CHARS),
            "url": _item_url(entry.get("url")),
        })
    return items, _parse_copy_time(document.get("retrieved_at"))


def _item_line(item: Mapping[str, str | None]) -> str:
    return _ITEM_SEPARATOR.join([
        "- " + str(item["title"]),
        item["date"] or _ITEM_NONE,
        item["url"] or _ITEM_NONE,
    ])


def _parse_item_ledger(
    text: str,
) -> tuple[list[dict[str, str | None]], datetime | None] | None:
    """Parse an item-ledger baseline, or return ``None`` for a page-text one."""
    lines = text.splitlines()
    if not lines or not lines[0].startswith(_ITEM_LEDGER_HEADER):
        return None
    copy = lines[0].removeprefix(_ITEM_LEDGER_HEADER)
    items: list[dict[str, str | None]] = []
    for line in lines[1:]:
        fields = line.split(_ITEM_SEPARATOR)
        if len(fields) != 3 or not fields[0].startswith("- "):  # ruff: ignore[magic-value-comparison]
            raise WorkspaceError("item ledger baseline is invalid")
        title, date, url = fields
        items.append({
            "title": title[2:],
            "date": None if date == _ITEM_NONE else date,
            "url": None if url == _ITEM_NONE else url,
        })
    return items, None if copy == _ITEM_NO_COPY else _parse_copy_time(copy)


def _render_item_ledger(
    items: Sequence[Mapping[str, str | None]], copy: datetime | None
) -> str:
    lines = [_ITEM_LEDGER_HEADER + _format_copy_time(copy)]
    lines.extend(_item_line(item) for item in items[:_MAX_LEDGER_ITEMS])
    return "\n".join(lines) + "\n"


def _record_ingested(
    state: Path, run_id: str, target_id: str, result: dict[str, object]
) -> dict[str, object]:
    """Record an ingested target's observation time and run outcome."""
    if result.get("action") in _OBSERVED_OUTCOMES:
        _try_record_observation(state, target_id, "last_checked_at")
    _record_run_outcome(state, run_id, target_id, str(result["action"]))
    return result


def _new_items(
    items: Sequence[dict[str, str | None]],
    seen_items: Sequence[Mapping[str, str | None]],
    page_url: str,
) -> list[dict[str, str | None]]:
    """Return items whose own link and title were both never seen, once each."""
    seen_keys = _item_keys(seen_items, page_url)
    seen_links = {link for link, _title in seen_keys if link is not None}
    seen_titles = {title for _link, title in seen_keys}
    new_items: list[dict[str, str | None]] = []
    for item, (link, title) in zip(items, _item_keys(items, page_url), strict=True):
        if (link is None or link not in seen_links) and title not in seen_titles:
            new_items.append(item)
        if link is not None:
            seen_links.add(link)
        seen_titles.add(title)
    return new_items


def _ingest_items(
    state: Path,
    target: Mapping[str, object],
    run_id: str,
    input_path: Path,
    *,
    max_copy_age_days: int,
    now: datetime,
) -> dict[str, object]:
    """Ingest a structured item list as a seen-item ledger.

    The baseline is the ledger of every item already seen (newest first). Only
    an item whose own link and whose title were both never seen changes the
    candidate, so a summarized or partial listing that drops, reorders, or
    rewords older entries is ``unchanged`` instead of a spurious review. A
    stored copy older than ``max_copy_age_days`` or than the copy the baseline
    was built from cannot report ``unchanged``: without new items it is the run
    outcome ``fetch_incomplete`` (reason ``stale_copy``).
    """
    target_id = str(target["target_id"])
    items, copy = _read_items(input_path)
    if not items:
        _record_run_outcome(
            state, run_id, target_id, "fetch_incomplete", reason="no_items"
        )
        return {
            "action": "fetch_incomplete",
            "reason": "no_items",
            "run_id": run_id,
            "target_id": target_id,
            "name": target["name"],
        }
    if copy is not None and copy > now + _ITEM_CLOCK_SKEW:
        raise WorkspaceError("retrieved_at is in the future")
    previous_data = _read_snapshot(state / "snapshots" / f"{target_id}.txt")
    ledger = (
        None
        if previous_data is None
        else _parse_item_ledger(previous_data.decode("utf-8"))
    )
    seen_items, seen_copy = ledger or ([], None)
    new_items = _new_items(items, seen_items, str(target["url"]))
    stale = copy is not None and (
        now - copy > timedelta(days=max_copy_age_days)
        or (seen_copy is not None and copy < seen_copy)
    )
    if ledger is not None and not new_items and stale:
        _record_run_outcome(
            state, run_id, target_id, "fetch_incomplete", reason="stale_copy"
        )
        return {
            "action": "fetch_incomplete",
            "reason": "stale_copy",
            "retrieved_at": _format_copy_time(copy),
            "run_id": run_id,
            "target_id": target_id,
            "name": target["name"],
        }
    if ledger is not None and not new_items:
        candidate = cast("bytes", previous_data).decode("utf-8")
    else:
        newest = max(
            (value for value in (copy, seen_copy) if value is not None),
            default=None,
        )
        candidate = _render_item_ledger([*new_items, *seen_items], newest)
    with tempfile.TemporaryDirectory(prefix=".items-", dir=state) as staging:
        page = Path(staging) / "items.txt"
        page.write_text(candidate, encoding="utf-8")
        result = _monitor_target_from_source(
            state,
            target,
            run_id,
            [
                "--input",
                str(page),
                "--source-url",
                str(target["url"]),
                "--content-type",
                "text/plain",
            ],
            link_depth=0,
        )
    return {
        **_record_ingested(state, run_id, target_id, result),
        "new_items": len(new_items),
        "retrieved_at": _format_copy_time(copy),
    }


def ingest_agent_fetch(  # ruff: ignore[too-many-parameters]
    workspace: str | Path,
    targets: str | Path,
    *,
    target_id: str,
    run_id: str,
    input_path: str | Path,
    content_type: str = "text/plain",
    source_url: str | None = None,
    links_path: str | Path | None = None,
    link_depth: int = _DEFAULT_LINK_DEPTH,
    max_links: int = _MAX_LINKS,
    linked_documents_path: str | Path | None = None,
    fidelity: str = "verbatim",
    max_copy_age_days: int = _DEFAULT_MAX_COPY_AGE_DAYS,
    now: datetime | None = None,
) -> dict[str, object]:
    """Ingest content fetched by the main agent.

    ``fidelity`` is the agent's declaration about the page text: ``verbatim``
    for the complete source text, ``partial`` when the fetch tool summarized,
    paraphrased, truncated, or quote-limited it. A partial page, or a
    ``text/plain`` page without a complete link list while links are traversed,
    is never an observation: nothing is recorded except the run outcome
    ``fetch_incomplete``, so it cannot create a baseline or an ``unchanged``.

    With ``linked_documents_path`` (agent mode; use an empty JSON array on the
    first call), newly added linked documents are read from the agent's
    manifest instead of being fetched. If the manifest lacks any URL the
    traversal needs, nothing is recorded and ``agent_links_required`` lists
    the URLs to fetch before calling again with the same input.

    ``items`` reads ``input_path`` as a structured list of the page's update
    entries (title, date, link) plus the tool's ``retrieved_at`` and keeps a
    seen-item ledger as the baseline (see ``_ingest_items``). It needs no
    verbatim text, so a summarizing or quote-limited fetch tool can still
    detect new entries. Links and linked documents are not used in this mode.
    """
    _validate_link_options(link_depth, max_links)
    if type(max_copy_age_days) is not int or max_copy_age_days < 0:
        raise WorkspaceError("max_copy_age_days must be a non-negative integer")
    target_id = _validate_target_id(target_id)
    run_id = _validate_run_id(run_id)
    root = _workspace(workspace)
    target = next(
        (item for item in load_targets(targets) if item["target_id"] == target_id),
        None,
    )
    if target is None or target["action"] == "skip_disabled":
        raise WorkspaceError("target is not active in the current configuration")
    selected_source_url = (
        str(target["url"]) if source_url is None else _validate_url(source_url)
    )
    agent_documents = (
        None
        if linked_documents_path is None
        else _read_agent_linked_documents(Path(linked_documents_path))
    )
    if fidelity not in _PAGE_FIDELITIES:
        raise WorkspaceError("fidelity must be verbatim, partial, or items")
    state = _state_dir(root)
    _run_target_entry(state, run_id, target_id)
    if _existing_pending_paths(state, target_id) is not None:
        raise WorkspaceError("target already has a pending review")
    if fidelity == _ITEMS_FIDELITY:
        return _ingest_items(
            state,
            target,
            run_id,
            Path(input_path),
            max_copy_age_days=max_copy_age_days,
            now=datetime.now(UTC) if now is None else now,
        )
    content_type_main = content_type.split(";", 1)[0].strip().lower()
    incomplete_reason = (
        "partial_fetch"
        if fidelity == "partial"
        else "links_missing"
        if link_depth > 0
        and links_path is None
        and content_type_main in {"", "text/plain"}
        else None
    )
    if incomplete_reason is not None:
        _record_run_outcome(
            state, run_id, target_id, "fetch_incomplete", reason=incomplete_reason
        )
        return {
            "action": "fetch_incomplete",
            "reason": incomplete_reason,
            "run_id": run_id,
            "target_id": target_id,
            "name": target["name"],
        }
    source_arguments = [
        "--input",
        str(input_path),
        "--source-url",
        selected_source_url,
        "--content-type",
        content_type,
    ]
    if links_path is not None:
        source_arguments.extend(["--navigation-links", str(links_path)])
    result = _monitor_target_from_source(
        state,
        target,
        run_id,
        source_arguments,
        link_depth=link_depth,
        max_links=max_links,
        agent_documents=agent_documents,
    )
    if result.get("action") == "agent_links_required":
        return {
            **result,
            "run_id": run_id,
            "target_id": target_id,
            "name": target["name"],
            "link_depth": link_depth,
            "max_links": max_links,
        }
    return _record_ingested(state, run_id, target_id, result)


def _validate_interests(value: object) -> list[dict[str, object]]:
    """Validate the authoritative interest schema."""
    if not isinstance(value, list):
        raise WorkspaceError("pending interests are invalid")
    interests: list[dict[str, object]] = []
    for raw in cast("list[object]", value):
        if (
            not isinstance(raw, dict)
            or set(cast("dict[str, object]", raw)) != _INTEREST_FIELDS
        ):
            raise WorkspaceError("pending interests are invalid")
        interest = cast("dict[str, object]", raw)
        for field in _INTEREST_TEXT_FIELDS:
            text = interest[field]
            if not isinstance(text, str) or text != text.strip():
                raise WorkspaceError("pending interests are invalid")
        priority = interest["priority"]
        if (
            not interest["name"]
            or type(interest["enabled"]) is not bool
            or (priority is not None and (type(priority) is not int or priority <= 0))
        ):
            raise WorkspaceError("pending interests are invalid")
        interests.append(interest)
    return interests


def _validate_pending_context(pending: Mapping[str, object]) -> None:
    """Validate the current persisted review context."""
    for field in _PENDING_TEXT_FIELDS:
        if not isinstance(pending.get(field), str):
            raise WorkspaceError("pending decision is invalid")
    _validate_interests(pending.get("interests"))
    if "link_review" in pending:
        _validate_link_review(pending["link_review"])
    if pending.get("diff_bound") not in _DIFF_BOUNDS:
        raise WorkspaceError("pending decision is invalid")
    if "settled_section" in pending:
        settled = pending["settled_section"]
        if (
            not isinstance(settled, dict)
            or set(cast("dict[str, object]", settled)) != {"choice", "sha256"}
            or cast("dict[str, object]", settled)["choice"] not in _SECTION_CHOICES
            or not isinstance(cast("dict[str, object]", settled)["sha256"], str)
            or not _SHA256_RE.fullmatch(cast("dict[str, str]", settled)["sha256"])
        ):
            raise WorkspaceError("pending decision is invalid")


def _read_pending_json(path: Path) -> object:
    """Bound both the stated and actual serialized transaction size."""
    info = path.lstat()
    if info.st_size <= 0 or info.st_size > _MAX_SNAPSHOT_BYTES:
        raise WorkspaceError("pending decision size is invalid")
    with path.open("rb") as stream:
        data = stream.read(_MAX_SNAPSHOT_BYTES + 1)
    if len(data) > _MAX_SNAPSHOT_BYTES:
        raise WorkspaceError("pending decision size is invalid")
    with _integer_text_limit():
        return json.loads(data.decode("utf-8"))


def _read_pending(state: Path, target_id: str) -> dict[str, object]:
    path, _ = _pending_paths(state, target_id)
    try:
        info = path.lstat()
    except OSError as exc:
        raise WorkspaceError("no valid pending decision exists for target") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise WorkspaceError("pending decision must be a regular non-symlink file")
    try:
        value = _read_pending_json(path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceError("no valid pending decision exists for target") from exc
    if not isinstance(value, dict):
        raise WorkspaceError("pending decision is invalid")
    pending = cast("dict[str, object]", value)
    if frozenset(pending) not in _PENDING_FIELD_SETS:
        raise WorkspaceError("pending decision is invalid")
    _validate_pending_context(pending)
    run_id = pending.get("run_id")
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        raise WorkspaceError("pending decision is invalid")
    if type(pending.get("diff_truncated")) is not bool:
        raise WorkspaceError("pending decision is invalid")
    return pending


def _pending_target_ids(state: Path) -> list[str]:
    """List current pending target directories without following unsafe entries."""
    pending_dir = state / "pending"
    try:
        info = pending_dir.lstat()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise WorkspaceError("pending directory is unavailable") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError("pending directory must be a non-symlink directory")

    target_ids: list[str] = []
    try:
        entries = sorted(pending_dir.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise WorkspaceError("cannot list pending directory") from exc
    for entry in entries:
        try:
            entry_info = entry.lstat()
        except OSError as exc:
            raise WorkspaceError("cannot stat pending entry") from exc
        if entry.name.startswith("."):
            if (
                entry.name.endswith(".tmp")
                and stat.S_ISREG(entry_info.st_mode)
                and not stat.S_ISLNK(entry_info.st_mode)
            ):
                continue
            raise WorkspaceError("pending directory contains an unsafe entry")
        if not stat.S_ISDIR(entry_info.st_mode) or stat.S_ISLNK(entry_info.st_mode):
            raise WorkspaceError("pending directory contains an unsupported entry")
        target_ids.append(_validate_target_id(entry.name))
    return target_ids


def _enabled_interests(context: Mapping[str, object]) -> list[dict[str, object]]:
    """Return the enabled interests from the current authoritative schema."""
    return [
        item
        for item in _validate_interests(context.get("interests"))
        if item["enabled"]
    ]


def _target_review_contexts(
    targets: Sequence[Mapping[str, object]],
) -> dict[str, dict[str, object]]:
    return {str(target["target_id"]): _review_context(target) for target in targets}


def _current_review_contexts(
    targets: str | Path | None,
) -> dict[str, dict[str, object]] | None:
    """Return supplied CSV review context keyed by stable target ID."""
    if targets is None:
        return None
    try:
        configured_targets = load_targets(targets)
    except WorkspaceError:
        return None
    return _target_review_contexts(configured_targets)


def _review_context(source: Mapping[str, object]) -> dict[str, object]:
    """Project the display metadata and enabled interests for a review."""
    return {
        "name": source["name"],
        "url": source["url"],
        "interests": _enabled_interests(source),
    }


def _pending_review(
    state: Path,
    target_id: str,
    *,
    current_context: Mapping[str, object] | None = None,
) -> dict[str, object]:
    pending = _read_pending(state, target_id)
    candidate_data = _read_text_bytes(_candidate_path(state, target_id), "candidate")
    candidate_sha256 = _validate_sha256(
        pending.get("candidate_sha256"), "candidate_sha256"
    )
    if hashlib.sha256(candidate_data).hexdigest() != candidate_sha256:
        raise WorkspaceError("candidate_sha256 does not match candidate")

    if current_context:
        context = dict(current_context)
    else:
        context = _review_context(pending)
        if current_context == {}:
            context["interests"] = []
    diff = str(pending["diff"])
    baseline = _read_snapshot(state / "snapshots" / f"{target_id}.txt")
    if not _diff_groups(diff) and baseline is not None:
        # An earlier version stored only an omission notice for a large diff;
        # show the changed lines instead so the reviewer can judge them.
        diff, _ = monitor.line_set_diff(
            candidate_data.decode("utf-8").splitlines(),
            baseline.decode("utf-8").splitlines(),
        )

    unresolved = _is_unresolved(
        state,
        pending,
        _report_section(state.parent.parent, str(pending["run_id"]), target_id),
    )
    return {
        "action": "review",
        "run_id": pending["run_id"],
        "target_id": target_id,
        "revision": pending["revision"],
        **context,
        "diff": diff,
        "diff_truncated": pending["diff_truncated"],
        **({"link_review": pending["link_review"]} if "link_review" in pending else {}),
        **({"report_section": "unresolved"} if unresolved else {}),
    }


def _pending_review_handle(
    state: Path,
    target_id: str,
    *,
    current_context: Mapping[str, object] | None = None,
) -> dict[str, object]:
    pending = _read_pending(state, target_id)
    context = dict(current_context) if current_context else _review_context(pending)
    return _compact_review({
        "action": "review",
        "run_id": pending["run_id"],
        "target_id": target_id,
        "revision": pending["revision"],
        **context,
        "diff_truncated": pending["diff_truncated"],
    })


def _prepare_pending_for_read(state: Path, target_id: str) -> None:
    """Recover interrupted writes while preserving committed revision ambiguity."""
    target_id = _validate_target_id(target_id)
    record = _read_recovery_record(state, target_id)
    commit = _read_commit_record(state, target_id)
    if commit is not None and record is not None and record.get("kind") == "replace":
        if not _replacement_matches_commit(state, target_id, commit):
            raise WorkspaceError("pending committed replacement is incomplete")
        return
    _recover_pending(state, target_id)


def pending_reviews(
    workspace: str | Path,
    *,
    targets: str | Path | None = None,
    target_id: str | None = None,
) -> dict[str, object]:
    """Return resumable pending reviews without refetching monitored targets."""
    root = _workspace(workspace)
    return _collect_pending_reviews(
        root, _current_review_contexts(targets), target_id=target_id
    )


def _collect_pending_reviews(
    root: Path,
    current_contexts: Mapping[str, Mapping[str, object]] | None,
    *,
    target_id: str | None = None,
) -> dict[str, object]:
    """Collect reviews against one validated configuration or saved recovery context."""
    state = _state_dir(root)
    target_ids = _pending_target_ids(state)
    blocked: dict[str, str] = {}
    for pending_target_id in target_ids:
        try:
            _prepare_pending_for_read(state, pending_target_id)
        except WorkspaceError as exc:
            record = _read_recovery_record(state, pending_target_id)
            if not isinstance(
                exc, (_UnresolvedSectionError, _DeferredReportError)
            ) and (record is None or record["kind"] != "archive"):
                raise
            if pending_target_id == target_id:
                raise
            blocked[pending_target_id] = str(exc)
    target_ids = [item for item in _pending_target_ids(state) if item not in blocked]
    if target_id is not None:
        target_id = _validate_target_id(target_id)
        if target_id not in target_ids:
            raise WorkspaceError("no valid pending decision exists for target")
        return {
            "reviews": [
                _pending_review(
                    state,
                    target_id,
                    current_context=(
                        None
                        if current_contexts is None
                        else current_contexts.get(target_id, {})
                    ),
                )
            ]
        }

    result: dict[str, object] = {
        "reviews": [
            _pending_review_handle(
                state,
                current,
                current_context=(
                    None
                    if current_contexts is None
                    else current_contexts.get(current, {})
                ),
            )
            for current in target_ids
        ]
    }
    if blocked:
        result["blocked"] = [
            {"error": error, "target_id": blocked_id}
            for blocked_id, error in sorted(blocked.items())
        ]
    return result


def _finish_interrupted_discard(
    state: Path, target_id: str, intent: Mapping[str, object], section: str | None
) -> dict[str, object]:
    """Finish an interrupted discard; one on an unresolved section needs a choice."""
    if section is not None and intent.get("section") is None:
        _write_recovery_record(state, {**intent, "section": section})
    paths = _existing_pending_paths(state, target_id)
    run_id = None
    unread: list[str] = []
    if paths is not None and _optional_lstat(paths[0], "pending decision"):
        pending = _read_pending(state, target_id)
        run_id = pending["run_id"]
        unread = _unverified_links(pending)
    _recover_pending(state, target_id)
    return {
        "action": "discarded",
        "run_id": run_id,
        "target_id": target_id,
        **({"unverified_links": unread} if unread else {}),
    }


def discard_pending(
    workspace: str | Path, target_id: str, *, section: str | None = None
) -> dict[str, object]:
    """Discard one pending review so a conflicted target can be checked again.

    ``section`` (``"keep"`` or ``"retract"``) settles a run section an earlier
    version wrote whose owner is unresolved; it is required only then.
    """
    if section not in {None, "keep", "retract"}:
        raise WorkspaceError("section must be keep or retract")
    root = _workspace(workspace)
    state = _state_dir(root)
    intent = _read_recovery_record(state, target_id)
    if (
        intent is not None
        and intent["kind"] == "cleanup"
        and intent.get("purpose") == "discard"
    ):
        return _finish_interrupted_discard(state, target_id, intent, section)
    settled = False
    if (
        section is not None
        and intent is not None
        and intent["kind"] in {"decided", "archive"}
        and "replaces" not in intent
    ):
        # An earlier version's accepted decision waits for exactly this
        # choice; it settles the section, and the decision then completes.
        # The review keeps the choice first, so it outlives a withdrawal.
        replaces = _record_replaces(root, state, intent, section)
        _record_section_choice(state, target_id, section)
        intent = {**intent, "replaces": replaces}
        _write_recovery_record(state, intent)
        settled = True
    if intent is not None and intent["kind"] == "archive":
        try:
            completed = _complete_archive(root, state, intent)
        except _WithdrawnDecisionError:
            if settled:
                _retract_settled_section(state, target_id)
                raise
            # A frozen report that can never be written no longer binds the
            # review, which can be discarded like any other.
            intent = None
        except WorkspaceError as exc:
            raise WorkspaceError(
                f"evidence archival transaction is in progress and blocked: {exc}"
            ) from exc
        else:
            if settled:
                return completed
            raise WorkspaceError(
                "evidence archival transaction was completed during recovery; "
                "nothing remains to discard"
            )
    if intent is not None and intent["kind"] == "decided":
        try:
            cleanup = _complete_decision(root, state, intent)
        except _WithdrawnDecisionError:
            if settled:
                # The choice settled the section; the review stays pending
                # for a corrected decision instead of being discarded.
                _retract_settled_section(state, target_id)
                raise
            cleanup = None
        if cleanup is not None and settled:
            return _finalized_result(root, cleanup)
        if cleanup is not None:
            raise WorkspaceError(
                "the accepted decision was completed during recovery; "
                "nothing remains to discard"
            )
    _prepare_pending_for_read(state, target_id)
    pending = _read_pending(state, target_id)
    run_id = str(pending["run_id"])
    unread = _unverified_links(pending)
    _recover_pending(state, target_id, revision=str(pending["revision"]))
    _discard_pending(state, target_id, section)
    return {
        "action": "discarded",
        "run_id": run_id,
        "target_id": target_id,
        **({"unverified_links": unread} if unread else {}),
    }


def _require(condition: object, message: str) -> None:
    if not condition:
        raise WorkspaceError(message)


def _json_text(value: object) -> str:
    with _integer_text_limit():
        return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ingestion_id(target_id: str, revision: str) -> str:
    """Identify one accepted revision transaction, not URL or content."""
    canonical = json.dumps(
        ["wsum-ingestion", 1, target_id, revision], separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _read_limited(path: Path, limit: int, description: str) -> bytes:
    info = _optional_lstat(path, description)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise WorkspaceError(f"{description} is missing or invalid")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise WorkspaceError(f"cannot read {description}") from exc
    _require(len(data) <= limit, f"{description} is missing or invalid")
    return data


def _json_object(data: bytes, description: str) -> dict[str, Any]:
    try:
        with _integer_text_limit():
            value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceError(f"{description} is invalid") from exc
    _require(isinstance(value, dict), f"{description} is invalid")
    return cast("dict[str, Any]", value)


def _hash_file(path: Path, limit: int, description: str) -> tuple[int, str]:
    info = _optional_lstat(path, description)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise WorkspaceError(f"{description} is missing or invalid")
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                digest.update(chunk)
    except OSError as exc:
        raise WorkspaceError(f"cannot read {description}") from exc
    _require(size <= limit, f"{description} is missing or invalid")
    return size, digest.hexdigest()


def _archive_links_text(link_review: object) -> str:
    if link_review is None:
        body: dict[str, object] = {
            "available": False,
            "documents": [],
            "incomplete": False,
            "note": "No linked-document review was retained for this revision.",
            "omitted": 0,
            "schema": _LINKS_SCHEMA,
        }
    else:
        review = cast("dict[str, Any]", link_review)
        body = {
            "available": True,
            "documents": [
                {"entry_id": f"link-{index}", **cast("dict[str, Any]", document)}
                for index, document in enumerate(review["documents"], start=1)
            ],
            "incomplete": review["incomplete"],
            "omitted": review["omitted"],
            "schema": _LINKS_SCHEMA,
        }
    return _json_text(body)


def _archive_payloads(
    review: Mapping[str, object], candidate: bytes
) -> dict[str, bytes]:
    return {
        "parent.txt": candidate,
        "diff.txt": str(review["diff"]).encode("utf-8"),
        "links.json": _archive_links_text(review.get("link_review")).encode("utf-8"),
    }


def _archive_metadata(
    *,
    ingestion_id: str,
    review: Mapping[str, object],
    interests: object,
    payloads: Mapping[str, bytes],
    pending: Mapping[str, object],
    archived_at: str,
    report_sha256: str,
) -> str:
    links = json.loads(payloads["links.json"])
    return _json_text({
        "archived_at": archived_at,
        "candidate_sha256": pending["candidate_sha256"],
        "decision": {"material": True, "report_sha256": report_sha256},
        "diff_truncated": review["diff_truncated"],
        "diff_truncated_note": (
            "Retained flag; also true when linked evidence was incomplete."
        ),
        "expected_sha256": pending["expected_sha256"],
        "ingestion_id": ingestion_id,
        "interests": interests,
        "payloads": {
            name: {
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                **_payload_flags(name, links),
            }
            for name, data in payloads.items()
        },
        "provenance": {
            "archived_at_meaning": "time this bundle was prepared, not source time",
            "source_fetched_at": None,
            "source_published_at": None,
            "unavailable": ["source_fetched_at", "source_published_at"],
        },
        "revision": review["revision"],
        "run_id": review["run_id"],
        "schema": _EVIDENCE_SCHEMA,
        "target_id": review["target_id"],
        "url": review["url"],
    })


def _payload_flags(name: str, links: Mapping[str, object]) -> dict[str, object]:
    if name == "parent.txt":
        return {"complete_normalized_candidate": True}
    if name == "links.json":
        return {
            "available": links["available"],
            "incomplete": links["incomplete"],
            "omitted": links["omitted"],
        }
    return {}


def _validate_archive_metadata(
    metadata: Mapping[str, Any], ingestion_id: str
) -> dict[str, dict[str, Any]]:
    payloads = metadata.get("payloads")
    valid = (
        metadata.get("schema") == _EVIDENCE_SCHEMA
        and metadata.get("ingestion_id") == ingestion_id
        and isinstance(metadata.get("target_id"), str)
        and isinstance(metadata.get("revision"), str)
        and isinstance(payloads, dict)
        and set(cast("dict[str, Any]", payloads)) == set(_ARCHIVE_PAYLOAD_LIMITS)
    )
    _require(valid, "evidence metadata is invalid")
    _require(
        _ingestion_id(str(metadata["target_id"]), str(metadata["revision"]))
        == ingestion_id,
        "evidence metadata is invalid",
    )
    entries = cast("dict[str, object]", payloads)
    for name, raw in entries.items():
        entry = cast("dict[str, Any]", raw if isinstance(raw, dict) else {})
        _require(
            type(entry.get("bytes")) is int
            and 0 <= entry["bytes"] <= _ARCHIVE_PAYLOAD_LIMITS[name]
            and isinstance(entry.get("sha256"), str)
            and _SHA256_RE.fullmatch(entry["sha256"]) is not None,
            "evidence metadata is invalid",
        )
    return cast("dict[str, dict[str, Any]]", entries)


def _validate_archive_intent(record: dict[str, object]) -> dict[str, object]:
    report = record.get("report")
    metadata_text = record.get("metadata")
    diff = record.get("diff")
    replaces = record.get("replaces")
    valid = (
        frozenset(record) - {"replaces"} == _INTENT_FIELDS
        and (
            replaces is None
            or (
                isinstance(replaces, str) and _SHA256_RE.fullmatch(replaces) is not None
            )
        )
        and isinstance(diff, str)
        and isinstance(report, str)
        and 0 < len(report.encode("utf-8")) <= _MAX_ARCHIVE_REPORT_BYTES
        and isinstance(metadata_text, str)
        and len(metadata_text.encode("utf-8")) <= _MAX_ARCHIVE_METADATA_BYTES
        and isinstance(record.get("archived_at"), str)
        and isinstance(record.get("revision"), str)
        and _REVISION_RE.fullmatch(cast("str", record["revision"])) is not None
        and isinstance(record.get("run_id"), str)
        and _RUN_ID_RE.fullmatch(cast("str", record["run_id"])) is not None
    )
    _require(valid, "pending recovery record is invalid")
    _require(
        record["report_sha256"] == _text_sha256(cast("str", report))
        and record["metadata_sha256"] == _text_sha256(cast("str", metadata_text))
        and record["ingestion_id"]
        == _ingestion_id(str(record["target_id"]), str(record["revision"])),
        "pending recovery record is invalid",
    )
    _validate_sha256(record["candidate_sha256"], "candidate_sha256")
    _validate_sha256(record["expected_sha256"], "expected_sha256", allow_none=True)
    metadata = _json_object(cast("str", metadata_text).encode("utf-8"), "metadata")
    frozen = _validate_archive_metadata(metadata, cast("str", record["ingestion_id"]))
    diff_bytes = cast("str", diff).encode("utf-8")
    _require(
        frozen["diff.txt"]["bytes"] == len(diff_bytes)
        and frozen["diff.txt"]["sha256"] == hashlib.sha256(diff_bytes).hexdigest(),
        "pending recovery record is invalid",
    )
    return record


def _evidence_directory(root: Path, *, create: bool) -> Path | None:
    path = _internal_dir(root) / _EVIDENCE_DIR
    if create:
        return _ensure_directory(path, "evidence directory", sync_parent=True)
    info = _optional_lstat(path, "evidence directory")
    if info is None:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError("evidence directory must be a non-symlink directory")
    return path


def _read_receipt(
    root: Path, ingestion_id: str
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Return a digest-verified committed bundle, or None when not committed."""
    evidence = _evidence_directory(root, create=False)
    if evidence is None:
        return None
    bundle = evidence / ingestion_id
    info = _optional_lstat(bundle, "evidence bundle")
    if info is None:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError("evidence bundle must be a non-symlink directory")
    if _optional_lstat(bundle / "committed.json", "evidence receipt") is None:
        return None  # staged evidence without a receipt is never an accepted update
    receipt = _json_object(
        _read_limited(
            bundle / "committed.json", _MAX_ARCHIVE_RECEIPT_BYTES, "evidence receipt"
        ),
        "evidence receipt",
    )
    metadata_bytes = _read_limited(
        bundle / "metadata.json", _MAX_ARCHIVE_METADATA_BYTES, "evidence metadata"
    )
    metadata = _json_object(metadata_bytes, "evidence metadata")
    payloads = _validate_archive_metadata(metadata, ingestion_id)
    decision = metadata.get("decision")
    _require(
        frozenset(receipt) == _RECEIPT_FIELDS
        and receipt["schema"] == _EVIDENCE_SCHEMA
        and receipt["ingestion_id"] == ingestion_id
        and receipt["material"] is True
        and receipt["manifest_sha256"] == hashlib.sha256(metadata_bytes).hexdigest()
        and isinstance(decision, dict)
        and receipt["report_section_sha256"]
        == cast("dict[str, Any]", decision).get("report_sha256")
        and receipt["target_id"] == metadata["target_id"]
        and receipt["revision"] == metadata["revision"]
        and receipt["run_id"] == metadata.get("run_id")
        and receipt["archived_at"] == metadata.get("archived_at"),
        "evidence receipt is invalid",
    )
    for name, entry in payloads.items():
        size, digest = _hash_file(
            bundle / name, _ARCHIVE_PAYLOAD_LIMITS[name], f"evidence {name}"
        )
        _require(
            size == entry["bytes"] and digest == entry["sha256"],
            f"evidence {name} does not match its digest",
        )
    return metadata, receipt


def _remove_staged_evidence(root: Path, ingestion_id: str) -> None:
    """Remove a bundle that :func:`_read_receipt` found staged without a receipt."""
    evidence = _evidence_directory(root, create=False)
    if evidence is None or _optional_lstat(evidence / ingestion_id, "bundle") is None:
        return
    try:
        shutil.rmtree(evidence / ingestion_id)
        _fsync_directory(evidence)
    except OSError as exc:
        raise WorkspaceError("cannot remove staged evidence") from exc


def _install_evidence_file(path: Path, data: bytes, description: str) -> None:
    """Install one bundle file atomically, reusing identical bytes."""
    info = _optional_lstat(path, description)
    if info is not None:
        _require(
            stat.S_ISREG(info.st_mode)
            and info.st_size == len(data)
            and path.read_bytes() == data,
            f"{description} conflicts with existing evidence",
        )
        return
    temporary = _write_temporary_file(path, data, description)
    try:
        temporary.replace(path)
    except OSError as exc:
        raise WorkspaceError(f"cannot install {description}") from exc
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
    try:
        _fsync_directory(path.parent)
    except OSError as exc:
        raise WorkspaceError(f"cannot fsync {description} directory") from exc
    _require(path.read_bytes() == data, f"{description} read-back mismatch")


def _stage_evidence(
    root: Path, intent: Mapping[str, object], payloads: Mapping[str, bytes]
) -> Path:
    evidence = cast("Path", _evidence_directory(root, create=True))
    bundle = _ensure_directory(
        evidence / str(intent["ingestion_id"]),
        "evidence bundle directory",
        sync_parent=True,
    )
    files = {**payloads, "metadata.json": str(intent["metadata"]).encode("utf-8")}
    for name, data in files.items():
        _install_evidence_file(bundle / name, data, f"evidence {name}")
    return bundle


def _archive_receipt_text(intent: Mapping[str, object]) -> str:
    return _json_text({
        "archived_at": intent["archived_at"],
        "ingestion_id": intent["ingestion_id"],
        "manifest_sha256": intent["metadata_sha256"],
        "material": True,
        "report_section_sha256": intent["report_sha256"],
        "revision": intent["revision"],
        "run_id": intent["run_id"],
        "schema": _EVIDENCE_SCHEMA,
        "target_id": intent["target_id"],
    })


def _archive_result(root: Path, source: Mapping[str, object]) -> dict[str, object]:
    ingestion_id = str(source["ingestion_id"])
    return {
        "action": "finalized",
        "evidence_path": str(root / _INTERNAL_DIR / _EVIDENCE_DIR / ingestion_id),
        "ingestion_id": ingestion_id,
        "material": True,
        "report_path": str(root / _OUTPUT_DIR / _REPORT_DIR / f"{source['run_id']}.md"),
        "target_id": source["target_id"],
    }


def _complete_archive(
    root: Path, state: Path, intent: Mapping[str, object]
) -> dict[str, object]:
    """Resume or finish a prepared archive transaction from its frozen intent."""
    target_id = str(intent["target_id"])
    existing = _read_receipt(root, str(intent["ingestion_id"]))
    if existing is None:
        if "replaces" not in intent:
            # An earlier version's intent: settle whose an existing section is
            # while the unpromoted baseline still shows it.
            intent = {**intent, "replaces": _record_replaces(root, state, intent)}
            _write_recovery_record(state, intent)
        # Earlier versions froze archives before rendering their report.
        _withdraw_if_unrenderable(root, state, intent)
        try:
            pending = _read_pending(state, target_id)
            candidate = _read_text_bytes(_candidate_path(state, target_id), "candidate")
        except WorkspaceError as exc:
            raise WorkspaceError(
                f"archive transaction cannot resume without pending evidence: {exc}"
            ) from exc
        # The diff is frozen in the intent so archive recovery is independent of
        # any later baseline promotion.
        review = {**pending, "diff": intent["diff"]}
        payloads = _archive_payloads(review, candidate)
        frozen = _validate_archive_metadata(
            _json_object(str(intent["metadata"]).encode("utf-8"), "metadata"),
            str(intent["ingestion_id"]),
        )
        _require(
            pending["revision"] == intent["revision"]
            and pending["run_id"] == intent["run_id"]
            and hashlib.sha256(candidate).hexdigest() == intent["candidate_sha256"]
            and pending["candidate_sha256"] == intent["candidate_sha256"]
            and all(
                len(data) == frozen[name]["bytes"]
                and hashlib.sha256(data).hexdigest() == frozen[name]["sha256"]
                for name, data in payloads.items()
            ),
            "pending review does not match the archive transaction",
        )
        bundle = _stage_evidence(root, intent, payloads)
        promoted = _promote_snapshot(
            state,
            target_id=target_id,
            expected_sha256=intent["expected_sha256"],
            candidate_sha256=intent["candidate_sha256"],
            candidate_data=candidate,
        )
        _require(
            promoted.get("action") == "snapshot_promoted",
            "snapshot conflict; archive transaction preserved",
        )
        _write_report(
            root,
            str(intent["run_id"]),
            target_id,
            str(intent["report"]),
            cast("str | None", intent["replaces"]),
        )
        _install_evidence_file(
            bundle / "committed.json",
            _archive_receipt_text(intent).encode("utf-8"),
            "evidence receipt",
        )
    else:
        _, receipt = existing
        _require(
            receipt["manifest_sha256"] == intent["metadata_sha256"]
            and receipt["report_section_sha256"] == intent["report_sha256"],
            "evidence receipt does not match the archive transaction",
        )
    cleanup = _finalize_cleanup_record(
        target_id,
        str(intent["revision"]),
        True,  # ruff: ignore[boolean-positional-value-in-call]
        str(intent["report"]),
        str(intent["run_id"]),
    )
    # Replacing the intent retires the archive obligation only after the receipt
    # is durable; the remaining cleanup is the ordinary finalize cleanup.
    _write_recovery_record(state, cleanup)
    _complete_cleanup_record(state, cleanup)
    return _archive_result(root, intent)


def _prepare_archive(
    root: Path,
    state: Path,
    target_id: str,
    report: str,
    targets: str | Path | None,
    replaces: str | None = None,
) -> dict[str, object]:
    """Validate and freeze one material decision, then complete its archive."""
    if targets is None:
        raise WorkspaceError("--targets is required to prepare an evidence archive")
    target = next(
        (item for item in load_targets(targets) if item["target_id"] == target_id),
        None,
    )
    if target is None or target["action"] == "skip_disabled":
        raise WorkspaceError(
            "target is not active in the current configuration; evidence not archived"
        )
    # ``finalize`` has already checked that the baseline is current.
    pending = _read_pending(state, target_id)
    context = _target_review_contexts([target])[target_id]
    review = _pending_review(state, target_id, current_context=context)
    candidate = _read_text_bytes(_candidate_path(state, target_id), "candidate")
    payloads = _archive_payloads(review, candidate)
    for name, data in payloads.items():
        _require(
            len(data) <= _ARCHIVE_PAYLOAD_LIMITS[name],
            f"{name} exceeds the evidence archive size limit",
        )
    _require(
        len(report.encode("utf-8")) <= _MAX_ARCHIVE_REPORT_BYTES,
        "report exceeds the evidence archive size limit",
    )
    ingestion_id = _ingestion_id(target_id, str(review["revision"]))
    metadata = _archive_metadata(
        ingestion_id=ingestion_id,
        review=review,
        interests=context["interests"],
        payloads=payloads,
        pending=pending,
        archived_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        report_sha256=_text_sha256(report),
    )
    _require(
        len(metadata.encode("utf-8")) <= _MAX_ARCHIVE_METADATA_BYTES,
        "evidence metadata exceeds the evidence archive size limit",
    )
    intent: dict[str, object] = {
        "archived_at": json.loads(metadata)["archived_at"],
        "candidate_sha256": pending["candidate_sha256"],
        "diff": review["diff"],
        "expected_sha256": pending["expected_sha256"],
        "ingestion_id": ingestion_id,
        "kind": "archive",
        "metadata": metadata,
        "metadata_sha256": _text_sha256(metadata),
        "replaces": replaces,
        "report": report,
        "report_sha256": _text_sha256(report),
        "revision": review["revision"],
        "run_id": review["run_id"],
        "target_id": target_id,
        "version": _ARCHIVE_INTENT_VERSION,
    }
    _require(
        len(_json_text(intent).encode("utf-8")) <= _MAX_ARCHIVE_INTENT_BYTES,
        "archive intent exceeds the evidence archive size limit",
    )
    _write_recovery_record(state, intent)
    return _complete_archive(root, state, intent)


def _finalize_archive_intent(
    root: Path,
    state: Path,
    intent: Mapping[str, object],
    revision: str,
    report: str | None,
) -> dict[str, object]:
    """Finish an outstanding archive obligation whatever options the caller gave."""
    _require(
        report is not None
        and intent["revision"] == revision
        and intent["report_sha256"] == _text_sha256(report),
        "decision does not match the prepared archive transaction",
    )
    return _complete_archive(root, state, intent)


def _finalize_from_receipt(
    root: Path,
    state: Path,
    recovery: Mapping[str, object] | None,
    ingestion_id: str,
    revision: str,
    report: str | None,
) -> dict[str, object] | None:
    """Answer a retry from a durable receipt before any pending state is needed."""
    existing = _read_receipt(root, ingestion_id)
    if existing is None:
        return None
    _, receipt = existing
    _require(
        report is not None and receipt["report_section_sha256"] == _text_sha256(report),
        "decision does not match the archived evidence receipt",
    )
    if (
        recovery is not None
        and recovery.get("kind") == "cleanup"
        and recovery.get("revision") == revision
    ):
        _complete_cleanup_record(state, recovery)
    return _archive_result(root, receipt)


def _validate_evidence(value: object) -> list[str]:
    """Validate the monitored-evidence excerpts a material decision quotes."""
    if (
        not isinstance(value, list)
        or not 1 <= len(cast("list[object]", value)) <= _MAX_EVIDENCE_EXCERPTS
    ):
        raise WorkspaceError(
            "material decisions require 1 to "
            f"{_MAX_EVIDENCE_EXCERPTS} evidence excerpts"
        )
    excerpts: list[str] = []
    for item in cast("list[object]", value):
        if (
            not isinstance(item, str)
            or len(item) > _MAX_EVIDENCE_CHARS
            or not any(character.isalnum() for character in item)
        ):
            raise WorkspaceError("evidence excerpts must be short non-blank text")
        excerpts.append(item)
    return excerpts


def _evidence_text(text: str) -> str:
    """Collapse whitespace and Markdown block-quote markers for matching."""
    return " ".join(re.sub(r"(?m)^[ \t]*(?:>[ \t]?)+", "", text).split())


_Change = tuple[list[str], list[str]]


def _diff_groups(diff: str, *, bound: str | None = None) -> list[_Change]:
    """Return the normalized (added, removed) texts of each change of a diff.

    Consecutive changed lines form one change, and a removed line after an
    added one starts the next, so the moved-line pairs of a reorder listing
    stay separate. A line-set section has no positions, so its lines are
    never joined (lines it lists together need not be adjacent), and the
    whole section is one change: a phrase on both a removed and an added line
    there, such as the unchanged part of an edited line, is neither gained
    nor lost.

    ``bound`` is the output bound that cut the diff, if any. A ``"bytes"`` cut
    may end inside a word or number (``$5`` of ``$50``), so the last word is
    dropped. A line-set section the cut ended lists its removed and added
    lines alternately, so a removed line balancing a listed added one may be
    missing: its added lines count only once a ``+`` line without a ``-``
    line before it shows that every removed line was listed.
    """
    lines = diff.splitlines()
    if lines[:2] == ["--- previous", "+++ current"]:
        # File headers occur only as the preamble; a later line that looks
        # like one is page content in a change.
        lines = lines[2:]
    if bound == "bytes" and lines:
        lines[-1] = re.sub(r"\S*$", "", lines[-1])
    positional = True
    groups: list[tuple[list[str], list[str], bool]] = []
    current: tuple[list[str], list[str], bool] | None = None
    removed_listed = True
    previous_sign = ""
    for line in lines:
        if line.startswith("@@"):
            positional = monitor.LINE_SET_DIFF_NOTICE not in line
            current = None if positional else ([], [], False)
            if current is not None:
                groups.append(current)
            removed_listed = positional
            previous_sign = ""
            continue
        if line[:1] not in {"+", "-"}:
            # Context ends a change; a line-set section has no context lines.
            current = None
            continue
        if current is None or (positional and line[0] == "-" and current[0]):
            current = ([], [], positional)
            groups.append(current)
        if line[0] == "+" and previous_sign != "-":
            removed_listed = True
        previous_sign = line[0]
        (current[0] if line[0] == "+" else current[1]).append(line[1:])
    if bound is not None and not removed_listed:
        # The cut ended a line-set section before all its removed lines.
        groups[-1][0].clear()
    changes: list[_Change] = []
    for added, removed, joined in groups:
        sides = [
            (["\n".join(side)] if side else []) if joined else side
            for side in (added, removed)
        ]
        if sides[0] or sides[1]:
            changes.append((
                [_evidence_text(text) for text in sides[0]],
                [_evidence_text(text) for text in sides[1]],
            ))
    return changes


def _occurrences(text: str, excerpt: str) -> int:
    """Count an excerpt in normalized text, never inside a longer number."""
    pattern = re.escape(excerpt)
    if excerpt[0].isdigit():
        pattern = r"(?<!\d)(?<!\d[.,])" + pattern
    if excerpt[-1].isdigit():
        pattern += r"(?!\d|[.,]\d)"
    return len(re.findall(pattern, text))


def _verbatim_linked_texts(pending: Mapping[str, object]) -> list[str]:
    link_review = pending.get("link_review")
    if not isinstance(link_review, Mapping):
        return []
    documents = cast("Mapping[str, object]", link_review)["documents"]
    texts: list[str] = []
    for document in cast("list[Mapping[str, object]]", documents):
        if document.get("fidelity") != "verbatim":
            continue
        text = _evidence_text(str(document["text"]))
        if document.get("truncated") is not False:
            # The bound may split the last word or number ("$5" of "$50"):
            # only text before it is known to be verbatim.
            text = text.rpartition(" ")[0]
        texts.append(text)
    return texts


def _unverified_links(pending: Mapping[str, object]) -> list[str]:
    """Return linked documents that failed or whose fidelity is unknown."""
    link_review = pending.get("link_review")
    if not isinstance(link_review, Mapping):
        return []
    documents = cast("Mapping[str, object]", link_review)["documents"]
    return [
        str(document["url"])
        for document in cast("list[Mapping[str, object]]", documents)
        if document.get("fidelity") != "verbatim"
    ]


def _retained_changes(pending: Mapping[str, object]) -> list[_Change]:
    """Return the changes a review's retained (possibly bounded) diff shows.

    A review from an earlier version did not record which bound, if any, cut
    its diff; a truncated one shows it in the diff's size (see
    :func:`_inferred_bound`).
    """
    diff = str(pending["diff"])
    if "diff_bound" in pending:
        bound = cast("str | None", pending["diff_bound"])
    else:
        bound = _inferred_bound(diff) if pending.get("diff_truncated") else None
    return _diff_groups(diff, bound=bound)


def _changed(text: str, is_removed: bool, changes: Sequence[_Change]) -> bool:
    """Return whether any (added, removed) change gains (or loses) ``text``."""
    sign = -1 if is_removed else 1
    return any(
        sign
        * (
            sum(_occurrences(item, text) for item in added)
            - sum(_occurrences(item, text) for item in removed)
        )
        > 0
        for added, removed in changes
    )


def _check_report_evidence(
    pending: Mapping[str, object],
    report: str,
    evidence: Sequence[str],
    *,
    candidate: bytes,
    baseline: bytes,
    promoted: bool = False,
) -> None:
    """Bind a material report to its source URL and the change itself.

    An added excerpt must occur more often in the candidate than in the
    baseline (or in verbatim linked-document text); a ``Removed: <excerpt>``
    must occur less often. Both are quoted the same way in the report. Whole
    versions are compared, so a passage present in both is never evidence,
    and neither a truncated nor an omitted diff hides a genuine change. A
    change of position counts too: an excerpt gained (or lost) within one
    change of the versions' positional diff, such as a swapped price, is
    evidence even when both versions contain it equally often. A number never
    matches inside a longer number (``$5`` is not in ``$50``), in the
    versions, in linked documents, or in the report's quotation.

    Either way, an excerpt must occur contiguously in the version it claims
    (the candidate, or the baseline for a removal), so lines a diff lists
    together never form a sentence the page did not contain.

    ``promoted`` means an earlier version advanced the baseline before it
    recorded the decision; only the review's retained diff and the candidate
    then remain. A retained diff may be bounded, so a removed excerpt must
    also be absent from the candidate, and its last word may be clipped, so it
    is dropped. Without retained changed lines, the change itself is
    unverifiable: only verbatim linked-document text is evidence.
    """
    if str(pending["url"]) not in report:
        raise WorkspaceError("material report must cite the monitored URL")
    linked = _verbatim_linked_texts(pending)
    current = _evidence_text(candidate.decode("utf-8"))
    previous = _evidence_text(baseline.decode("utf-8"))
    changes = _retained_changes(pending) if promoted else [([current], [previous])]
    positional: list[_Change] | None = None
    quoted = _evidence_text(report)
    for index, excerpt in enumerate(evidence, start=1):
        normalized = _evidence_text(excerpt)
        is_removed = normalized.startswith(_REMOVED_PREFIX)
        text = normalized[len(_REMOVED_PREFIX) :] if is_removed else normalized
        # Verbatim linked text is checked first: it needs no diff of the page.
        linked_found = not is_removed and any(
            _occurrences(document, text) > 0 for document in linked
        )
        found = linked_found or _changed(text, is_removed, changes)
        if not found and not promoted:
            if positional is None:
                diff, _, _ = monitor._bounded_diff(  # pyright: ignore[reportPrivateUsage]
                    candidate.decode("utf-8"),
                    baseline.decode("utf-8"),
                    max_diff_lines=sys.maxsize,
                    max_diff_bytes=sys.maxsize,
                )
                positional = _diff_groups(diff)
            found = _changed(text, is_removed, positional)
        if found and not linked_found:
            in_candidate = _occurrences(current, text) > 0
            found = (
                not in_candidate
                if is_removed and promoted
                else in_candidate
                if not is_removed
                else _occurrences(previous, text) > 0
            )
        if not found and promoted and not changes:
            raise WorkspaceError(
                f"evidence excerpt {index} cannot be verified: an earlier version "
                "advanced the baseline without keeping this change's diff, so "
                "only verbatim linked-document text can be quoted; otherwise "
                "discard the review so its run reports the change as discarded"
            )
        if not found:
            side = "removed" if is_removed else "added"
            raise WorkspaceError(
                f"evidence excerpt {index} is not {side} text of this change"
            )
        if not _occurrences(quoted, normalized):
            raise WorkspaceError(f"report must quote evidence excerpt {index}")


def _report_section(root: Path, run_id: str, target_id: str) -> str | None:
    """Return a target's managed section in its run report, if present."""
    if _optional_lstat(root / _OUTPUT_DIR / _REPORT_DIR, "report directory") is None:
        return None
    existing = _read_optional_report(_report_path(_report_dir(root), run_id))
    return None if existing is None else _section_in(existing, target_id)


def _section_in(report: bytes, target_id: str) -> str | None:
    """Return a target's managed section in a run report's bytes, if present."""
    text = report.decode("utf-8")
    start_marker = f"<!-- wsum:target {target_id}:start -->\n"
    end_marker = f"\n<!-- wsum:target {target_id}:end -->"
    start = text.find(start_marker)
    end = text.find(end_marker, max(start, 0))
    if start < 0 or end < 0:
        return None
    return text[start + len(start_marker) : end]


def _validate_decision(
    payload: Mapping[str, object],
) -> tuple[str, str, bool, str | None, list[str]]:
    """Validate a decision; return target, revision, materiality, report, evidence."""
    unsupported = set(payload) - {
        "accept_truncated",
        "accept_unverified_links",
        "evidence",
        "material",
        "report",
        "revision",
        "target_id",
    }
    if unsupported:
        raise WorkspaceError("decision contains unsupported fields")
    target_id = payload.get("target_id")
    revision = payload.get("revision")
    material = payload.get("material")
    if not isinstance(target_id, str) or not _TARGET_ID_RE.fullmatch(target_id):
        raise WorkspaceError("target_id is invalid")
    if not isinstance(revision, str) or not _REVISION_RE.fullmatch(revision):
        raise WorkspaceError("revision is invalid")
    if not isinstance(material, bool):
        raise WorkspaceError("material must be a boolean")

    report: str | None = None
    evidence: list[str] = []
    if material:
        report_value = payload.get("report")
        if not isinstance(report_value, str) or not report_value:
            raise WorkspaceError("material decisions require a non-empty report")
        report = report_value
        evidence = _validate_evidence(payload.get("evidence"))
    elif "evidence" in payload:
        raise WorkspaceError("non-material decisions take no evidence")
    for field in ("accept_truncated", "accept_unverified_links"):
        if field in payload and (payload[field] is not True or material):
            raise WorkspaceError(f"{field} must be true on a non-material decision")
    return target_id, revision, material, report, evidence


def _finalize_record_matches(
    record: Mapping[str, object],
    revision: str,
    material: bool,
    report: str | None,
) -> bool:
    report_sha256 = (
        None if report is None else hashlib.sha256(report.encode("utf-8")).hexdigest()
    )
    return (
        record.get("kind") == "cleanup"
        and record.get("purpose") == "finalize"
        and record.get("revision") == revision
        and record.get("material") is material
        and record.get("report_sha256") == report_sha256
    )


def _finalized_result(root: Path, record: Mapping[str, object]) -> dict[str, object]:
    target_id = _validate_target_id(record.get("target_id"))
    material = record.get("material")
    result: dict[str, object] = {
        "action": "finalized",
        "target_id": target_id,
        "material": material,
    }
    if material is True:
        run_id = _validate_run_id(record.get("run_id"))
        result["report_path"] = str(root / _OUTPUT_DIR / _REPORT_DIR / f"{run_id}.md")
    return result


def _manual_review(
    pending: Mapping[str, object], payload: Mapping[str, object]
) -> dict[str, object] | None:
    """Return why a non-material decision cannot yet clear this review.

    Each acknowledgment covers one kind of gap: a bounded diff or omitted
    links, and linked documents that failed or whose fidelity is unknown.
    Neither field stands in for the other.
    """
    unverified = _unverified_links(pending)
    required = [
        field
        for field, needed in (
            ("accept_truncated", pending["diff_truncated"] is True),
            ("accept_unverified_links", bool(unverified)),
        )
        if needed and payload.get(field) is not True
    ]
    if not required:
        return None
    return {
        "action": "manual_review_required",
        "target_id": pending["target_id"],
        "required": required,
        **({"unverified_links": unverified} if unverified else {}),
    }


def _finalize_baseline(state: Path, pending: Mapping[str, object]) -> bytes | None:
    """Return the review's baseline, or the candidate once already promoted.

    ``None`` means the snapshot is neither, so the review is stale.
    """
    baseline = _read_snapshot(state / "snapshots" / f"{pending['target_id']}.txt")
    digest = None if baseline is None else hashlib.sha256(baseline).hexdigest()
    if digest not in {pending["expected_sha256"], pending["candidate_sha256"]}:
        return None
    return b"" if baseline is None else baseline


def _verify_decision(
    root: Path,
    state: Path,
    pending: Mapping[str, object],
    report: str | None,
    evidence: Sequence[str],
    baseline: bytes,
) -> str | None:
    """Verify a decision against the old baseline before it is recorded.

    A promoted baseline without a recorded decision comes only from an
    earlier version. If it already wrote this review's section, that decision
    is committed and only the identical report may complete it; otherwise a
    material decision is verified against what remains of the change. Any
    other section an earlier version wrote must be shown to be stale; the
    decision then replaces it, and its digest is returned. A keep/retract
    choice recorded for the section (see :func:`_record_section_choice`)
    settles it instead: kept, the report follows it; retracted, it is
    replaced.
    """
    target_id = str(pending["target_id"])
    promoted = hashlib.sha256(baseline).hexdigest() == pending["candidate_sha256"]
    section = _report_section(root, str(pending["run_id"]), target_id)
    choice = _settled_choice(pending, section)
    if promoted and section is not None and choice is None:
        if report is None or section != report.strip():
            raise WorkspaceError(
                "decision does not match the report already written for this review"
            )
        return None
    if _is_unresolved(state, pending, section):
        # Earlier versions admitted a later revision into a run that had
        # reported the target, and wrote sections before their decisions.
        raise _UnresolvedSectionError(_UNRESOLVED_SECTION)
    if report is None and promoted and not _retained_changes(pending):
        # Nothing of the change survives to support either verdict.
        raise WorkspaceError(
            "this change cannot be verified: an earlier version advanced the "
            "baseline without keeping its diff; discard the review so its run "
            "reports the change as discarded"
        )
    if report is not None:
        _check_report_evidence(
            pending,
            report,
            evidence,
            candidate=_read_text_bytes(_candidate_path(state, target_id), "candidate"),
            baseline=baseline,
            promoted=promoted,
        )
    if section is None or (
        choice == "keep" and _section_owner(state, pending) != "stale"
    ):
        return None
    return _text_sha256(section)


def _unless_withdrawn(
    root: Path,
    state: Path,
    recovery: dict[str, Any] | None,
    report: str | None,
) -> dict[str, Any] | None:
    """Return the recovery record, or ``None`` once a corrected decision replaces it.

    An accepted decision or frozen archive whose report can never be written
    is withdrawn; resubmitting that same report fails, and any other decision
    is then verified like a new one.
    """
    if recovery is None or (
        recovery["kind"] != "decided"
        and (
            recovery["kind"] != "archive"
            or _read_receipt(root, str(recovery["ingestion_id"])) is not None
        )
    ):
        return recovery
    try:
        _withdraw_if_unrenderable(root, state, recovery)
    except _WithdrawnDecisionError:
        if recovery["report"] == report:
            raise
        return None
    return recovery


def finalize(
    workspace: str | Path,
    payload: Mapping[str, object],
    *,
    targets: str | Path | None = None,
    archive_evidence: bool = False,
) -> dict[str, object]:
    """Apply one semantic decision and safely advance its baseline.

    With ``archive_evidence``, a material decision also commits a durable,
    digest-verified evidence bundle under ``internal/evidence/<ingestion-id>/``.
    """
    target_id, revision, material, report, evidence = _validate_decision(payload)

    root = _workspace(workspace)
    state = _state_dir(root)
    commit = _read_commit_record(state, target_id)
    recovery = _unless_withdrawn(
        root, state, _read_recovery_record(state, target_id), report
    )
    if recovery is not None and recovery["kind"] == "archive":
        return _finalize_archive_intent(root, state, recovery, revision, report)
    archived = _finalize_from_receipt(
        root, state, recovery, _ingestion_id(target_id, revision), revision, report
    )
    if archived is not None:
        return archived
    if recovery is not None and recovery["kind"] == "decided":
        if recovery["revision"] != revision or recovery["report"] != report:
            raise WorkspaceError("decision does not match the accepted decision")
        if archive_evidence:
            raise WorkspaceError(
                "evidence archival cannot be adopted after the decision was "
                "accepted without it"
            )
        cleanup = _complete_decision(root, state, recovery)
        if cleanup is None:
            return {"action": "snapshot_conflict", "target_id": target_id}
        return _finalized_result(root, cleanup)
    if commit is not None:
        _recover_pending(state, target_id, revision=revision)
        recovery = _read_recovery_record(state, target_id)
    if recovery is not None and recovery.get("kind") == "cleanup":
        if recovery.get("purpose") == "finalize":
            if not _finalize_record_matches(recovery, revision, material, report):
                raise WorkspaceError("decision does not match pending cleanup")
            if archive_evidence:
                raise WorkspaceError(
                    "evidence archival cannot be adopted after finalization "
                    "completed without it"
                )
            _complete_cleanup_record(state, recovery)
            return _finalized_result(root, recovery)
        _recover_pending(state, target_id)
    elif recovery is not None:
        _recover_pending(state, target_id)

    if archive_evidence and _existing_pending_paths(state, target_id) is None:
        raise WorkspaceError(
            "no pending review or evidence receipt exists for this revision; "
            "archival cannot be adopted after a completed finalization"
        )
    pending = _read_pending(state, target_id)
    if pending["target_id"] != target_id:
        raise WorkspaceError("pending decision target does not match")
    if pending["revision"] != revision:
        raise WorkspaceError("decision revision does not match pending review")
    if not material and (manual := _manual_review(pending, payload)) is not None:
        return manual
    baseline = _finalize_baseline(state, pending)
    if baseline is None:
        return {"action": "snapshot_conflict", "target_id": target_id}
    replaces = _verify_decision(root, state, pending, report, evidence, baseline)
    if report is not None:
        # A section that cannot be stored must be rejected now: once recorded
        # or frozen for archival, the decision could only be completed as is.
        _rendered_report(root, str(pending["run_id"]), target_id, report, replaces)

    if archive_evidence and report is not None:
        return _prepare_archive(root, state, target_id, report, targets, replaces)

    # The decision is recorded before anything is exposed: an interrupted
    # finalization is completed (never dropped) by retry, discard, or reads.
    decision = _decision_record(
        target_id, revision, report, str(pending["run_id"]), replaces
    )
    _write_recovery_record(state, decision)
    cleanup = _complete_decision(root, state, decision)
    if cleanup is None:
        return {"action": "snapshot_conflict", "target_id": target_id}
    return _finalized_result(root, cleanup)


def _read_decision() -> Mapping[str, object]:
    try:
        value = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        raise WorkspaceError("stdin must contain a valid decision object") from exc
    if not isinstance(value, Mapping):
        raise WorkspaceError("decision must be an object")
    return cast("Mapping[str, object]", value)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True)
    parser.add_argument(
        "--targets",
        help="path to the target CSV, relative to the current directory or absolute",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    check_parser = subparsers.add_parser("check")
    check_parser.add_argument("--compact", action="store_true")
    check_parser.add_argument("--link-depth", type=int, default=_DEFAULT_LINK_DEPTH)
    check_parser.add_argument("--max-links", type=int, default=_MAX_LINKS)
    check_parser.add_argument(
        "--agent-fetch",
        action="store_true",
        help="fetch nothing; return every due target for the agent's Web fetch",
    )

    ingest_parser = subparsers.add_parser("ingest")
    ingest_parser.add_argument("--target-id", required=True)
    ingest_parser.add_argument("--run-id", required=True)
    ingest_parser.add_argument("--input", type=Path, required=True)
    ingest_parser.add_argument("--content-type", default="text/plain")
    ingest_parser.add_argument(
        "--source-url",
        help="checked final URL used to resolve relative links; defaults to target URL",
    )
    ingest_parser.add_argument(
        "--links",
        type=Path,
        help=(
            "UTF-8 JSON array of canonical navigation destinations from extracted text"
        ),
    )
    ingest_parser.add_argument("--link-depth", type=int, default=_DEFAULT_LINK_DEPTH)
    ingest_parser.add_argument("--max-links", type=int, default=_MAX_LINKS)
    ingest_parser.add_argument(
        "--linked-documents",
        type=Path,
        help=(
            "agent mode: JSON array of linked documents the agent fetched "
            "(use [] first); linked documents are never fetched by this process"
        ),
    )

    ingest_parser.add_argument(
        "--fidelity",
        choices=_PAGE_FIDELITIES,
        required=True,
        help=(
            "verbatim: the complete page text as published; partial: the fetch "
            "tool summarized, paraphrased, truncated, or quote-limited it; "
            "items: --input is a JSON list of the page's update entries"
        ),
    )
    ingest_parser.add_argument(
        "--max-copy-age-days",
        type=int,
        default=_DEFAULT_MAX_COPY_AGE_DAYS,
        help="items mode: an older stored copy cannot report unchanged",
    )

    failure_parser = subparsers.add_parser("record-failure")
    failure_parser.add_argument("--run-id", required=True)
    failure_parser.add_argument("--target-id", required=True)
    failure_parser.add_argument("--reason", required=True)

    close_parser = subparsers.add_parser("close-run")
    close_parser.add_argument("--run-id", required=True)

    status_parser = subparsers.add_parser("status")
    status_parser.add_argument("--target-id")

    pending_parser = subparsers.add_parser("pending")
    pending_parser.add_argument("--target-id")

    discard_parser = subparsers.add_parser("discard")
    discard_parser.add_argument("--target-id", required=True)
    discard_parser.add_argument("--section", choices=("keep", "retract"))

    finalize_parser = subparsers.add_parser("finalize")
    finalize_parser.add_argument("--archive-evidence", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the workspace-facing orchestration command."""
    args = _parser().parse_args(argv)
    if args.command in {"check", "ingest"} and args.targets is None:
        print(
            json.dumps({"error": f"--targets is required for {args.command}"}),
            file=sys.stderr,
        )
        return 2
    try:
        if args.command == "check":
            result = check(
                args.workspace,
                args.targets,
                compact=args.compact,
                link_depth=args.link_depth,
                max_links=args.max_links,
                agent_fetch=args.agent_fetch,
            )
        elif args.command == "ingest":
            result = ingest_agent_fetch(
                args.workspace,
                args.targets,
                target_id=args.target_id,
                run_id=args.run_id,
                input_path=args.input,
                content_type=args.content_type,
                source_url=args.source_url,
                links_path=args.links,
                link_depth=args.link_depth,
                max_links=args.max_links,
                linked_documents_path=args.linked_documents,
                fidelity=args.fidelity,
                max_copy_age_days=args.max_copy_age_days,
            )
        elif args.command == "record-failure":
            result = record_failure(
                args.workspace,
                run_id=args.run_id,
                target_id=args.target_id,
                reason=args.reason,
            )
        elif args.command == "close-run":
            result = close_run(args.workspace, run_id=args.run_id)
        elif args.command == "status":
            result = observation_status(args.workspace, target_id=args.target_id)
        elif args.command == "pending":
            result = pending_reviews(
                args.workspace,
                targets=args.targets,
                target_id=args.target_id,
            )
        elif args.command == "discard":
            result = discard_pending(
                args.workspace, args.target_id, section=args.section
            )
        else:
            result = finalize(
                args.workspace,
                _read_decision(),
                targets=args.targets,
                archive_evidence=args.archive_evidence,
            )
    except (monitor.MonitorError, WorkspaceError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    with _integer_text_limit():
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
