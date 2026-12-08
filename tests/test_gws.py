"""Workspace-GWS deterministic boundary regression tests."""

# These tests intentionally exercise a private helper's observable behavior.
# pyright: reportPrivateUsage=false

import gzip
import hashlib
import io
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import gws
import pytest
import workspace

GENERATION = "20261009T000000Z"


def _workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    (ws / "output/report").mkdir(parents=True)
    (ws / "internal/state/snapshots").mkdir(parents=True)
    (ws / "internal/gws").mkdir()
    (ws / "internal/gws/delivery.json").write_text('{"version":1,"reports":{}}')
    (ws / "output/report/demo.md").write_bytes("é\r\n報告\tno final newline".encode())
    (ws / "internal/state/snapshots/page.txt").write_bytes(b"\xef\xbb\xbfbaseline\n")
    return ws


def _gzip(payload: object) -> bytes:
    buffer = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as stream:
        stream.write(json.dumps(payload).encode())
    return buffer.getvalue()


def _named(
    tmp_path: Path, content: bytes, generation: str = GENERATION
) -> tuple[Path, str]:
    name = f"workspace-{generation}-{hashlib.sha256(content).hexdigest()}.json.gz"
    path = tmp_path / "download" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path, name


def _item(path: str, text: str = "x", **extra: object) -> dict[str, object]:
    raw = text.encode()
    return {
        "path": path,
        "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "text": text,
        **extra,
    }


def _state(
    files: list[dict[str, object]], generation: str = GENERATION
) -> dict[str, object]:
    return {"format": gws.SNAPSHOT_FORMAT, "generation": generation, "files": files}


def test_pack_is_deterministic_and_named_by_digest(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    first = gws.pack(ws, GENERATION, tmp_path / "a")
    second = gws.pack(ws, GENERATION, tmp_path / "b")
    content = Path(first["path"]).read_bytes()
    assert content == Path(second["path"]).read_bytes()
    assert first["name"] == f"workspace-{GENERATION}-{first['sha256']}.json.gz"
    assert first["sha256"] == hashlib.sha256(content).hexdigest()
    assert first["base64Content"] == f"sha256:{first['sha256']}:{first['path']}"
    with pytest.raises(gws.GwsError, match="overwrite"):
        gws.pack(ws, GENERATION, tmp_path / "a")


def test_pack_restore_roundtrip_is_byte_exact(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    page = ws / "internal/state/snapshots/page.txt"
    os.utime(page, ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))
    packed = gws.pack(ws, GENERATION, tmp_path / "stage")
    restored = tmp_path / "restored"
    result = gws.restore(Path(packed["path"]), packed["name"], restored)
    assert result == {
        "generation": GENERATION,
        "file_count": 3,
        "sha256": packed["sha256"],
    }
    for path in ws.rglob("*"):
        if path.is_file():
            twin = restored / path.relative_to(ws)
            assert twin.read_bytes() == path.read_bytes()
    assert (restored / "internal/state/snapshots/page.txt").stat().st_mtime_ns == (
        1_700_000_000_123_456_789
    )
    assert not gws.workspace_changed(restored, Path(packed["path"]), packed["name"])
    (restored / "output/report/demo.md").write_text("changed")
    assert gws.workspace_changed(restored, Path(packed["path"]), packed["name"])
    with pytest.raises(gws.GwsError, match="must not exist"):
        gws.restore(Path(packed["path"]), packed["name"], restored)


def test_pack_ignores_transient_files_and_detects_mtime_change(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    (ws / "internal/.tmp-partial").write_text("x")
    (ws / "internal/.lock.tmp").write_text("x")
    packed = gws.pack(ws, GENERATION, tmp_path / "stage")
    assert not gws.workspace_changed(ws, Path(packed["path"]), packed["name"])
    page = ws / "internal/state/snapshots/page.txt"
    os.utime(page, ns=(1, 1))
    assert gws.workspace_changed(ws, Path(packed["path"]), packed["name"])


@pytest.mark.parametrize("content", [b"\xff", b"\x00", b"hello\x01"])
def test_pack_rejects_binary(tmp_path: Path, content: bytes) -> None:
    ws = _workspace(tmp_path)
    (ws / "internal/state/binary").write_bytes(content)
    with pytest.raises((gws.GwsError, UnicodeError)):
        gws.pack(ws, GENERATION, tmp_path / "stage")
    assert (
        not list((tmp_path / "stage").glob("*"))
        if (tmp_path / "stage").exists()
        else True
    )


@pytest.mark.parametrize("directory", [False, True])
def test_pack_rejects_symlink(tmp_path: Path, directory: bool) -> None:
    ws = _workspace(tmp_path)
    (ws / "internal/link").symlink_to(
        ws / ("output" if directory else "output/report/demo.md")
    )
    with pytest.raises(gws.GwsError, match="non-regular"):
        gws.pack(ws, GENERATION, tmp_path / "stage")


def test_pack_rejects_missing_roots_and_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(tmp_path)
    with (ws / "output/large").open("wb") as stream:
        stream.truncate(gws.MAX_ENTRY + 1)
    with pytest.raises(gws.GwsError, match="size limit"):
        gws.pack(ws, GENERATION, tmp_path / "stage")
    (ws / "output/large").unlink()
    monkeypatch.setattr(gws, "MAX_TOTAL", 4)
    with pytest.raises(gws.GwsError, match="workspace exceeds"):
        gws.pack(ws, GENERATION, tmp_path / "stage")
    monkeypatch.setattr(gws, "MAX_TOTAL", 1 << 20)
    monkeypatch.setattr(gws, "MAX_FILES", 1)
    with pytest.raises(gws.GwsError, match="too many"):
        gws.pack(ws, GENERATION, tmp_path / "stage")
    monkeypatch.setattr(gws, "MAX_FILES", 100)
    monkeypatch.setattr(gws, "MAX_SNAPSHOT", 8)
    with pytest.raises(gws.GwsError, match="compressed snapshot exceeds"):
        gws.pack(ws, GENERATION, tmp_path / "stage")
    monkeypatch.setattr(gws, "MAX_SNAPSHOT", 1 << 20)
    with pytest.raises(gws.GwsError, match="invalid generation"):
        gws.pack(ws, "2026-10-09", tmp_path / "stage")
    (ws / "output/bad\\name").write_text("x")
    with pytest.raises(gws.GwsError, match="unsafe"):
        gws.pack(ws, GENERATION, tmp_path / "stage")
    (ws / "output/bad\\name").unlink()
    (ws / "output/report/demo.md").unlink()
    (ws / "output/report").rmdir()
    (ws / "output").rmdir()
    with pytest.raises(gws.GwsError, match="real directory: output"):
        gws.pack(ws, GENERATION, tmp_path / "stage")


@pytest.mark.parametrize(
    "entry",
    [
        "../escape",
        "internal/../escape",
        "/internal/escape",
        "output//x",
        "foo/bar",
        "output",
        "output/a\\b",
        "output/a\x00b",
        7,
    ],
)
def test_restore_rejects_unsafe_paths(tmp_path: Path, entry: object) -> None:
    item = _item("output/x")
    item["path"] = entry
    path, name = _named(tmp_path, _gzip(_state([item])))
    with pytest.raises(gws.GwsError, match="unsafe"):
        gws.restore(path, name, tmp_path / "restored")
    assert not (tmp_path / "restored").exists()


@pytest.mark.parametrize(
    "files",
    [
        [_item("output/a"), _item("output/a")],
        [_item("output/a"), _item("output/a/b")],
        [_item("output/a/b"), _item("output/a")],
    ],
)
def test_restore_rejects_conflicting_paths(
    tmp_path: Path, files: list[dict[str, object]]
) -> None:
    path, name = _named(tmp_path, _gzip(_state(files)))
    with pytest.raises(gws.GwsError, match="conflicting"):
        gws.restore(path, name, tmp_path / "restored")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"size": 99}, "digest mismatch"),
        ({"sha256": "0" * 64}, "digest mismatch"),
        ({"text": 5}, "invalid snapshot text"),
        ({"text": "bad\x01"}, "control"),
        ({"extra": 1}, "invalid snapshot file entry"),
        ({"mtime_ns": 5}, "invalid snapshot file entry"),
    ],
)
def test_restore_rejects_tampered_entries(
    tmp_path: Path, change: dict[str, object], message: str
) -> None:
    item = _item("output/a")
    item.update(change)
    path, name = _named(tmp_path, _gzip(_state([item])))
    with pytest.raises(gws.GwsError, match=message):
        gws.restore(path, name, tmp_path / "restored")


