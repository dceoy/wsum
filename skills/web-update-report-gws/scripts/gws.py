"""Deterministic local helpers for the Google Drive persistence of the workspace.

The host agent performs every Google connector call. These helpers only build,
check and restore local files so that each connector transfer can be verified
byte-for-byte:

* uploads use a Drive ``create_file`` *file reference* (``sha256:<hex>:<path>``)
  so the bytes never pass through the model;
* downloads use ``download_file_content``, which saves the exact bytes to a
  local file;
* every generation is one self-contained, gzip-compressed JSON snapshot whose
  file name carries the SHA-256 of its exact bytes.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import html
import importlib.util
import io
import json
import operator
import os
import re
import shutil
import stat
import sys
import tempfile
import typing
import unicodedata
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

FIELDS = (
    "name",
    "url",
    "publisher",
    "category",
    "keywords",
    "priority",
    "enabled",
)
SNAPSHOT_FORMAT = "wsum-snap-1"
SNAPSHOT_RE = re.compile(r"^workspace-(\d{8}T\d{6}Z)-([0-9a-f]{64})\.json\.gz$")
RUN_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
MAX_FILES = 2000
MAX_ENTRY = 64 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
MAX_SNAPSHOT = 64 * 1024 * 1024
MAX_PAYLOAD = MAX_TOTAL + 64 * 1024 * 1024
CONTROL_LIMIT = 32
MAX_TARGET_CSV = 1024 * 1024
MAX_BINDING_BYTES = 4096
MAX_DRIVE_ID_LENGTH = 256
FOLDER_BINDING_ID_COUNT = 3
MAX_CONTEXT_MARKDOWN = 256 * 1024
MAX_CONTEXT_TEXT = 128 * 1024
KEEP_GENERATIONS = 3
SNAPSHOT_MTIME_PREFIX = "internal/state/snapshots/"
BASELINE_PREFIX = "internal/state/baselines/"
OBSERVATION_PREFIX = "internal/state/observations/"
MAX_MTIME_NS = 2**63


class GwsError(ValueError):
    """Reject invalid connector data or untrusted workspace text."""


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _write_atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".tmp-", delete=False
    ) as stream:
        temp = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            # This name comes from tempfile, next to the ledger the user names.
            # bearer:disable python_lang_path_traversal
            temp.unlink(missing_ok=True)
            raise
    try:
        # The destination is the ledger path the invoking user gives.
        # bearer:disable python_lang_path_traversal
        temp.replace(path)
    finally:
        # This name comes from tempfile.
        # bearer:disable python_lang_path_traversal
        temp.unlink(missing_ok=True)


def _read_regular(path: Path, limit: int, label: str) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise GwsError(f"{label} must be an existing regular file")
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise GwsError(f"{label} exceeds size limit")
    return content


def _json_bytes(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def _unique_object(pairs: list[tuple[str, typing.Any]]) -> dict[str, typing.Any]:
    result: dict[str, typing.Any] = {}
    for key, value in pairs:
        if key in result:
            raise GwsError("duplicate JSON key")
        result[key] = value
    return result


def _load_json(path: Path, limit: int, label: str) -> typing.Any:
    return json.loads(
        _read_regular(path, limit, label), object_pairs_hook=_unique_object
    )


def file_reference(path: Path) -> dict[str, str | int]:
    """Describe a local file as a Drive ``create_file`` file reference."""
    content = _read_regular(path, MAX_SNAPSHOT, "upload source")
    digest = _digest(content)
    return {
        "base64Content": f"sha256:{digest}:{path.resolve().as_posix()}",
        "sha256": digest,
        "size": len(content),
    }


def verify_download(
    downloaded: Path,
    *,
    sha256: str | None = None,
    size: int | None = None,
    expected: Path | None = None,
) -> dict[str, str | int | bool]:
    """Compare a connector download with independent size/SHA-256 expectations."""
    if expected is not None:
        if sha256 is not None or size is not None:
            raise GwsError("use either --expected or --sha256/--size")
        reference = _read_regular(expected, MAX_SNAPSHOT, "expected file")
        sha256, size = _digest(reference), len(reference)
    if sha256 is None or not SHA_RE.fullmatch(sha256):
        raise GwsError("an independent lowercase SHA-256 is required")
    if size is not None and (size < 0 or size > MAX_SNAPSHOT):
        raise GwsError("invalid expected byte size")
    content = _read_regular(downloaded, MAX_SNAPSHOT, "downloaded file")
    if size is not None and len(content) != size:
        raise GwsError("downloaded size mismatch")
    if _digest(content) != sha256:
        raise GwsError("downloaded SHA-256 mismatch")
    return {"verified": True, "sha256": sha256, "size": len(content)}


_DOC_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_DOC_AUTOLINK_RE = re.compile(r"<(https?://[^>\s]+)>")
_DOC_SELF_LINK_RE = re.compile(r"\[([^\]\s]+)\]\(\1\)")
_DOC_FENCE_RE = re.compile(r"^[ \t]*(?:```|~~~).*$", re.MULTILINE)
_DOC_TAG_RE = re.compile(r"</?[A-Za-z][^<>]*>")
_DOC_LIST_MARKER_RE = re.compile(r"^[ \t]*\d+[.)][ \t]+", re.MULTILINE)
_DOC_QUOTE_RE = re.compile(r"^[ \t]*(?:>[ \t]?)+", re.MULTILINE)
# Words keep a directly attached sign (``-5``, ``+5``, ``\u22125``, ``\u00b15``), a
# sign before a currency amount (``-$5``, ``-\u20ac\u00a05``, ``-\uffe55``) is
# its own token, and every currency symbol (Unicode category ``Sc``, including
# fullwidth forms) as well as percent and comparison symbols are tokens, so a
# reversed sign, changed currency or operator changes the comparison instead
# of disappearing with the punctuation.
_DOC_CURRENCY = re.escape(
    "".join(
        character
        for character in map(chr, range(0x20000))
        if unicodedata.category(character) == "Sc"
    )
)
_DOC_SIGNS = "+\\-\u2212\u00b1\uff0b\uff0d\ufe62\ufe63"
_DOC_SYMBOLS = "%\uff05\ufe6a\u2030\u2031<>=\u2264\u2265\u2260\uff1c\uff1d\uff1e"
_DOC_TOKEN_RE = re.compile(
    rf"(?:[{_DOC_SIGNS}](?=\d))?[^\W_]+"
    rf"|[{_DOC_SIGNS}](?=[{_DOC_CURRENCY}]\s*\d)"
    rf"|[{_DOC_CURRENCY}{_DOC_SYMBOLS}]"
)
COVERAGE_START = "<!-- wsum:coverage:start -->"


def _doc_tokens(content: bytes, label: str) -> list[str]:
    """Tokenize Markdown into the readable words a Google Doc export keeps.

    The Docs Markdown import/export round trip drops HTML comments and fence
    info strings, rewrites autolinks as ``[url](url)``, adds backslash
    escapes, trailing spaces and table-delimiter colons, drops blank lines,
    renumbers ordered lists, decodes HTML entities, and replaces inline HTML
    tags. Those rewrites are normalized identically on both sides, and
    blockquote markers are dropped. Number signs and comparison symbols are
    kept, so a reversed meaning such as ``-5%`` versus ``+5%`` fails; any
    other difference in the ordered token sequence fails closed.

    Returns:
        The ordered word and number tokens of the readable text.

    Raises:
        GwsError: If the content is not UTF-8 or has no readable text.
    """
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise GwsError(f"{label} is not UTF-8") from exc
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\\", "")
    text = _DOC_COMMENT_RE.sub("", text)
    text = _DOC_FENCE_RE.sub("", text)
    text = _DOC_AUTOLINK_RE.sub(r"\1", text)
    text = _DOC_SELF_LINK_RE.sub(r"\1", text)
    text = html.unescape(_DOC_TAG_RE.sub(" ", text))
    text = _DOC_LIST_MARKER_RE.sub("", _DOC_QUOTE_RE.sub("", text))
    tokens = _DOC_TOKEN_RE.findall(text)
    if not tokens:
        raise GwsError(f"{label} has no readable text")
    return tokens


def verify_doc(exported: Path, expected: Path) -> dict[str, str | int | bool]:
    """Compare a Google Doc Markdown export with its canonical report.

    Returns:
        The verified token count and the SHA-256 of the canonical tokens.

    Raises:
        GwsError: If the readable text differs or either file is invalid.
    """
    canonical = _doc_tokens(
        _read_regular(expected, MAX_SNAPSHOT, "canonical report"), "canonical report"
    )
    actual = _doc_tokens(
        _read_regular(exported, MAX_SNAPSHOT, "exported Doc"), "exported Doc"
    )
    if actual != canonical:
        index = next(
            (
                position
                for position, pair in enumerate(zip(actual, canonical, strict=False))
                if pair[0] != pair[1]
            ),
            min(len(actual), len(canonical)),
        )
        raise GwsError(
            f"exported Doc text differs from canonical report at token {index}"
        )
    return {
        "verified": True,
        "tokens": len(canonical),
        "text_sha256": _digest("\n".join(canonical).encode("utf-8")),
    }


def prior_report(downloaded: Path, expected: Path) -> dict[str, bool]:
    """Tell whether a Drive Markdown copy is this report before its coverage.

    Earlier versions could upload a report before ``close-run`` appended the
    managed coverage section. Such a copy is byte for byte the canonical
    report up to that section, exactly as it was rendered then (ending in one
    newline), so delivery may replace it instead of stopping forever. Any
    other difference, however small, is not a match.
    """
    report = _read_regular(expected, MAX_SNAPSHOT, "canonical report")
    copy = _read_regular(downloaded, MAX_SNAPSHOT, "Drive copy")
    start = report.find(COVERAGE_START.encode())
    prior = report[:start].rstrip() if start >= 0 else b""
    return {"prior_version": bool(prior) and copy == prior + b"\n"}


def _timestamp(value: str) -> datetime:
    try:
        result = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError as exc:
        raise GwsError(f"invalid generation: {value}") from exc
    if result.strftime("%Y%m%dT%H%M%SZ") != value:
        raise GwsError(f"invalid generation: {value}")
    return result


def _name_parts(name: str) -> tuple[str, str]:
    match = SNAPSHOT_RE.fullmatch(name)
    if match is None:
        raise GwsError(f"unexpected file in workspaces folder: {name!r}")
    _timestamp(match.group(1))
    return match.group(1), match.group(2)


def _snapshot_record(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        raise GwsError("snapshot must contain name and id strings")
    record = typing.cast("dict[str, object]", value)
    if set(record) != {"name", "id"} or any(
        not isinstance(item, str) for item in record.values()
    ):
        raise GwsError("snapshot must contain name and id strings")
    result = typing.cast("dict[str, str]", record)
    if not DRIVE_ID_RE.fullmatch(result["id"]):
        raise GwsError("invalid Drive file ID")
    _name_parts(result["name"])
    return result


def snapshots(listing: object) -> dict[str, typing.Any]:
    """Validate a complete workspaces-folder listing; plan newest and retention."""
    if not isinstance(listing, list):
        raise GwsError("listing must be an array of name/id records")
    records = [
        _snapshot_record(value) for value in typing.cast("list[object]", listing)
    ]
    names = [record["name"] for record in records]
    ids = [record["id"] for record in records]
    if len(set(names)) != len(names) or len(set(ids)) != len(ids):
        raise GwsError("duplicate snapshot name or Drive ID")
    generations = [_name_parts(name)[0] for name in names]
    if len(set(generations)) != len(generations):
        raise GwsError("duplicate snapshot generation")
    ordered = sorted(records, key=operator.itemgetter("name"), reverse=True)
    active = ordered[0] if ordered else None
    return {
        "active": active,
        "generation": _name_parts(active["name"])[0] if active else None,
        "sha256": _name_parts(active["name"])[1] if active else None,
        "retain": [record["id"] for record in ordered[:KEEP_GENERATIONS]],
        "trash": [record["id"] for record in ordered[KEEP_GENERATIONS:]],
    }


def next_generation(listing: object, now: datetime, expected: object) -> str:
    """Reject a changed active Drive snapshot before deriving a monotonic time."""
    plan = snapshots(listing)
    wanted = _snapshot_record(expected) if expected is not None else None
    if plan["active"] != wanted:
        raise GwsError("active snapshot changed since restore or last commit")
    result = now.astimezone(UTC).replace(microsecond=0)
    if plan["generation"] is not None:
        result = max(result, _timestamp(plan["generation"]) + timedelta(seconds=1))
    return result.strftime("%Y%m%dT%H%M%SZ")


def _text_bytes(path: Path, limit: int = MAX_ENTRY) -> bytes:
    content = _read_regular(path, limit, "workspace file")
    _check_text(content)
    return content


def _check_text(content: bytes) -> None:
    text = content.decode("utf-8")
    if any(ord(char) < CONTROL_LIMIT and char not in "\t\r\n" for char in text):
        raise GwsError("unsupported binary/control content")


def _safe_path(name: str) -> bool:
    parts = name.split("/")
    return (
        len(parts) > 1
        and parts[0] in {"internal", "output"}
        and all(part not in {"", ".", ".."} for part in parts)
        and "\\" not in name
        and not any(ord(char) < CONTROL_LIMIT for char in name)
    )


def _workspace_files(workspace: Path) -> list[tuple[str, Path]]:
    files: list[tuple[str, Path]] = []
    for root in ("output", "internal"):
        folder = workspace / root
        if not folder.is_dir() or folder.is_symlink():
            raise GwsError(f"workspace root must be a real directory: {root}")
        for path in folder.rglob("*"):
            if path.name.startswith(".tmp-") or (
                path.name.endswith(".tmp") and path.name.startswith(".")
            ):
                continue
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                continue
            if not stat.S_ISREG(mode):
                raise GwsError(f"non-regular workspace entry: {path}")
            files.append((path.relative_to(workspace).as_posix(), path))
    files.sort()
    if len(files) > MAX_FILES:
        raise GwsError("too many workspace files")
    return files


def _require_baseline_snapshots(texts: dict[str, str]) -> None:
    """Refuse state whose accepted baselines lost their snapshot files.

    A baseline record, or an observation digest of a promoted (or promoting)
    baseline, proves the target had a snapshot. Without it the core would
    have to start a new first baseline, so such state is never packed or
    restored as a verified generation.
    """
    targets: set[str] = set()
    for path, text in texts.items():
        if path.startswith(BASELINE_PREFIX) and path.endswith(".json"):
            targets.add(path[len(BASELINE_PREFIX) : -len(".json")])
        elif path.startswith(OBSERVATION_PREFIX) and path.endswith(".json"):
            try:
                record: typing.Any = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and any(
                typing.cast("dict[str, typing.Any]", record).get(field) is not None
                for field in ("baseline_sha256", "pending_baseline_sha256")
            ):
                targets.add(path[len(OBSERVATION_PREFIX) : -len(".json")])
    missing = sorted(
        target
        for target in targets
        if f"{SNAPSHOT_MTIME_PREFIX}{target}.txt" not in texts
    )
    if missing:
        raise GwsError(
            "accepted baseline snapshot is missing for "
            f"{', '.join(missing)}; recover it instead of creating a new "
            "first baseline"
        )


def _payload(workspace: Path, generation: str) -> dict[str, typing.Any]:
    _timestamp(generation)
    files: list[dict[str, typing.Any]] = []
    total = 0
    for name, path in _workspace_files(workspace):
        if not _safe_path(name):
            raise GwsError("unsafe workspace path")
        content = _text_bytes(path)
        total += len(content)
        if total > MAX_TOTAL:
            raise GwsError("workspace exceeds size limit")
        item: dict[str, typing.Any] = {
            "path": name,
            "size": len(content),
            "sha256": _digest(content),
            "text": content.decode("utf-8"),
        }
        if name.startswith(SNAPSHOT_MTIME_PREFIX):
            item["mtime_ns"] = path.stat().st_mtime_ns
        files.append(item)
    _require_baseline_snapshots({item["path"]: item["text"] for item in files})
    return {"format": SNAPSHOT_FORMAT, "generation": generation, "files": files}


def _compress(payload: dict[str, typing.Any]) -> bytes:
    buffer = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as stream:
        stream.write(_json_bytes(payload))
    return buffer.getvalue()


def pack(workspace: Path, generation: str, out_dir: Path) -> dict[str, typing.Any]:
    """Write one immutable snapshot named after its generation and SHA-256."""
    content = _compress(_payload(workspace, generation))
    if len(content) > MAX_SNAPSHOT:
        raise GwsError("compressed snapshot exceeds size limit")
    digest = _digest(content)
    name = f"workspace-{generation}-{digest}.json.gz"
    path = out_dir / name
    if path.exists() or path.is_symlink():
        raise GwsError("refusing to overwrite a staged snapshot")
    out_dir.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    return {
        "name": name,
        "path": str(path.resolve()),
        "generation": generation,
        **file_reference(path),
    }


def _decode_snapshot(path: Path, name: str) -> dict[str, typing.Any]:
    generation, digest = _name_parts(name)
    content = _read_regular(path, MAX_SNAPSHOT, "snapshot")
    if _digest(content) != digest:
        raise GwsError("snapshot SHA-256 does not match its file name")
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(content)) as stream:
            raw = stream.read(MAX_PAYLOAD + 1)
    except (OSError, EOFError, zlib.error) as exc:
        raise GwsError("corrupt snapshot compression") from exc
    if len(raw) > MAX_PAYLOAD:
        raise GwsError("snapshot payload exceeds size limit")
    try:
        state: typing.Any = json.loads(raw, object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GwsError("invalid snapshot JSON") from exc
    if (
        not isinstance(state, dict)
        or set(typing.cast("dict[str, typing.Any]", state))
        != {"format", "generation", "files"}
        or state["format"] != SNAPSHOT_FORMAT
        or state["generation"] != generation
        or not isinstance(state["files"], list)
    ):
        raise GwsError("invalid snapshot schema or generation")
    state = typing.cast("dict[str, typing.Any]", state)
    files = typing.cast("list[typing.Any]", state["files"])
    if len(files) > MAX_FILES:
        raise GwsError("too many workspace files")
    seen: set[str] = set()
    total = 0
    for raw_item in files:
        _check_item(raw_item, seen)
        item = typing.cast("dict[str, typing.Any]", raw_item)
        total += item["size"]
        if total > MAX_TOTAL:
            raise GwsError("workspace exceeds size limit")
    _require_baseline_snapshots({
        item["path"]: item["text"]
        for item in typing.cast("list[dict[str, typing.Any]]", files)
    })
    return state


def _check_item(raw_item: object, seen: set[str]) -> None:
    if not isinstance(raw_item, dict):
        raise GwsError("invalid snapshot file entry")
    item = typing.cast("dict[str, typing.Any]", raw_item)
    keys = {"path", "size", "sha256", "text"}
    path = item.get("path")
    if not isinstance(path, str) or not _safe_path(path):
        raise GwsError("unsafe snapshot path")
    if path.startswith(SNAPSHOT_MTIME_PREFIX):
        keys.add("mtime_ns")
    if set(item) != keys:
        raise GwsError(f"invalid snapshot file entry: {path}")
    stamp = item.get("mtime_ns", 0)
    if (
        not isinstance(stamp, int)
        or isinstance(stamp, bool)
        or not 0 <= stamp < MAX_MTIME_NS
    ):
        raise GwsError(f"invalid snapshot mtime: {path}")
    prefixes = {
        "/".join(path.split("/")[:end]) for end in range(1, path.count("/") + 1)
    }
    if (
        path in seen
        or prefixes & seen
        or any(other.startswith(f"{path}/") for other in seen)
    ):
        raise GwsError(f"conflicting snapshot path: {path}")
    seen.add(path)
    if not isinstance(item["text"], str):
        raise GwsError(f"invalid snapshot text: {path}")
    content = item["text"].encode("utf-8")
    _check_text(content)
    if item["size"] != len(content) or item["sha256"] != _digest(content):
        raise GwsError(f"snapshot file digest mismatch: {path}")


def restore(snapshot: Path, name: str, workspace: Path) -> dict[str, typing.Any]:
    """Restore a verified snapshot download into a new local workspace."""
    state = _decode_snapshot(snapshot, name)
    if workspace.exists() or workspace.is_symlink():
        raise GwsError("restore destination must not exist")
    workspace.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(dir=workspace.parent, prefix=".tmp-restore-"))
    try:
        for root in ("output", "internal"):
            # Fixed names inside a fresh mkdtemp folder.
            # bearer:disable python_lang_path_traversal
            (stage / root).mkdir()
        for item in state["files"]:
            path = stage / item["path"]
            # _check_item and _safe_path already rejected paths that leave the workspace.
            # bearer:disable python_lang_path_traversal
            path.parent.mkdir(parents=True, exist_ok=True)
            # bearer:disable python_lang_path_traversal
            path.write_bytes(item["text"].encode("utf-8"))
            if "mtime_ns" in item:
                stamp = item["mtime_ns"]
                os.utime(path, ns=(stamp, stamp))
                if path.stat().st_mtime_ns != stamp:
                    raise GwsError("restored snapshot mtime precision mismatch")
        if workspace.exists() or workspace.is_symlink():
            raise GwsError("restore destination already exists")
        # The invoking user names the workspace, which must not exist yet.
        # bearer:disable python_lang_path_traversal
        stage.rename(workspace)
    finally:
        if stage.exists():
            # Only the mkdtemp folder made above is removed.
            # bearer:disable python_lang_path_traversal
            shutil.rmtree(stage)
    return {
        "generation": state["generation"],
        "file_count": len(state["files"]),
        "sha256": _name_parts(name)[1],
    }


def workspace_changed(workspace: Path, committed: Path, name: str) -> bool:
    """Compare the workspace with the last verified committed snapshot."""
    state = _decode_snapshot(committed, name)
    current = _payload(workspace, state["generation"])
    return _json_bytes(current) != _json_bytes(state)


def _sheet_rows(raw: object) -> list[list[typing.Any]]:
    rows_value: typing.Any = (
        typing.cast("dict[str, typing.Any]", raw).get("values")
        if isinstance(raw, dict)
        else raw
    )
    if not isinstance(rows_value, list) or not rows_value:
        raise GwsError("Sheet input must be a non-empty array of value arrays")
    raw_rows = typing.cast("list[typing.Any]", rows_value)
    if any(not isinstance(row, list) for row in raw_rows):
        raise GwsError("Sheet input must be a non-empty array of value arrays")
    rows = typing.cast("list[list[typing.Any]]", raw_rows)
    if any(not isinstance(v, (str, int, float, bool)) for row in rows for v in row):
        raise GwsError("Sheet cells must be scalar values")
    return rows


def _sheet_csv_rows(path: Path) -> list[list[typing.Any]]:
    content = _read_regular(path, MAX_TARGET_CSV, "Sheet CSV export")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise GwsError("Sheet CSV export must be UTF-8") from exc
    rows = list(csv.reader(io.StringIO(text, newline="")))
    if not rows:
        raise GwsError("Sheet input must be a non-empty array of value arrays")
    return typing.cast("list[list[typing.Any]]", rows)


def _sheet_projection(
    rows: list[list[typing.Any]],
) -> dict[str, int]:
    names = [str(value).strip() for value in rows[0]]
    if any(names.count(name) > 1 for name in FIELDS if name in names):
        raise GwsError("duplicate selected Sheet header")
    if not all(name in names for name in ("name", "url")):
        raise GwsError("Sheet must contain name and url headers")
    index = {name: names.index(name) for name in FIELDS if name in names}
    for row_number, row in enumerate(rows[1:], start=2):
        if len(row) > len(names) and any(
            str(cell).strip() for cell in row[len(names) :]
        ):
            raise GwsError(f"Sheet row {row_number} has cells beyond the header")
    return index


def _cell(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _write_projection(
    path: Path, rows: list[list[typing.Any]], index: dict[str, int]
) -> None:
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(FIELDS)
        for row in rows[1:]:
            if not any(str(cell).strip() for cell in row):
                continue
            writer.writerow([
                _cell(row[index[name]])
                if name in index and index[name] < len(row)
                else ""
                for name in FIELDS
            ])
        output.flush()
        os.fsync(output.fileno())


def _load_core_targets(temp: Path, core_skill: Path) -> list[object]:
    scripts = core_skill / "scripts"
    core_path = scripts / "workspace.py"
    if not core_path.is_file():
        raise GwsError(f"core skill not installed at {core_skill}")
    core_path_id = hashlib.sha256(str(core_path.resolve()).encode()).hexdigest()[:16]
    module_name = f"_wsum_core_workspace_{core_path_id}_{id(temp)}"
    spec = importlib.util.spec_from_file_location(module_name, core_path)
    loader = spec.loader if spec is not None else None
    if spec is None or loader is None:
        raise GwsError(f"cannot load core skill at {core_path}")
    core = importlib.util.module_from_spec(spec)
    try:
        sys.path.insert(0, str(scripts))
        sys.modules[module_name] = core
        loader.exec_module(core)
        return typing.cast("list[object]", core.load_targets(temp))
    finally:
        sys.modules.pop(module_name, None)
        sys.path.remove(str(scripts))


def project_rows(
    rows: list[list[typing.Any]], destination: Path, core_skill: Path
) -> int:
    """Atomically project Spreadsheet rows only after core CSV validation."""
    index = _sheet_projection(rows)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=destination.parent, prefix=".tmp-", delete=False
    ) as stream:
        temp = Path(stream.name)
    try:
        _write_projection(temp, rows, index)
        targets = _load_core_targets(temp, core_skill)
        # The invoking user names the targets file.
        # bearer:disable python_lang_path_traversal
        temp.replace(destination)
        return len(targets)
    finally:
        # This name comes from tempfile.
        # bearer:disable python_lang_path_traversal
        temp.unlink(missing_ok=True)


def project(sheet: Path, destination: Path, core_skill: Path) -> int:
    """Project a Sheets ``get_values`` JSON response."""
    raw: typing.Any = json.loads(sheet.read_text(encoding="utf-8"))
    return project_rows(_sheet_rows(raw), destination, core_skill)


def _trimmed_rows(rows: list[list[typing.Any]]) -> list[list[str]]:
    """Drop the trailing empty cells and rows that Sheets values omit."""
    trimmed: list[list[str]] = []
    for row in rows:
        cells = list(row)
        while cells and not cells[-1]:
            cells.pop()
        trimmed.append(cells)
    while trimmed and not trimmed[-1]:
        trimmed.pop()
    return trimmed


def _check_sheet_export(rows: list[list[typing.Any]], values: Path) -> None:
    """Require a CSV export to match an independent Sheets values read.

    The Drive export of a native Sheet has no byte size or digest to check
    against, so a truncated export would otherwise look like a valid shorter
    table. Both channels return formatted cell strings for the same worksheet;
    any difference beyond omitted trailing empty cells and rows fails closed.

    Raises:
        GwsError: If the values are malformed or differ from the export.
    """
    reference = _sheet_rows(_load_json(values, MAX_TARGET_CSV * 4, "Sheet values"))
    if any(not isinstance(cell, str) for row in reference for cell in row):
        raise GwsError("Sheet values must be formatted strings")
    expected = _trimmed_rows(reference)
    actual = _trimmed_rows(rows)
    if actual != expected:
        index = next(
            (
                position
                for position, pair in enumerate(zip(actual, expected, strict=False))
                if pair[0] != pair[1]
            ),
            min(len(actual), len(expected)),
        )
        raise GwsError(
            f"Sheet CSV export does not match Sheets values at row {index + 1}"
        )


def project_sheet_csv(
    source: Path, destination: Path, core_skill: Path, *, values: Path
) -> int:
    """Project a Drive ``text/csv`` export of a Spreadsheet's first worksheet.

    Returns:
        The number of projected target groups.
    """
    rows = _sheet_csv_rows(source)
    _check_sheet_export(rows, values)
    return project_rows(rows, destination, core_skill)


def project_csv(
    source: Path,
    destination: Path,
    core_skill: Path,
    *,
    drive_size: int | None = None,
) -> int:
    """Validate local or Drive CSV bytes before atomically replacing targets."""
    if drive_size is not None and (
        isinstance(drive_size, bool) or drive_size <= 0 or drive_size > MAX_TARGET_CSV
    ):
        raise GwsError("invalid Drive CSV size metadata")
    if source.is_symlink() or not source.is_file():
        raise GwsError("CSV input must be an existing regular file")
    with source.open("rb") as stream:
        content = stream.read(MAX_TARGET_CSV + 1)
    if len(content) > MAX_TARGET_CSV:
        raise GwsError("CSV input exceeds 1 MiB")
    if drive_size is not None and len(content) != drive_size:
        raise GwsError("Drive CSV download size mismatch")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=destination.parent, prefix=".tmp-", delete=False
    ) as stream:
        temp = Path(stream.name)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        targets = _load_core_targets(temp, core_skill)
        # The invoking user names the targets file.
        # bearer:disable python_lang_path_traversal
        temp.replace(destination)
        return len(targets)
    finally:
        # This name comes from tempfile.
        # bearer:disable python_lang_path_traversal
        temp.unlink(missing_ok=True)


def context(
    source: Path, output: Path, kind: str, *, drive_size: int | None = None
) -> dict[str, typing.Any]:
    """Validate one downloaded context source and write normalized LF UTF-8 text."""
    if kind not in {"doc", "markdown"}:
        raise GwsError("context kind must be doc or markdown")
    if output.exists() or output.is_symlink():
        raise GwsError("context output must not exist")
    limit = MAX_CONTEXT_MARKDOWN + 3 if kind == "markdown" else MAX_SNAPSHOT
    content = _read_regular(source, limit, "context source")
    if kind == "markdown":
        if drive_size is None:
            raise GwsError("Markdown context requires Drive size metadata")
        if len(content) != drive_size:
            raise GwsError("Markdown context download size mismatch")
        body = content.removeprefix(b"\xef\xbb\xbf")
        if len(body) > MAX_CONTEXT_MARKDOWN:
            raise GwsError("Markdown context exceeds 256 KiB")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise GwsError("context must be UTF-8") from exc
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        raise GwsError("context is empty")
    normalized = text.encode("utf-8")
    if len(normalized) > MAX_CONTEXT_TEXT:
        raise GwsError("normalized context exceeds 128 KiB")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as stream:
        stream.write(normalized)
    return {"path": str(output), "size": len(normalized), "sha256": _digest(normalized)}


def folder_binding(
    parent_id: str, workspaces_id: str, reports_id: str
) -> dict[str, object]:
    """Create a strict immutable binding to the three Drive folder IDs."""
    ids = (parent_id, workspaces_id, reports_id)
    if (
        any(
            not value
            or len(value) > MAX_DRIVE_ID_LENGTH
            or any(char.isspace() for char in value)
            for value in ids
        )
        or len(set(ids)) != FOLDER_BINDING_ID_COUNT
    ):
        raise GwsError("invalid or duplicate Drive folder IDs")
    return {
        "version": 1,
        "parent_id": parent_id,
        "workspaces_id": workspaces_id,
        "reports_id": reports_id,
    }


def binding_file(
    path: Path,
    parent_id: str,
    workspaces_id: str,
    reports_id: str,
    *,
    create: bool,
) -> dict[str, object]:
    """Create once, or verify an exact immutable parent-folder binding."""
    expected = folder_binding(parent_id, workspaces_id, reports_id)
    content = json.dumps(expected, sort_keys=True, separators=(",", ":")).encode()
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    else:
        if path.is_symlink() or not path.is_file():
            raise GwsError("folder binding must be a regular file")
        if path.stat().st_size > MAX_BINDING_BYTES:
            raise GwsError("folder binding exceeds size limit")
        actual: typing.Any = json.loads(path.read_bytes())
        if actual != expected or not isinstance(actual, dict):
            raise GwsError("Drive folder binding IDs or schema changed")
        content = path.read_bytes()
    return {"size": len(content), "sha256": _digest(content), "binding": expected}


def _read_ledger(path: Path, reports_dir: Path) -> dict[str, typing.Any]:
    value: typing.Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise GwsError("invalid delivery ledger")
    value = typing.cast("dict[str, typing.Any]", value)
    if (
        set(value) != {"version", "reports"}
        or value["version"] != 1
        or not isinstance(value["reports"], dict)
    ):
        raise GwsError("invalid delivery ledger")
    reports = typing.cast("dict[str, typing.Any]", value["reports"])
    if any(
        not RUN_ID_RE.fullmatch(run_id)
        or not isinstance(digest, str)
        or not SHA_RE.fullmatch(digest)
        for run_id, digest in reports.items()
    ):
        raise GwsError("invalid delivery ledger")
    for run_id, raw_digest in reports.items():
        expected_digest = typing.cast("str", raw_digest)
        report = reports_dir / f"{run_id}.md"
        if report.is_symlink() or not report.is_file():
            raise GwsError(f"delivery ledger references missing report: {run_id}")
        if _digest(report.read_bytes()) != expected_digest:
            raise GwsError(f"delivered canonical report changed: {run_id}")
    return value


def ledger(path: Path, report: Path, record: bool) -> dict[str, typing.Any]:
    """Check, and optionally record, verified delivery of one canonical report."""
    run_id = report.stem
    if not RUN_ID_RE.fullmatch(run_id) or report.suffix != ".md":
        raise GwsError("invalid report filename")
    value = _read_ledger(path, report.parent)
    if report.is_symlink() or not report.is_file():
        raise GwsError("canonical report must be a regular file")
    digest = _digest(report.read_bytes())
    existing = value["reports"].get(run_id)
    if existing is not None and existing != digest:
        raise GwsError("delivered canonical report changed")
    if record and existing is None:
        value["reports"][run_id] = digest
        _write_atomic(
            path, json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        )
    return {
        "run_id": run_id,
        "sha256": digest,
        "delivered": record or existing == digest,
        "drive_name": f"Web Update Report — {run_id}.md",
        "doc_name": f"Web Update Report — {run_id}",
        **({} if record or existing == digest else file_reference(report)),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("file-ref")
    p.add_argument("--file", type=Path, required=True)
    p = commands.add_parser("verify-download")
    p.add_argument("--file", type=Path, required=True)
    p.add_argument("--sha256")
    p.add_argument("--size", type=int)
    p.add_argument("--expected", type=Path)
    p = commands.add_parser("prior-report")
    p.add_argument("--file", type=Path, required=True)
    p.add_argument("--expected", type=Path, required=True)
    p = commands.add_parser("verify-doc")
    p.add_argument("--file", type=Path, required=True)
    p.add_argument("--expected", type=Path, required=True)
    p = commands.add_parser("project")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--sheet-json", type=Path)
    source.add_argument("--sheet-csv", type=Path)
    p.add_argument("--sheet-values", type=Path)
    source.add_argument("--csv", type=Path)
    source.add_argument("--drive-csv", type=Path)
    p.add_argument("--drive-size", type=int)
    p.add_argument("--targets", type=Path, required=True)
    p.add_argument(
        "--core-skill-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="skill root bundling scripts/workspace.py (default: this skill)",
    )
    p = commands.add_parser("context")
    p.add_argument("--file", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--kind", choices=("doc", "markdown"), required=True)
    p.add_argument("--drive-size", type=int)
    p = commands.add_parser("folder-binding")
    p.add_argument("--file", type=Path, required=True)
    p.add_argument("--parent-id", required=True)
    p.add_argument("--workspaces-id", required=True)
    p.add_argument("--reports-id", required=True)
    p.add_argument("--create", action="store_true")
    p = commands.add_parser("snapshots")
    p.add_argument("--listing", type=Path, required=True)
    p = commands.add_parser("next-generation")
    p.add_argument("--listing", type=Path, required=True)
    p.add_argument("--expected", type=Path, required=True)
    p.add_argument("--workspace", type=Path)
    p.add_argument("--committed", type=Path)
    p = commands.add_parser("pack")
    p.add_argument("--workspace", type=Path, required=True)
    p.add_argument("--generation", required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    p = commands.add_parser("restore")
    p.add_argument("--snapshot", type=Path, required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--workspace", type=Path, required=True)
    p = commands.add_parser("ledger-validate")
    p.add_argument("--ledger", type=Path, required=True)
    p.add_argument("--reports-dir", type=Path, required=True)
    p = commands.add_parser("ledger")
    p.add_argument("--ledger", type=Path, required=True)
    p.add_argument("--report", type=Path, required=True)
    p.add_argument("--record", action="store_true")
    return parser


def _project_command(args: argparse.Namespace) -> dict[str, int]:
    if args.drive_csv is None and args.drive_size is not None:
        raise GwsError("Drive CSV metadata requires --drive-csv")
    if args.drive_csv is not None and args.drive_size is None:
        raise GwsError("Drive CSV requires --drive-size")
    if (args.sheet_csv is None) != (args.sheet_values is None):
        raise GwsError("--sheet-csv and --sheet-values must be used together")
    if args.sheet_json is not None:
        count = project(args.sheet_json, args.targets, args.core_skill_dir)
    elif args.sheet_csv is not None:
        count = project_sheet_csv(
            args.sheet_csv,
            args.targets,
            args.core_skill_dir,
            values=args.sheet_values,
        )
    else:
        count = project_csv(
            args.drive_csv if args.drive_csv is not None else args.csv,
            args.targets,
            args.core_skill_dir,
            drive_size=args.drive_size,
        )
    return {"target_groups": count}


def _next_generation_command(args: argparse.Namespace) -> dict[str, typing.Any]:
    listing = _load_json(args.listing, MAX_SNAPSHOT, "listing")
    expected = _load_json(args.expected, MAX_BINDING_BYTES, "expected snapshot")
    generation = next_generation(listing, datetime.now(UTC), expected)
    info: dict[str, typing.Any] = {"generation": generation}
    if args.workspace is None:
        if args.committed is not None:
            raise GwsError("--committed requires --workspace")
        return info
    if expected is None:
        if args.committed is not None:
            raise GwsError("--committed requires an expected snapshot")
        info["changed"] = True
        return info
    if args.committed is None:
        raise GwsError("--workspace with an expected snapshot requires --committed")
    info["changed"] = workspace_changed(
        args.workspace, args.committed, _snapshot_record(expected)["name"]
    )
    return info


_HANDLERS: dict[str, typing.Callable[[argparse.Namespace], object]] = {
    "file-ref": lambda args: file_reference(args.file),
    "verify-download": lambda args: verify_download(
        args.file, sha256=args.sha256, size=args.size, expected=args.expected
    ),
    "verify-doc": lambda args: verify_doc(args.file, args.expected),
    "prior-report": lambda args: prior_report(args.file, args.expected),
    "project": _project_command,
    "context": lambda args: context(
        args.file, args.output, args.kind, drive_size=args.drive_size
    ),
    "folder-binding": lambda args: binding_file(
        args.file,
        args.parent_id,
        args.workspaces_id,
        args.reports_id,
        create=args.create,
    ),
    "snapshots": lambda args: snapshots(
        _load_json(args.listing, MAX_SNAPSHOT, "listing")
    ),
    "next-generation": _next_generation_command,
    "pack": lambda args: pack(args.workspace, args.generation, args.out_dir),
    "restore": lambda args: restore(args.snapshot, args.name, args.workspace),
    "ledger-validate": lambda args: {
        "valid": True,
        "report_count": len(_read_ledger(args.ledger, args.reports_dir)["reports"]),
    },
    "ledger": lambda args: ledger(args.ledger, args.report, args.record),
}


def main() -> None:
    """Run one helper command and print its JSON result."""
    parser = _parser()
    args = parser.parse_args()
    try:
        result = _HANDLERS[args.command](args)
        print(json.dumps(result, sort_keys=True, ensure_ascii=False))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        ImportError,
    ) as exc:
        parser.exit(1, f"gws: {exc}\n")


if __name__ == "__main__":
    main()