@pytest.mark.parametrize("stamp", [True, -1, 2**63, "123", None])
def test_restore_rejects_invalid_snapshot_mtime(tmp_path: Path, stamp: object) -> None:
    item = _item("internal/state/snapshots/x.txt", mtime_ns=stamp)
    path, name = _named(tmp_path, _gzip(_state([item])))
    with pytest.raises(gws.GwsError, match="mtime"):
        gws.restore(path, name, tmp_path / "restored")


def test_restore_requires_snapshot_mtime(tmp_path: Path) -> None:
    item = _item("internal/state/snapshots/x.txt")
    path, name = _named(tmp_path, _gzip(_state([item])))
    with pytest.raises(gws.GwsError, match="invalid snapshot file entry"):
        gws.restore(path, name, tmp_path / "restored")


def test_restore_rejects_inexact_snapshot_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _item("internal/state/snapshots/x.txt", mtime_ns=1_700_000_000_000_000_001)
    path, name = _named(tmp_path, _gzip(_state([item])))
    real_utime = os.utime

    def coarse_utime(target: Path, *, ns: tuple[int, int]) -> None:
        real_utime(target, ns=(ns[0] - 1, ns[1] - 1))

    monkeypatch.setattr(gws.os, "utime", coarse_utime)
    with pytest.raises(gws.GwsError, match="precision"):
        gws.restore(path, name, tmp_path / "restored")
    assert not (tmp_path / "restored").exists()


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (b"not gzip", "compression"),
        (gzip.compress(b"not json", mtime=0), "invalid snapshot JSON"),
        (gzip.compress(b"\xff", mtime=0), "invalid snapshot JSON"),
        (gzip.compress(b'{"a":1,"a":2}', mtime=0), "duplicate JSON key"),
        (gzip.compress(b"[]", mtime=0), "schema"),
        (
            _gzip({"format": "wsum-json-1", "generation": GENERATION, "files": []}),
            "schema",
        ),
        (_gzip(_state([], "20261009T000001Z")), "schema"),
        (
            _gzip({
                "format": gws.SNAPSHOT_FORMAT,
                "generation": GENERATION,
                "files": {},
            }),
            "schema",
        ),
        (_gzip({**_state([]), "files": ["x"]}), "invalid snapshot file entry"),
    ],
)
def test_restore_rejects_corrupt_snapshot(
    tmp_path: Path, payload: bytes, message: str
) -> None:
    path, name = _named(tmp_path, payload)
    with pytest.raises(gws.GwsError, match=message):
        gws.restore(path, name, tmp_path / "restored")


def test_restore_rejects_name_digest_mismatch_and_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(tmp_path)
    packed = gws.pack(ws, GENERATION, tmp_path / "stage")
    path = Path(packed["path"])
    corrupted = tmp_path / "corrupted.gz"
    data = bytearray(path.read_bytes())
    data[-1] ^= 1
    corrupted.write_bytes(bytes(data))
    with pytest.raises(gws.GwsError, match="does not match its file name"):
        gws.restore(corrupted, packed["name"], tmp_path / "r1")
    truncated = tmp_path / "truncated.gz"
    truncated.write_bytes(path.read_bytes()[:-8])
    with pytest.raises(gws.GwsError, match="does not match"):
        gws.restore(truncated, packed["name"], tmp_path / "r2")
    with pytest.raises(gws.GwsError, match="unexpected file"):
        gws.restore(path, "workspace.json.gz", tmp_path / "r3")
    monkeypatch.setattr(gws, "MAX_PAYLOAD", 4)
    with pytest.raises(gws.GwsError, match="payload exceeds"):
        gws.restore(path, packed["name"], tmp_path / "r4")
    monkeypatch.setattr(gws, "MAX_PAYLOAD", 1 << 20)
    monkeypatch.setattr(gws, "MAX_FILES", 1)
    with pytest.raises(gws.GwsError, match="too many"):
        gws.restore(path, packed["name"], tmp_path / "r5")
    monkeypatch.setattr(gws, "MAX_FILES", 100)
    monkeypatch.setattr(gws, "MAX_TOTAL", 4)
    with pytest.raises(gws.GwsError, match="workspace exceeds"):
        gws.restore(path, packed["name"], tmp_path / "r6")
    assert not any((tmp_path / f"r{index}").exists() for index in range(1, 7))


def test_verify_download_requires_independent_digest(tmp_path: Path) -> None:
    original = tmp_path / "report.md"
    original.write_bytes("# Report\r\n\u65e5\tend".encode())
    download = tmp_path / "download.md"
    download.write_bytes(original.read_bytes())
    digest = hashlib.sha256(original.read_bytes()).hexdigest()
    assert gws.verify_download(download, expected=original)["verified"] is True
    assert gws.verify_download(download, sha256=digest, size=len(original.read_bytes()))
    with pytest.raises(gws.GwsError, match="independent"):
        gws.verify_download(download)
    with pytest.raises(gws.GwsError, match="independent"):
        gws.verify_download(download, sha256="ABC")
    with pytest.raises(gws.GwsError, match="either"):
        gws.verify_download(download, sha256=digest, expected=original)
    with pytest.raises(gws.GwsError, match="invalid expected byte size"):
        gws.verify_download(download, sha256=digest, size=-1)
    with pytest.raises(gws.GwsError, match="size mismatch"):
        gws.verify_download(download, sha256=digest, size=1)
    download.write_bytes(original.read_bytes().replace(b"\r\n", b"\n "))
    with pytest.raises(gws.GwsError, match="SHA-256 mismatch"):
        gws.verify_download(download, expected=original)
    download.unlink()
    with pytest.raises(gws.GwsError, match="regular file"):
        gws.verify_download(download, expected=original)


# Canonical report and its live Google Docs Markdown export, captured from a
# connector round trip (create_file text/markdown -> export text/markdown).
_DOC_CANONICAL = """# Web Update Monitor Report

Run: `run_20261207T180000Z_ab12`

<!-- wsum:target fixture:start -->
## fixture \u2014 Example Tool changelog

**Material update** (priority 1). Source: <https://raw.example/e2e/fixture.md>

- 2026-12-07: Example Tool 2.0 released with a *breaking* API change.
  - Nested: `snake_case_name` renamed; see [diff](https://example.com/a_b?x=1&y=2).
- Escapes: 5 * 3 = 15, path C:\\tmp\\x, under_score, #hash, 100%.

1. Step one

```text
code block line_1
```

| Field | New |
| --- | --- |
| version | 2.0 |
<!-- wsum:target fixture:end -->
"""
_DOC_EXPORT = """\ufeff# Web Update Monitor Report\r
\r
Run: `run_20261207T180000Z_ab12`\r
\r
## fixture \u2014 Example Tool changelog\r
\r
**Material update** (priority 1). Source: \
[https\\://raw.example/e2e/fixture.md](https://raw.example/e2e/fixture.md)\r
\r
- 2026-12-07: Example Tool 2.0 released with a *breaking* API change.  \r
  - Nested: `snake_case_name` renamed; see [diff](https://example.com/a_b?x=1&y=2).  \r
- Escapes: 5 \\* 3 \\= 15, path C:\\\\tmp\\\\x, under\\_score, \\#hash, 100%.  \r
1. Step one  \r
\r
```\r
code block line_1\r
```\r
\r
| Field | New |\r
| :---- | :---- |\r
| version | 2.0 |"""


def test_verify_doc_normalizes_docs_round_trip(tmp_path: Path) -> None:
    canonical = tmp_path / "report.md"
    canonical.write_text(_DOC_CANONICAL, encoding="utf-8")
    exported = tmp_path / "export.md"
    exported.write_bytes(_DOC_EXPORT.encode("utf-8"))
    result = gws.verify_doc(exported, canonical)
    assert result["verified"] is True
    assert result["tokens"] == 78
    for old, new in (("2.0 released", "3.0 released"), ("Step one", "Step")):
        exported.write_bytes(_DOC_EXPORT.replace(old, new).encode("utf-8"))
        with pytest.raises(gws.GwsError, match="differs from canonical report"):
            gws.verify_doc(exported, canonical)
    exported.write_bytes(_DOC_EXPORT.encode("utf-8") + b" extra")
    with pytest.raises(gws.GwsError, match="at token 78"):
        gws.verify_doc(exported, canonical)
    exported.write_bytes(b"\xff\xfe")
    with pytest.raises(gws.GwsError, match="exported Doc is not UTF-8"):
        gws.verify_doc(exported, canonical)
    exported.write_bytes(b"<!-- only a comment -->\n---\n")
    with pytest.raises(gws.GwsError, match="exported Doc has no readable text"):
        gws.verify_doc(exported, canonical)
    exported.unlink()
    with pytest.raises(gws.GwsError, match="regular file"):
        gws.verify_doc(exported, canonical)


def test_verify_doc_normalizes_list_numbers_entities_and_tags(tmp_path: Path) -> None:
    # Captured live: Docs renumbers "1./1./1." and a separate "3./4." list,
    # decodes entities, and replaces <br>/<b> with a space/bold markup.
    canonical = tmp_path / "report.md"
    canonical.write_text(
        "# Probe\n\n1. alpha\n1. beta\n1. gamma\n\n3. three\n4. four\n\n"
        "| A | B |\n| --- | --- |\n| x &amp; y | a<br>b |\n\n"
        "Tom &amp; Jerry <b>bold</b> line\n",
        encoding="utf-8",
    )
    exported = tmp_path / "export.md"
    exported.write_text(
        "# Probe\n\n1. alpha  \n     \n2. beta  \n     \n3. gamma  \n     \n"
        "4. three  \n     \n5. four\n\n| A | B |\n| :---- | :---- |\n"
        "| x & y | a b |\n\nTom & Jerry **bold** line",
        encoding="utf-8",
    )
    assert gws.verify_doc(exported, canonical)["tokens"] == 16
    exported.write_text(
        exported.read_text(encoding="utf-8").replace("gamma", "delta"),
        encoding="utf-8",
    )
    with pytest.raises(gws.GwsError, match="differs from canonical report"):
        gws.verify_doc(exported, canonical)


def test_verify_doc_keeps_signs_and_operators(tmp_path: Path) -> None:
    canonical = tmp_path / "report.md"
    canonical.write_text(
        "> Margin changed by \u22125% and limit = 10 \u2264 cap\n", encoding="utf-8"
    )
    exported = tmp_path / "export.md"
    exported.write_text(
        "> Margin changed by \u22125% and limit \\= 10 \u2264 cap", encoding="utf-8"
    )
    assert gws.verify_doc(exported, canonical)["verified"] is True
    for old, new in (("\u22125", "+5"), ("\\=", "<"), ("\u2264", "\u2265")):
        exported.write_text(
            "> Margin changed by \u22125% and limit \\= 10 \u2264 cap".replace(
                old, new
            ),
            encoding="utf-8",
        )
        with pytest.raises(gws.GwsError, match="differs from canonical report"):
            gws.verify_doc(exported, canonical)


def test_verify_doc_keeps_every_currency_denomination(tmp_path: Path) -> None:
    canonical = tmp_path / "report.md"
    exported = tmp_path / "export.md"
    # Fullwidth and other currency signs outside the common ranges, with the
    # sign before them, are tokens too.
    for left, right in (
        ("-\uffe55 million", "-\uff045 million"),
        ("-\uffe55", "+\uffe55"),
        ("\u058f10", "\u060b10"),
        ("\uff0d5\uff05", "\uff0b5\uff05"),
        ("5\u2030", "5%"),
    ):
        canonical.write_text(f"Fee {left}\n", encoding="utf-8")
        exported.write_text(f"Fee {left}\n", encoding="utf-8")
        assert gws.verify_doc(exported, canonical)["verified"] is True
        exported.write_text(f"Fee {right}\n", encoding="utf-8")
        with pytest.raises(gws.GwsError, match="differs from canonical report"):
            gws.verify_doc(exported, canonical)


def test_verify_doc_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    canonical = tmp_path / "report.md"
    canonical.write_text(_DOC_CANONICAL, encoding="utf-8")
    exported = tmp_path / "export.md"
    exported.write_bytes(_DOC_EXPORT.encode("utf-8"))
    args = ("verify-doc", "--file", str(exported), "--expected", str(canonical))
    assert _run(monkeypatch, capsys, *args)["verified"] is True
    exported.write_text("# Other", encoding="utf-8")
    assert "differs" in _fails(monkeypatch, capsys, *args)


def _record(generation: str, file_id: str, digest: str = "a" * 64) -> dict[str, str]:
    return {"name": f"workspace-{generation}-{digest}.json.gz", "id": file_id}


def test_snapshots_select_newest_and_plan_retention() -> None:
    records = [
        _record("20261001T000000Z", "id1"),
        _record("20261003T000000Z", "id3"),
        _record("20261002T000000Z", "id2"),
        _record("20261004T000000Z", "id4"),
        _record("20261005T000000Z", "id5"),
    ]
    plan = gws.snapshots(records)
    assert plan["active"] == records[4]
    assert plan["generation"] == "20261005T000000Z"
    assert plan["sha256"] == "a" * 64
    assert plan["retain"] == ["id5", "id4", "id3"]
    assert plan["trash"] == ["id2", "id1"]
    assert gws.snapshots([]) == {
        "active": None,
        "generation": None,
        "sha256": None,
        "retain": [],
        "trash": [],
    }


@pytest.mark.parametrize(
    ("listing", "message"),
    [
        ({}, "array"),
        (["x"], "name and id"),
        ([{"name": "x"}], "name and id"),
        ([{"name": 1, "id": "a"}], "name and id"),
        ([{"name": "notes.txt", "id": "a"}], "unexpected file"),
        ([_record("20261301T000000Z", "a")], "invalid generation"),
        ([_record(GENERATION, "bad id")], "Drive file ID"),
        ([_record(GENERATION, "a"), _record(GENERATION, "a")], "duplicate"),
        (
            [_record(GENERATION, "a"), _record(GENERATION, "b", "b" * 64)],
            "duplicate snapshot generation",
        ),
    ],
)
def test_snapshots_fail_closed(listing: object, message: str) -> None:
    with pytest.raises(gws.GwsError, match=message):
        gws.snapshots(listing)


def test_generation_guard() -> None:
    now = datetime(2026, 10, 9, tzinfo=UTC)
    snapshot = _record(GENERATION, "restored-id")
    assert gws.next_generation([], now, None) == GENERATION
    assert gws.next_generation([snapshot], now, snapshot) == "20261009T000001Z"
    later = datetime(2026, 10, 10, tzinfo=UTC)
    assert gws.next_generation([snapshot], later, snapshot) == "20261010T000000Z"
    with pytest.raises(gws.GwsError, match="active snapshot changed"):
        gws.next_generation([snapshot], now, None)
    with pytest.raises(gws.GwsError, match="active snapshot changed"):
        gws.next_generation([], now, snapshot)
    newer = _record("20261009T000005Z", "other-writer")
    with pytest.raises(gws.GwsError, match="active snapshot changed"):
        gws.next_generation([snapshot, newer], now, snapshot)


def test_file_reference_and_context(tmp_path: Path) -> None:
    source = tmp_path / "file.md"
    source.write_bytes(b"# x\n")
    ref = gws.file_reference(source)
    digest = hashlib.sha256(b"# x\n").hexdigest()
    assert ref == {
        "base64Content": f"sha256:{digest}:{source.resolve().as_posix()}",
        "sha256": digest,
        "size": 4,
    }
    exported = tmp_path / "doc.txt"
    exported.write_bytes(b"\xef\xbb\xbfTitle\r\n\r\nBody\r\nEnd")
    result = gws.context(exported, tmp_path / "out/doc.txt", "doc")
    assert (tmp_path / "out/doc.txt").read_bytes() == b"Title\n\nBody\nEnd"
    assert result["size"] == len(b"Title\n\nBody\nEnd")
    with pytest.raises(gws.GwsError, match="must not exist"):
        gws.context(exported, tmp_path / "out/doc.txt", "doc")
    markdown = tmp_path / "context.md"
    markdown.write_bytes(b"\xef\xbb\xbf# Focus\r\nAI\r")
    gws.context(
        markdown, tmp_path / "md.txt", "markdown", drive_size=markdown.stat().st_size
    )
    assert (tmp_path / "md.txt").read_bytes() == b"# Focus\nAI\n"


@pytest.mark.parametrize(
    ("content", "kind", "size", "message"),
    [
        (b"x", "pdf", None, "kind"),
        (b"x", "markdown", None, "size metadata"),
        (b"x", "markdown", 2, "size mismatch"),
        (b"x" * (256 * 1024 + 1), "markdown", 256 * 1024 + 1, "256 KiB"),
        (b"\xff", "doc", None, "UTF-8"),
        (b" \r\n\t", "doc", None, "empty"),
        (b"x" * (128 * 1024 + 1), "doc", None, "128 KiB"),
    ],
)
def test_context_fails_closed(
    tmp_path: Path, content: bytes, kind: str, size: int | None, message: str
) -> None:
    source = tmp_path / "source"
    source.write_bytes(content)
    with pytest.raises(gws.GwsError, match=message):
        gws.context(source, tmp_path / "out.txt", kind, drive_size=size)
    assert not (tmp_path / "out.txt").exists()


def test_project_sheet_csv_export(tmp_path: Path) -> None:
    core = _stub_core(tmp_path)
    export = tmp_path / "export.csv"
    export.write_bytes(
        b"\xef\xbb\xbfname,url,keywords,priority,enabled,notes\r\n"
        b'A,https://example.com,"x, ""y""",1,TRUE,ignored\r\n'
        b"B,https://example.org,,2,FALSE,"
    )
    dest = tmp_path / "targets.csv"
    values = tmp_path / "values.json"
    # Shape captured live from Sheets get_values: trailing empties omitted.
    rows = [
        ["name", "url", "keywords", "priority", "enabled", "notes"],
        ["A", "https://example.com", 'x, "y"', "1", "TRUE", "ignored"],
        ["B", "https://example.org", "", "2", "FALSE"],
    ]
    values.write_text(json.dumps({"range": "S!A1:Z1000", "values": rows}))
    assert gws.project_sheet_csv(export, dest, core, values=values) == 1
    assert dest.read_text().splitlines() == [
        "name,url,publisher,category,keywords,priority,enabled",
        'A,https://example.com,,,"x, ""y""",1,TRUE',
        "B,https://example.org,,,,2,FALSE",
    ]
    export.write_bytes(b"")
    with pytest.raises(gws.GwsError, match="non-empty"):
        gws.project_sheet_csv(export, dest, core, values=values)
    export.write_bytes(b"\xff")
    with pytest.raises(gws.GwsError, match="UTF-8"):
        gws.project_sheet_csv(export, dest, core, values=values)


def test_project_sheet_csv_rejects_truncated_export(tmp_path: Path) -> None:
    core = _stub_core(tmp_path)
    dest = tmp_path / "targets.csv"
    dest.write_text("previous")
    export = tmp_path / "export.csv"
    # A complete row for A, cut before B's row: valid CSV, missing a target.
    export.write_bytes(b"name,url,enabled\r\nA,https://a.example,TRUE\r\n")
    values = tmp_path / "values.json"
    full = [
        ["name", "url", "enabled"],
        ["A", "https://a.example", "TRUE"],
        ["B", "https://b.example", "TRUE"],
    ]
    values.write_text(json.dumps({"values": full}))
    with pytest.raises(gws.GwsError, match="does not match Sheets values at row 3"):
        gws.project_sheet_csv(export, dest, core, values=values)
    export.write_bytes(b"name,url,enabled\r\nA,https://a.example,FALSE\r\n")
    values.write_text(json.dumps({"values": full[:2]}))
    with pytest.raises(gws.GwsError, match="at row 2"):
        gws.project_sheet_csv(export, dest, core, values=values)
    values.write_text(json.dumps({"values": [["name", "url"], ["A", 1]]}))
    with pytest.raises(gws.GwsError, match="formatted strings"):
        gws.project_sheet_csv(export, dest, core, values=values)
    assert dest.read_text() == "previous"


def test_project_sheet_json_boolean_cells(tmp_path: Path) -> None:
    core = _stub_core(tmp_path)
    source = tmp_path / "sheet.json"
    source.write_text(
        json.dumps({
            "values": [["name", "url", "enabled"], ["A", "https://e.com", False]]
        })
    )
    dest = tmp_path / "targets.csv"
    assert gws.project(source, dest, core) == 1
    assert dest.read_text().splitlines()[1] == "A,https://e.com,,,,,false"
    for bad in ([], [["name", "url"], "row"], [["name", "url"], [None, "x"]]):
        source.write_text(json.dumps(bad))
        with pytest.raises(gws.GwsError):
            gws.project(source, dest, core)
    source.write_text(json.dumps({"values": [["name", "keywords"], ["A", "x"]]}))
    with pytest.raises(gws.GwsError, match="name and url"):
        gws.project(source, dest, core)


def _run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *argv: str
) -> Any:  # ruff: ignore[any-type]
    monkeypatch.setattr(sys, "argv", ["gws.py", *argv])
    gws.main()
    return json.loads(capsys.readouterr().out)


def _fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *argv: str
) -> str:
    monkeypatch.setattr(sys, "argv", ["gws.py", *argv])
    with pytest.raises(SystemExit) as exc:
        gws.main()
    assert exc.value.code == 1
    return capsys.readouterr().err


class FakeDrive:
    """In-memory Drive folder emulating exact file-reference uploads/downloads."""

    def __init__(self) -> None:
        """Start with an empty folder."""
        self.files: dict[str, tuple[str, bytes]] = {}
        self.counter = 0

    def create(self, name: str, base64_content: str) -> str:
        """Resolve a ``sha256:<hex>:<path>`` file reference like the app does.

        Returns:
            The new Drive file ID.
        """
        _, digest, path = base64_content.split(":", 2)
        content = Path(path).read_bytes()
        assert hashlib.sha256(content).hexdigest() == digest
        self.counter += 1
        file_id = f"file{self.counter}"
        self.files[file_id] = (name, content)
        return file_id

    def listing(self, path: Path) -> Path:
        """Write a complete name/id listing as the agent would save it.

        Returns:
            The listing path.
        """
        path.write_text(
            json.dumps([
                {"name": name, "id": key} for key, (name, _) in self.files.items()
            ]),
            encoding="utf-8",
        )
        return path

    def download(self, file_id: str, path: Path) -> Path:
        """Save exact bytes, like ``download_file_content``.

        Returns:
            The local download path.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.files[file_id][1])
        return path


def _checkpoint(
    drive: FakeDrive,
    session: Path,
    ws: Path,
    expected: dict[str, str] | None,
    committed: Path | None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> tuple[dict[str, str] | None, Path | None]:
    """Run the SKILL.md persistence handoff against the fake Drive folder.

    Returns:
        The committed identity and its verified local read-back.
    """
    listing = drive.listing(session / "listing.json")
    expected_path = session / "expected.json"
    expected_path.write_text(json.dumps(expected))
    args = [
        "--listing",
        str(listing),
        "--expected",
        str(expected_path),
        "--workspace",
        str(ws),
    ]
    if committed is not None:
        args += ["--committed", str(committed)]
    info = _run(monkeypatch, capsys, "next-generation", *args)
    if not info["changed"]:
        return expected, committed
    packed = _run(
        monkeypatch,
        capsys,
        "pack",
        "--workspace",
        str(ws),
        "--generation",
        info["generation"],
        "--out-dir",
        str(session / "stage"),
    )
    file_id = drive.create(packed["name"], packed["base64Content"])
    readback = drive.download(file_id, session / "readback" / packed["name"])
    assert _run(
        monkeypatch,
        capsys,
        "verify-download",
        "--file",
        str(readback),
        "--expected",
        packed["path"],
    )["verified"]
    plan = _run(
        monkeypatch, capsys, "snapshots", "--listing", str(drive.listing(listing))
    )
    assert plan["active"] == {"name": packed["name"], "id": file_id}
    for stale in plan["trash"]:
        del drive.files[stale]
    return plan["active"], readback


def test_cross_session_lifecycle_with_fake_drive(  # ruff: ignore[too-many-locals]
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    drive = FakeDrive()
    first = tmp_path / "session1"
    ws = _workspace(first)
    active, committed = _checkpoint(drive, first, ws, None, None, monkeypatch, capsys)
    assert active is not None
    assert committed is not None
    # Unchanged workspace: no upload.
    again, _ = _checkpoint(drive, first, ws, active, committed, monkeypatch, capsys)
    assert again == active
    assert len(drive.files) == 1
    # A fresh session restores only from Drive.
    second = tmp_path / "session2"
    plan = _run(
        monkeypatch,
        capsys,
        "snapshots",
        "--listing",
        str(drive.listing(tmp_path / "l.json")),
    )
    download = drive.download(
        plan["active"]["id"], second / "dl" / plan["active"]["name"]
    )
    restored = second / "workspace"
    result = _run(
        monkeypatch,
        capsys,
        "restore",
        "--snapshot",
        str(download),
        "--name",
        plan["active"]["name"],
        "--workspace",
        str(restored),
    )
    assert result["file_count"] == 3
    assert (restored / "output/report/demo.md").read_bytes() == (
        ws / "output/report/demo.md"
    ).read_bytes()
    current: tuple[dict[str, str] | None, Path | None] = (plan["active"], download)
    for index in range(4):
        (restored / f"output/note{index}.md").write_text(f"note {index}\n")
        current = _checkpoint(drive, second, restored, *current, monkeypatch, capsys)
    assert len(drive.files) == gws.KEEP_GENERATIONS
    # A concurrent writer makes this session's expectation stale: fail closed.
    (restored / "output/extra.md").write_text("x")
    stale_expected = {
        "name": "workspace-20200101T000000Z-" + "0" * 64 + ".json.gz",
        "id": "x",
    }
    expected_path = second / "stale.json"
    expected_path.write_text(json.dumps(stale_expected))
    err = _fails(
        monkeypatch,
        capsys,
        "next-generation",
        "--listing",
        str(drive.listing(second / "listing.json")),
        "--expected",
        str(expected_path),
    )
    assert "active snapshot changed" in err


def test_cli_argument_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = _workspace(tmp_path)
    listing = tmp_path / "listing.json"
    listing.write_text("[]")
    expected = tmp_path / "expected.json"
    expected.write_text("null")
    assert _run(
        monkeypatch,
        capsys,
        "next-generation",
        "--listing",
        str(listing),
        "--expected",
        str(expected),
    ).keys() == {"generation"}
    assert "--committed requires --workspace" in _fails(
        monkeypatch,
        capsys,
        "next-generation",
        "--listing",
        str(listing),
        "--expected",
        str(expected),
        "--committed",
        str(listing),
    )
    assert "requires an expected snapshot" in _fails(
        monkeypatch,
        capsys,
        "next-generation",
        "--listing",
        str(listing),
        "--expected",
        str(expected),
        "--workspace",
        str(ws),
        "--committed",
        str(listing),
    )
    record = _record(GENERATION, "id1")
    listing.write_text(json.dumps([record]))
    expected.write_text(json.dumps(record))
    assert "requires --committed" in _fails(
        monkeypatch,
        capsys,
        "next-generation",
        "--listing",
        str(listing),
        "--expected",
        str(expected),
        "--workspace",
        str(ws),
    )
    assert _run(monkeypatch, capsys, "file-ref", "--file", str(listing))["size"] > 0
    assert "regular file" in _fails(
        monkeypatch, capsys, "file-ref", "--file", str(tmp_path)
    )
    out = tmp_path / "ctx.txt"
    source = tmp_path / "ctx.md"
    source.write_text("ctx")
    assert (
        _run(
            monkeypatch,
            capsys,
            "context",
            "--file",
            str(source),
            "--output",
            str(out),
            "--kind",
            "markdown",
            "--drive-size",
            "3",
        )["size"]
        == 3
    )
    export = tmp_path / "export.csv"
    export.write_text("name,url\nA,https://example.com\n")
    sheet_values = tmp_path / "values.json"
    sheet_values.write_text(
        json.dumps({"values": [["name", "url"], ["A", "https://example.com"]]})
    )
    core = _stub_core(tmp_path)
    assert _run(
        monkeypatch,
        capsys,
        "project",
        "--sheet-csv",
        str(export),
        "--sheet-values",
        str(sheet_values),
        "--targets",
        str(tmp_path / "t.csv"),
        "--core-skill-dir",
        str(core),
    ) == {"target_groups": 1}
    assert "must be used together" in _fails(
        monkeypatch,
        capsys,
        "project",
        "--sheet-csv",
        str(export),
        "--targets",
        str(tmp_path / "t.csv"),
    )
    assert "requires --drive-csv" in _fails(
        monkeypatch,
        capsys,
        "project",
        "--csv",
        str(export),
        "--drive-size",
        "3",
        "--targets",
        str(tmp_path / "t.csv"),
    )
    report = ws / "output/report/20261009T000000Z-abcdef12.md"
    report.write_text("# r\n")
    led = ws / "internal/gws/delivery.json"
    pending = _run(
        monkeypatch, capsys, "ledger", "--ledger", str(led), "--report", str(report)
    )
    assert pending["delivered"] is False
    assert pending["drive_name"] == "Web Update Report — 20261009T000000Z-abcdef12.md"
    assert pending["doc_name"] == "Web Update Report — 20261009T000000Z-abcdef12"
    assert pending["base64Content"].startswith(f"sha256:{pending['sha256']}:")
    done = _run(
        monkeypatch,
        capsys,
        "ledger",
        "--ledger",
        str(led),
        "--report",
        str(report),
        "--record",
    )
    assert done["delivered"] is True
    assert "base64Content" not in done


def test_observation_identity_survives_drive_snapshot_restore(tmp_path: Path) -> None:
    import workspace  # ruff: ignore[import-outside-top-level]

    ws = _workspace(tmp_path)
    targets = tmp_path / "targets.csv"
    targets.write_text("name,url\nExample,https://example.com/\n")
    target_id = str(workspace.load_targets(targets)[0]["target_id"])
    fetched = tmp_path / "fetch.txt"
    fetched.write_text("baseline content\n")
    run_id = "20261001T000000Z-deadbeef"
    state = ws / "internal" / "state"
    state.mkdir(parents=True, exist_ok=True)
    workspace._write_run_manifest(  # pyright: ignore[reportPrivateUsage]
        state,
        {
            "schema": "wsum.run/1",
            "run_id": run_id,
            "targets": {target_id: {"name": "Example", "outcome": None}},
        },
    )
    workspace.ingest_agent_fetch(
        ws,
        targets,
        target_id=target_id,
        run_id=run_id,
        input_path=fetched,
        link_depth=0,
    )
    expected = workspace.observation_status(ws, target_id=target_id)
    assert expected["baseline_updated_at"] is not None
    packed = gws.pack(ws, GENERATION, tmp_path / "stage")
    restored = tmp_path / "restored"
    gws.restore(Path(packed["path"]), packed["name"], restored)
    assert workspace.observation_status(restored, target_id=target_id) == expected
    snapshot = Path("internal/state/snapshots") / f"{target_id}.txt"
    assert (restored / snapshot).stat().st_mtime_ns == (
        ws / snapshot
    ).stat().st_mtime_ns


def test_report_delivery_retry_after_failed_ledger_persistence(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    report = ws / "output/report/20261009T000000Z-abcdef12.md"
    report.write_text("# report\n")
    led = ws / "internal/gws/delivery.json"
    committed = gws.pack(ws, GENERATION, tmp_path / "stage")
    # Delivery verified and recorded locally, but the checkpoint upload failed:
    # recovery restores the last committed generation, which has no ledger entry.
    assert gws.ledger(led, report, record=True)["delivered"] is True
    restored = tmp_path / "restored"
    gws.restore(Path(committed["path"]), committed["name"], restored)
    retry = gws.ledger(
        restored / "internal/gws/delivery.json",
        restored / "output/report/20261009T000000Z-abcdef12.md",
        record=False,
    )
    assert retry["delivered"] is False
    assert retry["sha256"] == hashlib.sha256(b"# report\n").hexdigest()


def test_delivery_ledger_fail_closed(tmp_path: Path) -> None:
    path = tmp_path / "delivery.json"
    path.write_text('{"version":1,"reports":{}}')
    report = tmp_path / "20261009T000000Z-abcdef12.md"
    report.write_text("report")
    assert gws.ledger(path, report, record=False)["delivered"] is False
    assert gws.ledger(path, report, record=True)["delivered"] is True
    assert gws.ledger(path, report, record=False)["delivered"] is True
    report.unlink()
    with pytest.raises(gws.GwsError, match="missing report"):
        gws.ledger(path, report, record=False)
    report.write_text("report")
    report.write_text("mutated")
    with pytest.raises(gws.GwsError, match="changed"):
        gws.ledger(path, report, record=False)
    path.write_text('{"version":1,"reports":{},"extra":0}')
    with pytest.raises(gws.GwsError, match="invalid"):
        gws.ledger(path, report, record=False)


def test_project_atomic_with_core_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill = tmp_path / "core"
    (skill / "scripts").mkdir(parents=True)
    (skill / "scripts/workspace.py").write_text(
        "from pathlib import Path\n"
        "def load_targets(path):\n"
        "    if 'invalid' in Path(path).read_text(encoding='utf-8'):\n"
        "        raise ValueError('requested validator rejected invalid row')\n"
        "    return [{'id': 1}]\n"
    )

    class ConflictingWorkspace(ModuleType):
        """Fail if projection selects a cached module instead of the requested path."""

        @staticmethod
        def load_targets(_: Path) -> list[dict[str, int]]:
            pytest.fail("used cached workspace module instead of requested core skill")

    conflicting_core = ConflictingWorkspace("workspace")
    monkeypatch.setitem(sys.modules, "workspace", conflicting_core)
    source = tmp_path / "sheet.json"
    dest = tmp_path / "targets.csv"
    source.write_text(
        json.dumps({
            "values": [["url", "name", "ignored"], ["https://example.com", "A, B", "x"]]
        })
    )
    assert gws.project(source, dest, skill) == 1
    assert '"A, B"' in dest.read_text()
    assert dest.read_text().splitlines()[0] == (
        "name,url,publisher,category,keywords,priority,enabled"
    )
    source.write_text(
        json.dumps({
            "values": [
                ["name", "url", "criteria", "keywords"],
                ["A", "https://example.com", "legacy", "API"],
            ]
        })
    )
    assert gws.project(source, dest, skill) == 1
    assert "legacy" not in dest.read_text()
    assert "API" in dest.read_text()
    original = dest.read_bytes()
    source.write_text(
        json.dumps({"values": [["url", "name"], ["https://example.com", "invalid"]]})
    )
    with pytest.raises(ValueError, match="requested validator rejected invalid row"):
        gws.project(source, dest, skill)
    assert dest.read_bytes() == original
    source.write_text(
        json.dumps({
            "values": [["url", "name"], ["https://example.com", "A", "unexpected"]]
        })
    )
    with pytest.raises(gws.GwsError, match="beyond the header"):
        gws.project(source, dest, skill)
    assert dest.read_bytes() == original
    source.write_text(
        json.dumps({"values": [["url", "name", "name"], ["x", "y", "z"]]})
    )
    with pytest.raises(gws.GwsError, match="duplicate"):
        gws.project(source, dest, skill)


@pytest.mark.parametrize(
    "ledger_content", [None, "{}", "not JSON", '{"version":1,"reports":{}}']
)
def test_validate_restored_zero_report_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ledger_content: str | None,
) -> None:
    ws = _workspace(tmp_path)
    path = ws / "internal/gws/delivery.json"
    if ledger_content is None:
        path.unlink()
    else:
        path.write_text(ledger_content)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gws.py",
            "ledger-validate",
            "--ledger",
            str(path),
            "--reports-dir",
            str(ws / "output/report"),
        ],
    )
    if ledger_content == '{"version":1,"reports":{}}':
        gws.main()
        assert json.loads(capsys.readouterr().out) == {"valid": True, "report_count": 0}
    else:
        with pytest.raises(SystemExit) as exc:
            gws.main()
        assert exc.value.code == 1
        assert "gws:" in capsys.readouterr().err


def _stub_core(tmp_path: Path) -> Path:
    skill = tmp_path / "core"
    (skill / "scripts").mkdir(parents=True)
    (skill / "scripts/workspace.py").write_text(
        "from pathlib import Path\n"
        "def load_targets(path):\n"
        "    content = Path(path).read_text(encoding='utf-8')\n"
        "    if 'invalid' in content:\n"
        "        raise ValueError('invalid CSV')\n"
        "    return [{'id': 1}]\n"
    )
    return skill


def test_project_csv_preserves_bytes_and_atomic_validation(tmp_path: Path) -> None:
    core = _stub_core(tmp_path)
    source = tmp_path / "input.csv"
    dest = tmp_path / "workspace/internal/gws/targets.csv"
    content = b'name,url\r\n"A, B",https://example.com\r\n'
    source.write_bytes(content)
    assert gws.project_csv(source, dest, core) == 1
    assert dest.read_bytes() == content
    source.write_text("name,url\ninvalid,https://example.com\n")
    with pytest.raises(ValueError, match="invalid CSV"):
        gws.project_csv(source, dest, core)
    assert dest.read_bytes() == content


def test_project_csv_rejects_missing_symlink_or_large_source(tmp_path: Path) -> None:
    core = _stub_core(tmp_path)
    source = tmp_path / "input.csv"
    dest = tmp_path / "workspace/targets.csv"
    with pytest.raises(gws.GwsError, match="regular file"):
        gws.project_csv(source, dest, core)
    source.write_text("name,url\nA,https://example.com\n")
    symlink = tmp_path / "link.csv"
    symlink.symlink_to(source)
    with pytest.raises(gws.GwsError, match="regular file"):
        gws.project_csv(symlink, dest, core)
    source.write_bytes(b"x" * (gws.MAX_TARGET_CSV + 1))
    with pytest.raises(gws.GwsError, match="1 MiB"):
        gws.project_csv(source, dest, core)
    assert not dest.exists()


def test_project_csv_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    core = _stub_core(tmp_path)
    source = tmp_path / "targets.csv"
    source.write_text("name,url\nA,https://example.com\n")
    dest = tmp_path / "output.csv"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gws.py",
            "project",
            "--csv",
            str(source),
            "--targets",
            str(dest),
            "--core-skill-dir",
            str(core),
        ],
    )
    gws.main()
    assert json.loads(capsys.readouterr().out) == {"target_groups": 1}
    assert dest.read_bytes() == source.read_bytes()


def test_folder_binding_roundtrip_and_stable_ids(tmp_path: Path) -> None:
    marker = tmp_path / "binding.json"
    first = gws.binding_file(
        marker, "parent", "workspace-original", "reports-original", create=True
    )
    assert first["size"] == marker.stat().st_size
    assert first["sha256"] == hashlib.sha256(marker.read_bytes()).hexdigest()
    assert (
        gws.binding_file(
            marker, "parent", "workspace-original", "reports-original", create=False
        )
        == first
    )
    with pytest.raises(FileExistsError):
        gws.binding_file(
            marker, "parent", "workspace-new", "reports-original", create=True
        )
    with pytest.raises(gws.GwsError, match="IDs or schema changed"):
        gws.binding_file(
            marker, "parent", "workspace-replacement", "reports-original", create=False
        )
    with pytest.raises(gws.GwsError, match="IDs or schema changed"):
        gws.binding_file(
            marker,
            "wrong-parent",
            "workspace-original",
            "reports-original",
            create=False,
        )


@pytest.mark.parametrize(
    "content",
    [
        "{}",
        '{"version":2,"parent_id":"p","workspaces_id":"w","reports_id":"r"}',
        '{"version":1,"parent_id":"p","workspaces_id":"w","reports_id":"r","extra":0}',
        "not JSON",
    ],
)
def test_folder_binding_rejects_modified_metadata(tmp_path: Path, content: str) -> None:
    marker = tmp_path / "binding.json"
    marker.write_text(content)
    with pytest.raises((gws.GwsError, ValueError)):
        gws.binding_file(marker, "p", "w", "r", create=False)


def test_folder_binding_rejects_missing_symlink_or_duplicate_ids(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "binding.json"
    with pytest.raises(gws.GwsError, match="regular file"):
        gws.binding_file(marker, "p", "w", "r", create=False)
    marker.write_text("{}")
    link = tmp_path / "link.json"
    link.symlink_to(marker)
    with pytest.raises(gws.GwsError, match="regular file"):
        gws.binding_file(link, "p", "w", "r", create=False)
    with pytest.raises(gws.GwsError, match="duplicate Drive folder IDs"):
        gws.binding_file(tmp_path / "invalid.json", "p", "p", "r", create=True)


def test_folder_binding_cli_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = tmp_path / "binding.json"
    base = [
        "gws.py",
        "folder-binding",
        "--file",
        str(marker),
        "--parent-id",
        "p",
        "--workspaces-id",
        "w",
        "--reports-id",
        "r",
    ]
    monkeypatch.setattr(sys, "argv", [*base, "--create"])
    gws.main()
    created = json.loads(capsys.readouterr().out)
    monkeypatch.setattr(sys, "argv", base)
    gws.main()
    assert json.loads(capsys.readouterr().out) == created


def test_drive_csv_size_rejects_row_truncation(tmp_path: Path) -> None:
    core = _stub_core(tmp_path)
    source = tmp_path / "downloaded.csv"
    destination = tmp_path / "workspace/targets.csv"
    complete = b"name,url\nA,https://example.com\nB,https://example.org\n"
    source.write_bytes(complete)
    assert gws.project_csv(source, destination, core, drive_size=len(complete)) == 1
    assert destination.read_bytes() == complete
    source.write_bytes(b"name,url\nA,https://example.com\n")  # valid CSV, missing row
    with pytest.raises(gws.GwsError, match="size mismatch"):
        gws.project_csv(source, destination, core, drive_size=len(complete))
    assert destination.read_bytes() == complete


def test_drive_csv_size_metadata_validation(tmp_path: Path) -> None:
    core = _stub_core(tmp_path)
    source = tmp_path / "downloaded.csv"
    destination = tmp_path / "targets.csv"
    source.write_bytes(b"name,url\nA,https://example.com\n")
    for invalid in (0, -1, True, gws.MAX_TARGET_CSV + 1):
        with pytest.raises(gws.GwsError, match="invalid Drive CSV size"):
            gws.project_csv(source, destination, core, drive_size=invalid)
    assert not destination.exists()


def test_drive_csv_cli_requires_size_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    core = _stub_core(tmp_path)
    source = tmp_path / "downloaded.csv"
    source.write_text("name,url\nA,https://example.com\n")
    dest = tmp_path / "targets.csv"
    base = [
        "gws.py",
        "project",
        "--drive-csv",
        str(source),
        "--targets",
        str(dest),
        "--core-skill-dir",
        str(core),
    ]
    monkeypatch.setattr(sys, "argv", base)
    with pytest.raises(SystemExit) as exc:
        gws.main()
    assert exc.value.code == 1
    assert "requires --drive-size" in capsys.readouterr().err
    assert not dest.exists()
    monkeypatch.setattr(
        sys,
        "argv",
        [*base, "--drive-size", str(source.stat().st_size)],
    )
    gws.main()
    assert json.loads(capsys.readouterr().out) == {"target_groups": 1}
    assert dest.read_bytes() == source.read_bytes()


def test_verify_doc_keeps_the_sign_before_a_currency_amount(tmp_path: Path) -> None:
    canonical = tmp_path / "report.md"
    canonical.write_text("> Fee changed by -$5 and +€3\n", encoding="utf-8")
    exported = tmp_path / "export.md"
    exported.write_text("> Fee changed by -$5 and +€3\n", encoding="utf-8")
    assert gws.verify_doc(exported, canonical)["verified"] is True
    exported.write_text("> Fee changed by $5 and +€3\n", encoding="utf-8")
    with pytest.raises(gws.GwsError, match="differs from canonical report"):
        gws.verify_doc(exported, canonical)


# --- Review 6241726311 follow-ups ---


@pytest.mark.parametrize(
    ("canonical", "changed"),
    [
        ("Margin impact: -$5 million", "Margin impact: -€5 million"),
        (
            "Margin impact: \u2212\u20ac\u00a05 million",
            "Margin impact: +\u20ac\u00a05 million",
        ),
        ("Fee: $ 5", "Fee: 5"),
    ],
)
def test_verify_doc_keeps_currency_and_spaced_signs(
    tmp_path: Path, canonical: str, changed: str
) -> None:
    expected = tmp_path / "report.md"
    expected.write_text(f"> {canonical}\n", encoding="utf-8")
    exported = tmp_path / "export.md"
    exported.write_text(f"> {canonical}\n", encoding="utf-8")
    assert gws.verify_doc(exported, expected)["verified"] is True
    exported.write_text(f"> {changed}\n", encoding="utf-8")
    with pytest.raises(gws.GwsError, match="differs from canonical report"):
        gws.verify_doc(exported, expected)


@pytest.mark.parametrize(
    "record",
    [
        "internal/state/baselines/page2.json",
        "internal/state/observations/page2.json",
    ],
)
def test_pack_and_restore_refuse_a_lost_baseline_snapshot(
    tmp_path: Path, record: str
) -> None:
    ws = _workspace(tmp_path)
    path = ws / record
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"target_id": "page2", "pending_baseline_sha256": "a" * 64})
    )
    with pytest.raises(gws.GwsError, match="snapshot is missing for page2"):
        gws.pack(ws, GENERATION, tmp_path / "stage")
    files = [
        _item("internal/state/snapshots/page.txt", mtime_ns=1_700_000_000_000_000_000),
        _item(record, path.read_text()),
    ]
    snapshot, name = _named(tmp_path, _gzip(_state(files)))
    with pytest.raises(gws.GwsError, match="snapshot is missing for page2"):
        gws.restore(snapshot, name, tmp_path / "restored")


def test_pack_accepts_observations_without_a_baseline_digest(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    observations = ws / "internal/state/observations"
    observations.mkdir(parents=True)
    (observations / "fresh.json").write_text(json.dumps({"baseline_sha256": None}))
    (observations / "broken.json").write_text("{")
    (observations / "page.json").write_text(json.dumps({"baseline_sha256": "a" * 64}))
    assert gws.pack(ws, GENERATION, tmp_path / "stage")["name"]


def test_prior_report_recognizes_a_copy_uploaded_before_coverage(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    (root / "internal/state").mkdir(parents=True)
    report = root / "output/report/20261001T000000Z-deadbeef.md"
    report.parent.mkdir(parents=True)
    report.write_text("# Web Update Report\n\nAlpha changed: -$5.\n")
    uploaded = tmp_path / "uploaded.md"
    uploaded.write_bytes(report.read_bytes())
    workspace.close_run(root, run_id="20261001T000000Z-deadbeef")
    with pytest.raises(gws.GwsError, match="size mismatch"):
        gws.verify_download(uploaded, expected=report)
    assert gws.prior_report(uploaded, report)["prior_version"] is True
    edited = tmp_path / "edited.md"
    edited.write_text("# Web Update Report\n\nAlpha changed: +$5.\n")
    assert gws.prior_report(edited, report)["prior_version"] is False
    # Trailing bytes are part of the identity: only the exact earlier
    # rendering, ending in one newline, matches.
    for suffix in (b"", b"\n", b" \n", b"\r\n"):
        variant = tmp_path / "variant.md"
        variant.write_bytes(uploaded.read_bytes().rstrip(b"\n") + suffix)
        assert gws.prior_report(variant, report)["prior_version"] is (suffix == b"\n")
    assert gws.prior_report(report, uploaded) == {"prior_version": False}


def test_prior_report_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = tmp_path / "report.md"
    report.write_text(f"# R\n\n{gws.COVERAGE_START}\nx\n")
    copy = tmp_path / "copy.md"
    copy.write_text("# R\n")
    result = _run(
        monkeypatch,
        capsys,
        "prior-report",
        "--file",
        str(copy),
        "--expected",
        str(report),
    )
    assert result == {"prior_version": True}
