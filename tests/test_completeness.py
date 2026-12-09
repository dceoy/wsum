"""Fail-closed observation, run-coverage, baseline and report-evidence rules."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import NoReturn, cast

import monitor
import pytest
import workspace
from workspace import WorkspaceError, check, close_run, finalize, record_failure

_A = "https://a.example/"
_B = "https://b.example/"
_GAMMA = "https://c.example/"


def _fail(*_args: object) -> NoReturn:
    raise OSError


def _other_bytes(*_args: object) -> bytes:
    return b"other"


def _targets(root: Path, rows: str | None = None) -> Path:
    path = root / "targets.csv"
    path.write_text(
        "name,url,enabled\n" + (rows or f"Alpha,{_A},true\nBeta,{_B},true\n"),
        encoding="utf-8",
    )
    return path


def _ids(targets: Path) -> dict[str, str]:
    return {
        str(target["url"]): str(target["target_id"])
        for target in workspace.load_targets(targets)
    }


def _check(root: Path, targets: Path) -> str:
    return str(check(root, targets, agent_fetch=True)["run_id"])


def _ingest(
    root: Path,
    targets: Path,
    target_id: str,
    run_id: str,
    text: str,
    *,
    links: object = None,
    fidelity: str = "verbatim",
    link_depth: int = 0,
) -> dict[str, object]:
    page = root / "page.txt"
    page.write_text(text, encoding="utf-8")
    links_path = None
    if links is not None:
        links_path = root / "links.json"
        links_path.write_text(json.dumps(links), encoding="utf-8")
    return workspace.ingest_agent_fetch(
        root,
        targets,
        target_id=target_id,
        run_id=run_id,
        input_path=page,
        links_path=links_path,
        link_depth=link_depth,
        linked_documents_path=root / "manifest.json" if link_depth else None,
        fidelity=fidelity,
    )


def _state(root: Path) -> Path:
    return root / "internal" / "state"


def _manifest(root: Path, run_id: str) -> dict[str, object]:
    return cast("dict[str, object]", workspace._read_run_manifest(_state(root), run_id))


def _outcomes(root: Path, run_id: str) -> dict[str, object]:
    targets = cast("dict[str, dict[str, object]]", _manifest(root, run_id)["targets"])
    return {target_id: entry["outcome"] for target_id, entry in targets.items()}


def _baselines(root: Path, targets: Path) -> str:
    run_id = _check(root, targets)
    for target_id in _ids(targets).values():
        _ingest(root, targets, target_id, run_id, "Limit is 10.\n")
    assert close_run(root, run_id=run_id)["action"] == "run_closed"
    return run_id


# --- Finding 1: partial or link-incomplete fetches are not observations ---


def test_partial_fetch_records_no_baseline_or_observation(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    run_id = _check(tmp_path, targets)

    result = _ingest(
        tmp_path, targets, target_id, run_id, "Summary.\n", fidelity="partial"
    )

    assert result["action"] == "fetch_incomplete"
    assert result["reason"] == "partial_fetch"
    assert not (_state(tmp_path) / "snapshots" / f"{target_id}.txt").exists()
    assert workspace.observation_status(tmp_path)["targets"] == []
    assert _outcomes(tmp_path, run_id)[target_id] == {
        "action": "fetch_incomplete",
        "reason": "partial_fetch",
    }


def test_partial_fetch_cannot_report_unchanged(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    _baselines(tmp_path, targets)
    run_id = _check(tmp_path, targets)

    result = _ingest(
        tmp_path, targets, target_id, run_id, "Limit is 10.\n", fidelity="partial"
    )

    assert result["action"] == "fetch_incomplete"
    assert workspace.observation_status(tmp_path, target_id=target_id)[
        "last_checked_at"
    ]


def test_observed_outcome_is_not_downgraded(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    run_id = _check(tmp_path, targets)
    assert _ingest(tmp_path, targets, target_id, run_id, "Text.\n")["action"] == (
        "baseline_created"
    )

    _ingest(tmp_path, targets, target_id, run_id, "Text.\n", fidelity="partial")
    record_failure(tmp_path, run_id=run_id, target_id=target_id, reason="late")

    assert _outcomes(tmp_path, run_id)[target_id] == {"action": "baseline_created"}


def test_ingest_rejects_unknown_fidelity(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    run_id = _check(tmp_path, targets)
    with pytest.raises(WorkspaceError, match="fidelity"):
        _ingest(tmp_path, targets, _ids(targets)[_A], run_id, "x\n", fidelity="maybe")


# --- Finding 2: a run is publishable only when every target is accounted for ---


def test_interrupted_run_stays_open_until_each_target_is_terminal(
    tmp_path: Path,
) -> None:
    targets = _targets(tmp_path)
    ids = _ids(targets)
    _baselines(tmp_path, targets)
    run_id = _check(tmp_path, targets)
    review = _ingest(tmp_path, targets, ids[_A], run_id, "Limit is 5.\n")
    assert review["action"] == "review"
    finalize(
        tmp_path,
        {
            "target_id": ids[_A],
            "revision": review["revision"],
            "material": True,
            "report": f"## Alpha\n\nLimit lowered ({_A}).\n\n> Limit is 5.\n",
            "evidence": ["Limit is 5."],
        },
    )

    incomplete = close_run(tmp_path, run_id=run_id)
    assert incomplete == {
        "action": "run_incomplete",
        "run_id": run_id,
        "missing": [ids[_B]],
        "pending": [],
        "blocked": 0,
    }

    recorded = record_failure(
        tmp_path, run_id=run_id, target_id=ids[_B], reason="fetch timed out"
    )
    assert recorded["outcome"] == {"action": "error", "reason": "fetch timed out"}
    closed = close_run(tmp_path, run_id=run_id)

    assert closed["action"] == "run_closed"
    assert closed["not_observed"] == [
        {
            "target_id": ids[_B],
            "name": "Beta",
            "action": "error",
            "reason": "fetch timed out",
        }
    ]
    report = Path(str(closed["report_path"])).read_text(encoding="utf-8")
    assert "## Targets not observed in this run" in report
    assert "- Beta (error: fetch timed out)" in report
    assert not (_state(tmp_path) / "runs" / f"{run_id}.json").exists()
    assert close_run(tmp_path, run_id=run_id) == {**closed, "not_observed": []}
    assert Path(str(closed["report_path"])).read_text(encoding="utf-8") == report
    with pytest.raises(WorkspaceError, match="no open manifest"):
        _ingest(tmp_path, targets, ids[_B], run_id, "Limit is 10.\n")


def test_close_run_waits_for_pending_reviews(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    _baselines(tmp_path, targets)
    run_id = _check(tmp_path, targets)
    _ingest(tmp_path, targets, target_id, run_id, "Limit is 5.\n")

    result = close_run(tmp_path, run_id=run_id)

    assert result["action"] == "run_incomplete"
    assert result["pending"] == [target_id]


def test_later_check_supersedes_or_removes_open_targets(tmp_path: Path) -> None:
    targets = _targets(
        tmp_path, f"Alpha,{_A},true\nBeta,{_B},true\nGamma,{_GAMMA},true\n"
    )
    ids = _ids(targets)
    _baselines(tmp_path, targets)
    first = _check(tmp_path, targets)
    review = _ingest(tmp_path, targets, ids[_GAMMA], first, "Limit is 5.\n")
    assert review["action"] == "review"
    _targets(tmp_path, f"Alpha,{_A},true\nGamma,{_GAMMA},true\n")
    second = _check(tmp_path, targets)

    # The pending review keeps the first run open, so its outcomes stay visible.
    assert _outcomes(tmp_path, first) == {
        ids[_A]: {"action": "superseded", "reason": f"requested again by run {second}"},
        ids[_B]: {"action": "removed"},
        ids[_GAMMA]: {"action": "review"},
    }
    # Discarding drops the change undecided, so coverage must not claim it.
    workspace.discard_pending(tmp_path, ids[_GAMMA])
    closed = close_run(tmp_path, run_id=first)
    assert closed["report_path"] is None
    assert {
        str(item["target_id"]): item["action"]
        for item in cast("list[dict[str, object]]", closed["not_observed"])
    } == {ids[_A]: "superseded", ids[_B]: "removed", ids[_GAMMA]: "discarded"}


def test_close_run_without_manifest_or_report(tmp_path: Path) -> None:
    _state(tmp_path).mkdir(parents=True)
    result = close_run(tmp_path, run_id="20261001T000000Z-deadbeef")
    assert result == {
        "action": "run_closed",
        "run_id": "20261001T000000Z-deadbeef",
        "coverage": "none",
        "not_observed": [],
        "report_path": None,
    }


def test_close_run_reports_existing_report_without_gaps(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    _baselines(tmp_path, targets)
    run_id = _check(tmp_path, targets)
    review = _ingest(tmp_path, targets, target_id, run_id, "Limit is 5.\n")
    finalize(
        tmp_path,
        {
            "target_id": target_id,
            "revision": review["revision"],
            "material": True,
            "report": f"## Alpha\n\n{_A}\n\n> Limit is 5.\n",
            "evidence": ["Limit is 5."],
        },
    )

    closed = close_run(tmp_path, run_id=run_id)

    assert closed["not_observed"] == []
    report = Path(str(closed["report_path"])).read_text(encoding="utf-8")
    assert "not observed" not in report


def test_close_run_replaces_an_interrupted_coverage_section(tmp_path: Path) -> None:
    report_dir = tmp_path / "output" / "report"
    report_dir.mkdir(parents=True)
    report = report_dir / "20261001T000000Z-deadbeef.md"
    report.write_text(
        "# Report\n\n<!-- wsum:coverage:start -->\nold\n<!-- wsum:coverage:end -->\n"
    )
    section = workspace._coverage_section([{"name": "Beta", "action": "removed"}])
    workspace._write_coverage(tmp_path, "20261001T000000Z-deadbeef", section)
    text = report.read_text()
    workspace._write_coverage(tmp_path, "20261001T000000Z-deadbeef", section)
    assert report.read_text() == text
    assert "old" not in text
    assert text.count("wsum:coverage:start") == 1
    report.write_text("# Report\n\n<!-- wsum:coverage:start -->\nbroken\n")
    with pytest.raises(WorkspaceError, match="coverage"):
        workspace._write_coverage(tmp_path, "20261001T000000Z-deadbeef", section)


@pytest.mark.parametrize("stage", ["replace", "fsync", "readback"])
def test_coverage_write_failures_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    report_dir = tmp_path / "output" / "report"
    report_dir.mkdir(parents=True)
    (report_dir / "20261001T000000Z-deadbeef.md").write_text("# Report\n")
    if stage == "replace":
        monkeypatch.setattr(Path, "replace", _fail)
    elif stage == "fsync":
        monkeypatch.setattr(
            workspace,
            "_fsync_directory",
            _fail,
        )
    else:
        monkeypatch.setattr(workspace, "_read_text_bytes", _other_bytes)
    with pytest.raises(WorkspaceError):
        workspace._write_coverage(
            tmp_path, "20261001T000000Z-deadbeef", "<!-- wsum:coverage:start -->"
        )


def test_ingest_requires_a_run_requesting_the_target(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    _state(tmp_path).mkdir(parents=True)
    with pytest.raises(WorkspaceError, match="no open manifest"):
        _ingest(tmp_path, targets, target_id, "20261001T000000Z-deadbeef", "x\n")
    run_id = _check(tmp_path, targets)
    _targets(tmp_path, f"Alpha,{_A},true\nBeta,{_B},true\n")
    with pytest.raises(WorkspaceError, match="not requested"):
        _ingest(tmp_path, targets, _ids(targets)[_B], run_id, "x\n")


def test_record_failure_requires_a_reason(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    run_id = _check(tmp_path, targets)
    with pytest.raises(WorkspaceError, match="reason"):
        record_failure(tmp_path, run_id=run_id, target_id=_ids(targets)[_A], reason=" ")


def test_record_failure_truncates_long_reasons(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    run_id = _check(tmp_path, targets)
    result = record_failure(
        tmp_path, run_id=run_id, target_id=target_id, reason="x" * 900
    )
    assert len(cast("dict[str, str]", result["outcome"])["reason"]) == 500


@pytest.mark.parametrize(
    ("top", "entry"),
    [
        ({"schema": "other"}, None),
        ({"extra": 1}, None),
        ({"targets": "none"}, None),
        (None, ("!bad", {"name": "x", "outcome": None})),
        (None, ("x", "entry")),
        (None, ("x", {"name": 1, "outcome": None})),
        (None, ("x", {"name": "x", "outcome": "done"})),
        (None, ("x", {"name": "x", "outcome": {"action": "odd"}})),
        (None, ("x", {"name": "x", "outcome": {"action": "error", "reason": 1}})),
    ],
)
def test_invalid_run_manifest_fails_closed(
    tmp_path: Path,
    top: dict[str, object] | None,
    entry: tuple[str, object] | None,
) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    run_id = _check(tmp_path, targets)
    path = _state(tmp_path) / "runs" / f"{run_id}.json"
    manifest = cast("dict[str, object]", json.loads(path.read_text()))
    if top is not None:
        manifest.update(top)
    if entry is not None:
        cast("dict[str, object]", manifest["targets"])[entry[0]] = entry[1]
    path.write_text(json.dumps(manifest))
    with pytest.raises(WorkspaceError, match="invalid"):
        close_run(tmp_path, run_id=run_id)


@pytest.mark.parametrize("content", [b"", b"{", b"[]"])
def test_unreadable_run_manifest_fails_closed(tmp_path: Path, content: bytes) -> None:
    runs = _state(tmp_path) / "runs"
    runs.mkdir(parents=True)
    (runs / "20261001T000000Z-deadbeef.json").write_bytes(content)
    with pytest.raises(WorkspaceError, match="run manifest"):
        close_run(tmp_path, run_id="20261001T000000Z-deadbeef")


def test_run_directory_rejects_symlinks_and_foreign_entries(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    _check(tmp_path, targets)
    runs = _state(tmp_path) / "runs"
    (runs / ".x.tmp").write_text("")
    _check(tmp_path, targets)
    (runs / "notes.txt").write_text("")
    with pytest.raises(WorkspaceError, match="unexpected run"):
        _check(tmp_path, targets)
    (runs / "notes.txt").unlink()
    link = runs / "20261001T000000Z-deadbeef.json"
    link.symlink_to(runs / ".x.tmp")
    with pytest.raises(WorkspaceError, match="unsafe"):
        _check(tmp_path, targets)
    link.unlink()
    moved = _state(tmp_path) / "runs-real"
    runs.rename(moved)
    runs.symlink_to(moved)
    with pytest.raises(WorkspaceError, match="non-symlink"):
        _check(tmp_path, targets)


def test_cli_record_failure_and_close_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    run_id = _check(tmp_path, targets)
    base = ["--workspace", str(tmp_path)]
    assert (
        workspace.main([
            *base,
            "record-failure",
            "--run-id",
            run_id,
            "--target-id",
            target_id,
            "--reason",
            "refused",
        ])
        == 0
    )
    assert workspace.main([*base, "close-run", "--run-id", run_id]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert json.loads(lines[0])["outcome"] == {"action": "error", "reason": "refused"}
    assert json.loads(lines[1])["action"] == "run_closed"


# --- Finding 3: a lost accepted baseline is never re-created silently ---


def test_missing_registered_baseline_fails_closed(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    _baselines(tmp_path, targets)
    (_state(tmp_path) / "snapshots" / f"{target_id}.txt").unlink()
    run_id = _check(tmp_path, targets)

    with pytest.raises(WorkspaceError, match="baseline snapshot is missing"):
        _ingest(tmp_path, targets, target_id, run_id, "Limit is 5.\n")
    assert not (_state(tmp_path) / "snapshots" / f"{target_id}.txt").exists()


def test_existing_snapshot_is_adopted_into_the_registry(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    snapshots = _state(tmp_path) / "snapshots"
    snapshots.mkdir(parents=True)
    (snapshots / f"{target_id}.txt").write_text("Limit is 10.\n")
    run_id = _check(tmp_path, targets)

    _ingest(tmp_path, targets, target_id, run_id, "Limit is 10.\n")

    assert workspace._baseline_registered(_state(tmp_path), target_id)


def test_baseline_record_must_be_a_regular_file(tmp_path: Path) -> None:
    baselines = _state(tmp_path) / "baselines"
    baselines.mkdir(parents=True)
    (baselines / "x.json").mkdir()
    with pytest.raises(WorkspaceError, match="baseline record is unsafe"):
        workspace._baseline_registered(_state(tmp_path), "x")


def test_state_json_write_failures_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path.joinpath("dir").mkdir()
    path = tmp_path / "dir" / "x.json"
    monkeypatch.setattr(
        workspace,
        "_fsync_directory",
        _fail,
    )
    with pytest.raises(WorkspaceError, match="cannot fsync x directory"):
        workspace._write_state_json(path, {}, "x")
    monkeypatch.setattr(Path, "replace", _fail)
    with pytest.raises(WorkspaceError, match="cannot persist x"):
        workspace._write_state_json(path, {}, "x")


# --- Finding 5: labelled links keep their destination ---


def _labelled(text_a: str, text_b: str) -> list[dict[str, str]]:
    return [
        {"url": "https://a.example/current", "text": text_a},
        {"url": "https://a.example/archive", "text": text_b},
    ]


def test_swapped_link_destinations_are_a_change(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    page = "Current release\nArchived release\n"
    run_id = _check(tmp_path, targets)
    _ingest(
        tmp_path,
        targets,
        target_id,
        run_id,
        page,
        links=_labelled("Current release", "Archived release"),
    )
    run_id = _check(tmp_path, targets)
    same = _ingest(
        tmp_path,
        targets,
        target_id,
        run_id,
        page,
        links=list(reversed(_labelled("Current release", "Archived release"))),
    )
    assert same["action"] == "unchanged"
    run_id = _check(tmp_path, targets)
    swapped = _ingest(
        tmp_path,
        targets,
        target_id,
        run_id,
        page,
        links=_labelled("Archived release", "Current release"),
    )
    assert swapped["action"] == "review"


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"url": _A}, "invalid entry"),
        ({"url": _A, "text": 1}, "invalid entry"),
        ({"url": _A, "text": "x", "extra": 1}, "invalid entry"),
        ({"url": _A, "text": "x" * 1001}, "oversized label"),
    ],
)
def test_invalid_labelled_links_are_rejected(
    tmp_path: Path, entry: object, message: str
) -> None:
    path = tmp_path / "links.json"
    path.write_text(json.dumps([entry]))
    with pytest.raises(monitor.MonitorError, match=message):
        monitor._read_navigation_entries(path)


def test_labels_normalize_and_urls_deduplicate(tmp_path: Path) -> None:
    path = tmp_path / "links.json"
    path.write_text(
        json.dumps([
            {"url": _A, "text": "  Current\n release "},
            {"url": _A, "text": "   "},
            {"url": _A, "text": "Other"},
            _A,
        ])
    )
    assert monitor._read_navigation_entries(path) == [
        (_A, "Current release"),
        (_A, None),
        (_A, "Other"),
    ]
    assert monitor._read_navigation_links(path) == [_A]


# --- Finding 6: material reports cite the URL and quote retained evidence ---


def _review(root: Path) -> tuple[str, str]:
    targets = _targets(root, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    _baselines(root, targets)
    run_id = _check(root, targets)
    review = _ingest(root, targets, target_id, run_id, "Limit is 5.\n")
    return target_id, str(review["revision"])


@pytest.mark.parametrize(
    ("report", "evidence", "message"),
    [
        ("## A\n\nThe limit increased to 15.\n", ["Limit is 5."], "cite"),
        (
            f"## A\n\n{_A}\n\n> Limit is 15.\n",
            ["Limit is 15."],
            "is not added text",
        ),
        (f"## A\n\n{_A} limit increased.\n", ["Limit is 5."], "must quote"),
    ],
)
def test_material_report_must_be_bound_to_evidence(
    tmp_path: Path, report: str, evidence: list[str], message: str
) -> None:
    target_id, revision = _review(tmp_path)
    decision = {
        "target_id": target_id,
        "revision": revision,
        "material": True,
        "report": report,
        "evidence": evidence,
    }
    with pytest.raises(WorkspaceError, match=message):
        finalize(tmp_path, decision)
    assert workspace.pending_reviews(tmp_path)["reviews"]


@pytest.mark.parametrize(
    ("evidence", "message"),
    [
        (None, "evidence excerpts"),
        ([], "evidence excerpts"),
        (["x"] * 21, "evidence excerpts"),
        ([1], "short non-blank"),
        (["   "], "short non-blank"),
        (["x" * 2001], "short non-blank"),
    ],
)
def test_material_decision_requires_valid_evidence(
    evidence: object, message: str
) -> None:
    payload: dict[str, object] = {
        "target_id": "example",
        "revision": "a" * 32,
        "material": True,
        "report": "## A\n",
    }
    if evidence is not None:
        payload["evidence"] = evidence
    with pytest.raises(WorkspaceError, match=message):
        workspace._validate_decision(payload)


def test_non_material_decision_takes_no_evidence() -> None:
    with pytest.raises(WorkspaceError, match="no evidence"):
        workspace._validate_decision({
            "target_id": "example",
            "revision": "a" * 32,
            "material": False,
            "evidence": ["x"],
        })


def test_report_rejects_any_reserved_marker() -> None:
    with pytest.raises(WorkspaceError, match="reserved"):
        workspace._render_run_report(
            "20261001T000000Z-deadbeef", "x", "<!-- wsum:coverage:start -->", None
        )


def test_linked_document_text_counts_as_evidence() -> None:
    pending = {
        "url": _A,
        "diff": "--- previous\n+++ current\n context\n@@ -1 +1 @@\n+[a:href:x]",
        "link_review": {
            "documents": [
                {"url": _B, "error": "refused"},
                {
                    "url": _B,
                    "source_url": _B,
                    "text": "Release   notes\nfor v2",
                    "truncated": False,
                    "fidelity": "verbatim",
                },
            ],
            "omitted": 0,
            "incomplete": True,
        },
    }
    workspace._check_report_evidence(
        pending,
        f"## A\n\n{_A}\n\n> Release notes for v2\n",
        ["Release notes for v2"],
        candidate=b"context\n",
        baseline=b"context\n",
    )
    with pytest.raises(WorkspaceError, match="is not added text"):
        workspace._check_report_evidence(
            pending,
            f"{_A} context",
            ["context"],
            candidate=b"context\n",
            baseline=b"context\n",
        )


def test_report_fsync_failure_after_coverage_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report_dir = tmp_path / "output" / "report"
    report_dir.mkdir(parents=True)
    (report_dir / "20261001T000000Z-deadbeef.md").write_text("# Report\n")
    original = workspace._fsync_directory

    def fsync(path: Path) -> None:
        if path == report_dir:
            raise OSError
        original(path)

    monkeypatch.setattr(workspace, "_fsync_directory", fsync)
    with pytest.raises(WorkspaceError, match="cannot fsync report directory"):
        workspace._write_coverage(
            tmp_path, "20261001T000000Z-deadbeef", "<!-- wsum:coverage:start -->"
        )


def test_unknown_run_and_pending_targets_stay_open(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    run_id = _check(tmp_path, targets)
    assert (
        workspace._read_run_manifest(_state(tmp_path), "20261001T000000Z-deadbeef")
        is None
    )
    workspace._reconcile_open_runs(_state(tmp_path), {target_id}, set(), run_id)
    assert _outcomes(tmp_path, run_id) == {target_id: None}


def test_unlabelled_baseline_upgrades_without_a_review(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    page = "Current release\nArchived release\n"
    run_id = _check(tmp_path, targets)
    _ingest(
        tmp_path,
        targets,
        target_id,
        run_id,
        page,
        links=["https://a.example/current", "https://a.example/archive"],
    )
    snapshot = _state(tmp_path) / "snapshots" / f"{target_id}.txt"
    assert ":label:" not in snapshot.read_text()

    run_id = _check(tmp_path, targets)
    upgraded = _ingest(
        tmp_path,
        targets,
        target_id,
        run_id,
        page,
        links=_labelled("Current release", "Archived release"),
    )
    assert upgraded["action"] == "unchanged"
    assert ":label:" in snapshot.read_text()

    run_id = _check(tmp_path, targets)
    swapped = _ingest(
        tmp_path,
        targets,
        target_id,
        run_id,
        page,
        links=_labelled("Archived release", "Current release"),
    )
    assert swapped["action"] == "review"


def test_change_against_unlabelled_baseline_diffs_without_label_noise() -> None:
    current = "Body two\n[a:href:sha256:" + "a" * 64 + ":label:sha256:" + "b" * 64 + "]"
    previous = "Body one\n[a:href:sha256:" + "a" * 64 + "]"
    result = monitor.compare_text(
        current, previous, max_diff_lines=50, compare_navigation_markers=True
    )
    assert result["status"] == "changed"
    assert ":label:" not in str(result["diff"])
    assert "baseline_upgrade" not in result


def test_label_upgrade_conflict_keeps_the_baseline(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target = workspace.load_targets(targets)[0]
    state = _state(tmp_path)
    snapshots = state / "snapshots"
    snapshots.mkdir(parents=True)
    (snapshots / f"{target['target_id']}.txt").write_text("other\n")
    result = workspace._handle_monitor_result(
        state,
        target,
        {
            "status": "unchanged",
            "baseline_upgrade": True,
            "sha256": hashlib.sha256(b"x").hexdigest(),
            "previous_sha256": "d" * 64,
        },
        "20261001T000000Z-deadbeef",
        candidate_data=b"x",
    )
    assert result["action"] == "snapshot_conflict"


def test_close_run_reports_manifest_removal_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    run_id = _check(tmp_path, targets)
    record_failure(tmp_path, run_id=run_id, target_id=_ids(targets)[_A], reason="x")
    monkeypatch.setattr(Path, "unlink", _fail)
    with pytest.raises(WorkspaceError, match="cannot remove run manifest"):
        close_run(tmp_path, run_id=run_id)


def test_check_closes_resolved_runs_without_reports(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    runs = _state(tmp_path) / "runs"
    run_id = ""
    for _ in range(3):
        run_id = _check(tmp_path, targets)
        _ingest(tmp_path, targets, target_id, run_id, "Limit is 10.\n")
    assert [path.name for path in runs.iterdir()] == [f"{run_id}.json"]
    _check(tmp_path, targets)
    assert len(list(runs.iterdir())) == 1


# --- Review 6240077097 follow-ups ---


def test_handed_off_target_rejects_ingest_into_the_old_run(tmp_path: Path) -> None:
    targets = _targets(tmp_path)
    ids = _ids(targets)
    _baselines(tmp_path, targets)
    first = _check(tmp_path, targets)
    # A pending review keeps the first run open after the next check.
    assert (
        _ingest(tmp_path, targets, ids[_B], first, "Limit is 5.\n")["action"]
        == "review"
    )
    second = _check(tmp_path, targets)
    with pytest.raises(WorkspaceError, match="superseded in this run"):
        _ingest(tmp_path, targets, ids[_A], first, "Limit is 5.\n")
    unchanged = _ingest(tmp_path, targets, ids[_A], second, "Limit is 10.\n")
    assert unchanged["action"] == "unchanged"


def test_close_run_marks_a_legacy_report_as_unrecorded(tmp_path: Path) -> None:
    _state(tmp_path).mkdir(parents=True)
    report_dir = tmp_path / "output" / "report"
    report_dir.mkdir(parents=True)
    report = report_dir / "20261001T000000Z-deadbeef.md"
    report.write_text("# Report\n")
    result = close_run(tmp_path, run_id="20261001T000000Z-deadbeef")
    assert result["coverage"] == "unrecorded"
    assert "## Run coverage not recorded" in report.read_text()
    again = close_run(tmp_path, run_id="20261001T000000Z-deadbeef")
    assert again["coverage"] == "unrecorded"
    assert report.read_text().count("## Run coverage not recorded") == 1


def test_all_observed_coverage_is_stated() -> None:
    section = workspace._coverage_section([], 3)
    assert "All 3 targets this run requested were observed." in section


def test_partial_linked_document_is_not_quotable() -> None:
    with pytest.raises(monitor.MonitorError, match="partial"):
        workspace._agent_linked_document(
            _B,
            {
                "url": _B,
                "input": "x",
                "content_type": "text/plain",
                "fidelity": "partial",
            },
            max_bytes=1024,
            links=None,
        )


def test_removed_text_must_be_quoted_with_prefix() -> None:
    pending = {"url": _A, "diff": "--- previous\n+++ current\n-Old limit\n+New limit"}
    report = f"{_A}\n\n> Removed: Old limit\n\n> New limit\n"
    workspace._check_report_evidence(
        pending,
        report,
        ["Removed: Old limit", "New limit"],
        candidate=b"New limit\n",
        baseline=b"Old limit\n",
    )
    with pytest.raises(WorkspaceError, match="is not added text"):
        workspace._check_report_evidence(
            pending,
            f"{_A} Old limit",
            ["Old limit"],
            candidate=b"New limit\n",
            baseline=b"Old limit\n",
        )
    with pytest.raises(WorkspaceError, match="is not removed text"):
        workspace._check_report_evidence(
            pending,
            f"{_A} Removed: New limit",
            ["Removed: New limit"],
            candidate=b"New limit\n",
            baseline=b"Old limit\n",
        )


def test_omitted_diff_falls_back_to_candidate_and_baseline() -> None:
    pending = {"url": _A, "diff": "(diff omitted: too large)"}
    report = f"{_A}\n\n> Limit is 5.\n\n> Removed: Limit is 10.\n"
    workspace._check_report_evidence(
        pending,
        report,
        ["Limit is 5.", "Removed: Limit is 10."],
        candidate=b"Limit is 5.\n",
        baseline=b"Limit is 10.\n",
    )
    with pytest.raises(WorkspaceError, match="removed text"):
        workspace._check_report_evidence(
            pending,
            report,
            ["Removed: Limit is 10."],
            candidate=b"Limit is 5.\n",
            baseline=b"",
        )


def test_repeated_link_labels_are_bound_to_their_occurrence(tmp_path: Path) -> None:
    path = tmp_path / "links.json"
    path.write_text(
        json.dumps([
            {"url": "https://a.example/one", "text": "Download"},
            {"url": "https://a.example/two", "text": "Download"},
        ]),
        encoding="utf-8",
    )
    entries = monitor._read_navigation_entries(path)
    assert entries == [
        ("https://a.example/one", "Download"),
        ("https://a.example/two", "Download\n#2"),
    ]


def test_lost_legacy_baseline_with_an_observation_fails_closed(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    _baselines(tmp_path, targets)
    (_state(tmp_path) / "snapshots" / f"{target_id}.txt").unlink()
    (_state(tmp_path) / "baselines" / f"{target_id}.json").unlink()
    run_id = _check(tmp_path, targets)

    with pytest.raises(WorkspaceError, match="baseline snapshot is missing"):
        _ingest(tmp_path, targets, target_id, run_id, "Limit is 5.\n")


def test_localized_change_on_a_long_page_can_be_finalized(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    old = "".join(f"row {index}\n" for index in range(2001))
    run_id = _check(tmp_path, targets)
    _ingest(tmp_path, targets, target_id, run_id, old)
    close_run(tmp_path, run_id=run_id)
    run_id = _check(tmp_path, targets)
    review = _ingest(tmp_path, targets, target_id, run_id, old + "Limit is 5.\n")
    assert review["action"] == "review"
    assert review["diff_truncated"] is False
    assert str(workspace._read_pending(_state(tmp_path), target_id)["diff"]) == (
        "--- previous\n+++ current\n@@ -1999,3 +1999,4 @@\n"
        " row 1998\n row 1999\n row 2000\n+Limit is 5."
    )

    result = finalize(
        tmp_path,
        {
            "target_id": target_id,
            "revision": review["revision"],
            "material": True,
            "report": f"## Alpha\n\n{_A}\n\n> Limit is 5.\n",
            "evidence": ["Limit is 5."],
        },
    )
    assert result["action"] == "finalized"


# --- Review 6241726311 follow-ups ---


def _long_page(footer: str, *, scattered: str = "") -> str:
    rows = [f"row {index}" for index in range(2001)]
    rows[1000] = "Limit is 5"
    if scattered:
        rows[0] = f"{scattered} first"
        rows[-1] = f"{scattered} last"
    return "\n".join([*rows, footer]) + "\n"


def test_unchanged_passage_cannot_certify_a_change_on_a_huge_diff() -> None:
    old = _long_page("Updated 1 May", scattered="old")
    new = _long_page("Updated 2 May", scattered="new")
    result = monitor.compare_text(new, old, max_diff_lines=50)
    diff = str(result["diff"])
    assert result["diff_truncated"] is True
    assert monitor.LINE_SET_DIFF_NOTICE in diff
    assert "+Updated 2 May" in diff
    assert "-Updated 1 May" in diff
    assert "Limit is 5" not in diff
    pending = {"url": _A, "diff": diff}
    for excerpt in ("Limit is 5", "Removed: Limit is 5"):
        with pytest.raises(WorkspaceError, match=r"is not (added|removed) text"):
            workspace._check_report_evidence(
                pending,
                f"{_A} {excerpt}",
                [excerpt],
                candidate=new.encode(),
                baseline=old.encode(),
            )


def test_stored_omission_notice_uses_the_line_set_difference() -> None:
    old = _long_page("Updated 1 May")
    new = _long_page("Updated 2 May")
    pending = {"url": _A, "diff": "@@ diff omitted: complexity limit exceeded @@"}
    with pytest.raises(WorkspaceError, match="is not added text"):
        workspace._check_report_evidence(
            pending,
            f"{_A} Limit is 5",
            ["Limit is 5"],
            candidate=new.encode(),
            baseline=old.encode(),
        )
    workspace._check_report_evidence(
        pending,
        f"{_A} Updated 2 May. Removed: Updated 1 May",
        ["Updated 2 May", "Removed: Updated 1 May"],
        candidate=new.encode(),
        baseline=old.encode(),
    )


def test_trimmed_diff_matches_the_full_unified_diff() -> None:
    previous = [f"row {index}" for index in range(60)]
    current = list(previous)
    current[30] = "changed"
    current.insert(45, "inserted")
    diff, truncated, bound = monitor._bounded_diff(
        "\n".join(current),
        "\n".join(previous),
        max_diff_lines=500,
        max_diff_bytes=65_536,
    )
    expected = "\n".join(
        monitor.unified_diff(
            previous, current, fromfile="previous", tofile="current", lineterm=""
        )
    )
    assert (diff, truncated, bound) == (expected, False, None)


def _restore_omitted_review(tmp_path: Path) -> tuple[Path, str, str]:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    run_id = _check(tmp_path, targets)
    _ingest(tmp_path, targets, target_id, run_id, _long_page("Updated 1 May"))
    close_run(tmp_path, run_id=run_id)
    run_id = _check(tmp_path, targets)
    review = _ingest(tmp_path, targets, target_id, run_id, _long_page("Updated 2 May"))
    # A review stored by an earlier version kept only the omission notice.
    path, _ = workspace._pending_paths(_state(tmp_path), target_id)
    record = json.loads(path.read_text(encoding="utf-8"))
    record.update({
        "diff": "--- previous\n+++ current\n@@ diff omitted: complexity limit "
        "exceeded @@",
        "diff_truncated": True,
    })
    del record["diff_bound"]
    path.write_text(json.dumps(record), encoding="utf-8")
    return targets, target_id, str(review["revision"])


def test_restored_omitted_review_shows_the_changed_lines(tmp_path: Path) -> None:
    _, target_id, _ = _restore_omitted_review(tmp_path)
    listed = workspace.pending_reviews(tmp_path, target_id=target_id)
    diff = str(cast("list[dict[str, object]]", listed["reviews"])[0]["diff"])
    assert "-Updated 1 May" in diff
    assert "+Updated 2 May" in diff
    assert "Limit is 5" not in diff


def test_truncated_review_can_be_dismissed_with_acknowledgement(
    tmp_path: Path,
) -> None:
    _, target_id, revision = _restore_omitted_review(tmp_path)
    decision: dict[str, object] = {
        "target_id": target_id,
        "revision": revision,
        "material": False,
    }
    assert finalize(tmp_path, decision)["action"] == "manual_review_required"
    for invalid in (False, "yes"):
        with pytest.raises(WorkspaceError, match="accept_truncated"):
            finalize(tmp_path, {**decision, "accept_truncated": invalid})
    with pytest.raises(WorkspaceError, match="accept_truncated"):
        finalize(
            tmp_path,
            {
                **decision,
                "material": True,
                "report": f"{_A} Updated 2 May",
                "evidence": ["Updated 2 May"],
                "accept_truncated": True,
            },
        )
    result = finalize(tmp_path, {**decision, "accept_truncated": True})
    assert result["action"] == "finalized"
    assert workspace.pending_reviews(tmp_path)["reviews"] == []


def test_repeats_are_numbered_before_deduplication(tmp_path: Path) -> None:
    path = tmp_path / "links.json"

    def read(order: str) -> list[tuple[str, str | None]]:
        path.write_text(
            json.dumps([
                {"url": f"https://a.example/{name}", "text": "Download"}
                for name in order
            ]),
            encoding="utf-8",
        )
        return monitor._read_navigation_entries(path)

    assert read("aba") != read("aab")
    assert read("aba") == [
        ("https://a.example/a", "Download"),
        ("https://a.example/b", "Download\n#2"),
        ("https://a.example/a", "Download\n#3"),
    ]


def test_earlier_label_scheme_upgrades_without_a_review(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    links = [
        {"url": "https://a.example/one", "text": "Download"},
        {"url": "https://a.example/two", "text": "Download"},
    ]
    run_id = _check(tmp_path, targets)
    _ingest(tmp_path, targets, target_id, run_id, "Body\n", links=links)
    close_run(tmp_path, run_id=run_id)
    snapshot = _state(tmp_path) / "snapshots" / f"{target_id}.txt"

    # The earlier scheme labelled both links with the bare text digest.
    def digest(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    snapshot.write_text(
        "Body\n"
        + "\n".join(
            f"[a:href:sha256:{digest(link['url'])}:text:sha256:{digest('Download')}]"
            for link in links
        )
        + "\n",
        encoding="utf-8",
    )
    run_id = _check(tmp_path, targets)
    upgraded = _ingest(tmp_path, targets, target_id, run_id, "Body\n", links=links)
    assert upgraded["action"] == "unchanged"
    assert ":label:" in snapshot.read_text()
    assert ":text:" not in snapshot.read_text()


def test_terminal_entry_rejects_a_stale_retry_after_a_newer_run(
    tmp_path: Path,
) -> None:
    targets = _targets(tmp_path)
    ids = _ids(targets)
    _baselines(tmp_path, targets)
    first = _check(tmp_path, targets)
    assert (
        _ingest(tmp_path, targets, ids[_A], first, "Limit is 10.\n")["action"]
        == "unchanged"
    )
    # A pending review for B keeps the first run open.
    assert (
        _ingest(tmp_path, targets, ids[_B], first, "Limit is 5.\n")["action"]
        == "review"
    )
    second = _check(tmp_path, targets)
    assert _outcomes(tmp_path, first)[ids[_A]] == {
        "action": "unchanged",
        "handed_off_to": second,
    }
    with pytest.raises(WorkspaceError, match=f"requested again by run {second}"):
        _ingest(tmp_path, targets, ids[_A], first, "Limit is 10.\n")
    with pytest.raises(WorkspaceError, match="requested again by run"):
        record_failure(tmp_path, run_id=first, target_id=ids[_A], reason="x")
    # Rechecking again does not rewrite the handed-off entry.
    _check(tmp_path, targets)
    assert _outcomes(tmp_path, first)[ids[_A]] == {
        "action": "unchanged",
        "handed_off_to": second,
    }


def test_handed_off_failure_keeps_its_coverage_reason() -> None:
    section = workspace._coverage_section(
        [{"name": "Alpha", "action": "error", "reason": "HTTP 500"}], 1
    )
    assert "- Alpha (error: HTTP 500)" in section


def test_legacy_superseded_reason_is_not_rendered_as_an_observation() -> None:
    section = workspace._coverage_section(
        [
            {
                "name": "Alpha",
                "action": "superseded",
                "reason": "observed by run 20261001T000000Z-deadbeef",
            }
        ],
        1,
    )
    assert "observed by run" not in section
    assert "requested again by run 20261001T000000Z-deadbeef" in section


def test_handed_off_marker_is_validated() -> None:
    with pytest.raises(WorkspaceError, match="run manifest is invalid"):
        workspace._validate_run_outcome({"action": "unchanged", "handed_off_to": "x"})


def test_pending_baseline_digest_without_snapshot_fails_closed(
    tmp_path: Path,
) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    _baselines(tmp_path, targets)
    state = _state(tmp_path)
    record_path = state / "observations" / f"{target_id}.json"
    record = json.loads(record_path.read_text())
    # A pre-registry promotion recorded only its pending digest before the
    # snapshot was lost.
    record.update({
        "pending_baseline_sha256": record["baseline_sha256"],
        "pending_baseline_mtime_ns": record["baseline_mtime_ns"],
        "pending_baseline_updated_at": record["baseline_updated_at"],
        "baseline_sha256": None,
        "baseline_mtime_ns": None,
        "baseline_updated_at": None,
    })
    record_path.write_text(json.dumps(record))
    (state / "snapshots" / f"{target_id}.txt").unlink()
    (state / "baselines" / f"{target_id}.json").unlink()
    run_id = _check(tmp_path, targets)
    with pytest.raises(WorkspaceError, match="baseline snapshot is missing"):
        _ingest(tmp_path, targets, target_id, run_id, "Limit is 5.\n")


def test_linked_text_without_fidelity_is_not_evidence() -> None:
    document = {"url": _B, "source_url": _B, "text": "Paraphrase", "truncated": False}
    pending = {
        "url": _A,
        "diff": "--- previous\n+++ current\n@@ -1 +1 @@\n+New",
        "link_review": {"documents": [document], "omitted": 0, "incomplete": False},
    }
    workspace._validate_link_review(pending["link_review"])
    with pytest.raises(WorkspaceError, match="is not added text"):
        workspace._check_report_evidence(
            pending, f"{_A} Paraphrase", ["Paraphrase"], candidate=b"", baseline=b""
        )
    for fidelity in ("partial", 1):
        with pytest.raises(WorkspaceError, match="pending link review is invalid"):
            workspace._validate_link_review({
                "documents": [{**document, "fidelity": fidelity}],
                "omitted": 0,
                "incomplete": False,
            })


def test_label_upgrade_compares_each_destination_once() -> None:
    destination = "a" * 64

    def marker(kind: str, label: str) -> str:
        return f"[a:href:sha256:{destination}:{kind}:sha256:{label * 64}]"

    previous = f"Body\n[a:href:sha256:{destination}]"
    current = "Body\n" + marker("label", "d") + "\n" + marker("label", "e")
    result = monitor.compare_text(
        current, previous, max_diff_lines=50, compare_navigation_markers=True
    )
    assert result["status"] == "unchanged"
    assert result["baseline_upgrade"] is True


# --- Review 6242657467 follow-ups ---


def _linked_review(tmp_path: Path, documents: list[dict[str, str]]) -> tuple[str, str]:
    """Return a review whose page added a link to ``_B``."""
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    (tmp_path / "manifest.json").write_text("[]", encoding="utf-8")
    run_id = _check(tmp_path, targets)
    _ingest(tmp_path, targets, target_id, run_id, "Body\n", links=[], link_depth=1)
    close_run(tmp_path, run_id=run_id)
    (tmp_path / "manifest.json").write_text(json.dumps(documents), encoding="utf-8")
    run_id = _check(tmp_path, targets)
    review = _ingest(
        tmp_path, targets, target_id, run_id, "Body\n", links=[_B], link_depth=1
    )
    assert review["action"] == "review"
    return target_id, str(review["revision"])


def test_unreadable_child_review_is_kept_or_reported_as_discarded(
    tmp_path: Path,
) -> None:
    target_id, _ = _linked_review(tmp_path, [{"url": _B, "error": "HTTP 404"}])
    run_id = str(workspace._read_pending(_state(tmp_path), target_id)["run_id"])
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    # A later check keeps the pending candidate instead of refetching a page
    # that may have reverted, and the run cannot close without a decision.
    later = check(tmp_path, targets, agent_fetch=True)
    outcomes = cast("list[dict[str, object]]", later["targets"])
    assert [item["action"] for item in outcomes] == ["review"]
    assert close_run(tmp_path, run_id=run_id)["action"] == "run_incomplete"
    # Discarding drops the only captured copy undecided: the result and the
    # run's coverage both name the unread document.
    discarded = workspace.discard_pending(tmp_path, target_id)
    assert discarded["unverified_links"] == [_B]
    closed = close_run(tmp_path, run_id=run_id)
    assert closed["not_observed"] == [
        {
            "target_id": target_id,
            "name": "Alpha",
            "action": "discarded",
            "reason": (
                "the review was discarded undecided; its change was not "
                f"reported; unread linked documents: {_B}"
            ),
        }
    ]


def test_disabled_target_review_and_its_run_coverage_reach_the_caller(
    tmp_path: Path,
) -> None:
    target_id, _ = _linked_review(tmp_path, [{"url": _B, "error": "HTTP 404"}])
    run_id = str(workspace._read_pending(_state(tmp_path), target_id)["run_id"])
    disabled = _targets(tmp_path, f"Alpha,{_A},false\n")
    # Disabling the target never drops the candidate implicitly.
    kept = check(tmp_path, disabled, agent_fetch=True)
    review = cast("list[dict[str, object]]", kept["targets"])[0]
    assert review["action"] == "review"
    assert review["target_inactive"] is True
    assert "closed_runs" not in kept
    assert workspace.discard_pending(tmp_path, target_id)["unverified_links"] == [_B]
    # The next check closes the run without a report and returns its coverage.
    later = check(tmp_path, disabled, agent_fetch=True)
    closed = cast("list[dict[str, object]]", later["closed_runs"])
    assert [item["run_id"] for item in closed] == [run_id]
    assert closed[0]["report_path"] is None
    not_observed = cast("list[dict[str, object]]", closed[0]["not_observed"])
    assert _B in str(not_observed[0]["reason"])


def test_failed_child_needs_its_own_acknowledgement(tmp_path: Path) -> None:
    target_id, revision = _linked_review(tmp_path, [{"url": _B, "error": "HTTP 404"}])
    decision: dict[str, object] = {
        "target_id": target_id,
        "revision": revision,
        "material": False,
    }
    assert finalize(tmp_path, {**decision, "accept_truncated": True}) == {
        "action": "manual_review_required",
        "target_id": target_id,
        "required": ["accept_unverified_links"],
        "unverified_links": [_B],
    }
    assert finalize(tmp_path, {**decision, "accept_unverified_links": True})[
        "required"
    ] == ["accept_truncated"]
    assert workspace.pending_reviews(tmp_path)["reviews"]
    for invalid in (False, "yes"):
        with pytest.raises(WorkspaceError, match="accept_unverified_links"):
            finalize(tmp_path, {**decision, "accept_unverified_links": invalid})
    with pytest.raises(WorkspaceError, match="accept_unverified_links"):
        finalize(
            tmp_path,
            {
                **decision,
                "material": True,
                "report": f"{_A} Body",
                "evidence": ["Body"],
                "accept_unverified_links": True,
            },
        )
    result = finalize(
        tmp_path,
        {**decision, "accept_truncated": True, "accept_unverified_links": True},
    )
    assert result["action"] == "finalized"


def test_legacy_child_of_unknown_fidelity_needs_acknowledgement(
    tmp_path: Path,
) -> None:
    target_id, revision = _linked_review(
        tmp_path,
        [
            {
                "url": _B,
                "input": str(tmp_path / "page.txt"),
                "content_type": "text/plain",
                "fidelity": "verbatim",
            }
        ],
    )
    # An earlier version stored the child without a fidelity declaration.
    path, _ = workspace._pending_paths(_state(tmp_path), target_id)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["diff_truncated"] = False
    record["link_review"] = {
        "documents": [
            {"url": _B, "source_url": _B, "text": "Paraphrase", "truncated": False}
        ],
        "omitted": 0,
        "incomplete": False,
    }
    path.write_text(json.dumps(record), encoding="utf-8")
    decision = {"target_id": target_id, "revision": revision, "material": False}
    assert finalize(tmp_path, decision) == {
        "action": "manual_review_required",
        "target_id": target_id,
        "required": ["accept_unverified_links"],
        "unverified_links": [_B],
    }
    result = finalize(tmp_path, {**decision, "accept_unverified_links": True})
    assert result["action"] == "finalized"


def test_legacy_manifest_rejects_retrying_a_recorded_outcome(tmp_path: Path) -> None:
    targets = _targets(tmp_path)
    ids = _ids(targets)
    _baselines(tmp_path, targets)
    run_id = _check(tmp_path, targets)
    _ingest(tmp_path, targets, ids[_A], run_id, "Limit is 10.\n")
    # An earlier version wrote this manifest; a later run under that version
    # may have advanced A's baseline without marking this entry.
    path = _state(tmp_path) / "runs" / f"{run_id}.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    assert manifest["schema"] == "wsum.run/2"
    manifest["schema"] = "wsum.run/1"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(WorkspaceError, match="earlier version"):
        _ingest(tmp_path, targets, ids[_A], run_id, "Limit is 10.\n")
    # An entry still open can be resolved once.
    recorded = record_failure(tmp_path, run_id=run_id, target_id=ids[_B], reason="x")
    assert recorded["outcome"] == {"action": "error", "reason": "x"}
    with pytest.raises(WorkspaceError, match="earlier version"):
        record_failure(tmp_path, run_id=run_id, target_id=ids[_B], reason="y")
    # A new check hands the target to a run that can be retried.
    newer = _check(tmp_path, targets)
    assert _ingest(tmp_path, targets, ids[_A], newer, "Limit is 10.\n")["action"] == (
        "unchanged"
    )


def _text_scheme(links: list[dict[str, str]]) -> str:
    def digest(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    return "\n".join(
        f"[a:href:sha256:{digest(link['url'])}:text:sha256:{digest(link['text'])}]"
        for link in links
    )


def test_text_scheme_baseline_keeps_its_destination_bindings(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    one, two = "https://a.example/one", "https://a.example/two"
    before = [{"url": one, "text": "Windows"}, {"url": two, "text": "Linux"}]
    after = [{"url": two, "text": "Windows"}, {"url": one, "text": "Linux"}]
    run_id = _check(tmp_path, targets)
    _ingest(tmp_path, targets, target_id, run_id, "Body\n", links=before)
    close_run(tmp_path, run_id=run_id)
    snapshot = _state(tmp_path) / "snapshots" / f"{target_id}.txt"
    snapshot.write_text(f"Body\n{_text_scheme(before)}\n", encoding="utf-8")
    run_id = _check(tmp_path, targets)
    swapped = _ingest(tmp_path, targets, target_id, run_id, "Body\n", links=after)
    assert swapped["action"] == "review"
    assert ":text:" in snapshot.read_text()


def test_text_scheme_needs_its_own_rendering_to_upgrade() -> None:
    links = [{"url": "https://a.example/one", "text": "Download"}]
    previous = f"Body\n{_text_scheme(links)}"
    current = previous.replace(":text:", ":label:")
    result = monitor.compare_text(
        current, previous, max_diff_lines=50, compare_navigation_markers=True
    )
    assert result["status"] == "changed"
    upgraded = monitor.compare_text(
        current,
        previous,
        max_diff_lines=50,
        compare_navigation_markers=True,
        text_scheme_currents=[previous],
    )
    assert upgraded["status"] == "unchanged"
    assert upgraded["baseline_upgrade"] is True


def test_quoted_unrecorded_heading_does_not_flip_recorded_coverage(
    tmp_path: Path,
) -> None:
    _state(tmp_path).mkdir(parents=True)
    report_dir = tmp_path / "output" / "report"
    report_dir.mkdir(parents=True)
    report = report_dir / "20261001T000000Z-deadbeef.md"
    report.write_text(
        "# Report\n\n> ## Run coverage not recorded\n\n"
        + workspace._coverage_section([], 1)
        + "\n"
    )
    result = close_run(tmp_path, run_id="20261001T000000Z-deadbeef")
    assert result["coverage"] == "recorded"
    report.write_text(f"# Report\n\n{workspace._COVERAGE_START}\n")
    with pytest.raises(WorkspaceError, match="invalid coverage section"):
        close_run(tmp_path, run_id="20261001T000000Z-deadbeef")


def _evidence(
    excerpts: list[str], candidate: str, baseline: str, diff: str = "@@ x @@"
) -> None:
    workspace._check_report_evidence(
        {"url": _A, "diff": diff},
        f"{_A}\n\n" + "\n\n".join(f"> {excerpt}" for excerpt in excerpts),
        excerpts,
        candidate=candidate.encode(),
        baseline=baseline.encode(),
    )


def test_passage_kept_inside_a_changed_line_is_not_evidence() -> None:
    old, new = "Limit is 5; reviewed May\n", "Limit is 5; reviewed June\n"
    _evidence(["reviewed June", "Removed: reviewed May"], new, old)
    for excerpt in ("Limit is 5", "Removed: Limit is 5"):
        with pytest.raises(WorkspaceError, match=r"is not (added|removed) text"):
            _evidence([excerpt], new, old)


def test_numbers_do_not_match_inside_longer_numbers() -> None:
    _evidence(["Removed: Fee: $5", "Fee: $50"], "Fee: $50\n", "Fee: $5\n")
    _evidence(["Removed: 500"], "Total 1,500\n", "Total 500\n")
    _evidence(["Removed: $5"], "Fee $5.25\n", "Fee $5\n")
    with pytest.raises(WorkspaceError, match="is not added text"):
        _evidence(["$5"], "Fee: $50\n", "Fee: $5\n")


def _priced_page(first: str, second: str) -> str:
    rows = [f"row {index}" for index in range(5000)]
    rows[10:12] = ["Widget", first]
    rows[4990:4992] = ["Gadget", second]
    return "\n".join(rows) + "\n"


def test_swapped_prices_on_a_large_page_stay_visible_and_quotable() -> None:
    old, new = _priced_page("$5", "$7"), _priced_page("$7", "$5")
    result = monitor.compare_text(new, old, max_diff_lines=50)
    diff = str(result["diff"])
    assert result["diff_truncated"] is True
    assert monitor.REORDER_DIFF_NOTICE in diff
    assert (
        f"@@ {monitor.REORDER_DIFF_NOTICE} @@\n Widget\n-$5\n Gadget\n-$7\n"
        f"@@ {monitor.MOVED_TO_DIFF_NOTICE} @@\n Widget\n+$7\n Gadget\n+$5"
    ) in diff
    _evidence(["Widget $7", "Removed: Widget $5", "Gadget $5"], new, old, diff)


@pytest.mark.parametrize("filler", [0, 3000])
def test_price_swap_inside_long_shared_boilerplate_is_quotable(filler: int) -> None:
    boilerplate = " ".join(f"term{index}" for index in range(400))
    rows = [f"row {index}" for index in range(filler)]

    def page(first: str, second: str) -> str:
        sections = [
            "Widget",
            boilerplate,
            first,
            boilerplate,
            *rows,
            "Gadget",
            boilerplate,
            second,
            boilerplate,
            *rows,
        ]
        return "\n".join(sections) + "\n"

    old, new = page("$5", "$7"), page("$7", "$5")
    assert len(boilerplate) > workspace._MAX_EVIDENCE_CHARS
    _evidence(["$7", "Removed: $7"], new, old)
    with pytest.raises(WorkspaceError, match="is not added text"):
        _evidence(["$9"], new, old)


def test_swap_beside_another_edit_on_a_large_page_stays_quotable() -> None:
    boilerplate = " ".join(f"term{index}" for index in range(400))

    def page(first: str, second: str, date: str) -> str:
        rows = [f"row {index}" for index in range(5000)]
        rows[0] = f"Updated {date}"
        rows[10:13] = [boilerplate, first, boilerplate]
        rows[4990:4993] = [boilerplate, second, boilerplate]
        return "\n".join(rows) + "\n"

    old, new = page("$5", "$7", "May"), page("$7", "$5", "June")
    diff = str(monitor.compare_text(new, old, max_diff_lines=50)["diff"])
    # The swapped lines cancel out of the line set, so they are listed by
    # position in their own section instead of vanishing from the diff.
    assert (
        f"@@ {monitor.LINE_SET_DIFF_NOTICE} @@\n-Updated May\n+Updated June\n" in diff
    )
    assert f"@@ {monitor.REORDER_DIFF_NOTICE} @@\n {boilerplate}\n-$5\n" in diff
    assert f"@@ {monitor.MOVED_TO_DIFF_NOTICE} @@\n {boilerplate}\n+$7\n" in diff
    _evidence(["$7", "Removed: $7", "Updated June"], new, old, diff)
    for excerpt in ("$9", "row 100", "term0 term1"):
        with pytest.raises(WorkspaceError, match="is not added text"):
            _evidence([excerpt], new, old, diff)


def test_report_and_linked_text_never_match_inside_a_longer_number() -> None:
    with pytest.raises(WorkspaceError, match="must quote evidence excerpt 1"):
        workspace._check_report_evidence(
            {"url": _A, "diff": ""},
            f"{_A}\n\n> Fee $50\n",
            ["Fee $5"],
            candidate=b"Fee $5\n",
            baseline=b"Fee $4\n",
        )
    pending = {
        "url": _A,
        "diff": "",
        "link_review": {
            "documents": [
                {
                    "url": _B,
                    "text": "Fee $50",
                    "fidelity": "verbatim",
                    "truncated": False,
                }
            ]
        },
    }
    with pytest.raises(WorkspaceError, match="is not added text"):
        workspace._check_report_evidence(
            pending,
            f"{_A}\n\n> Fee $5\n",
            ["Fee $5"],
            candidate=b"Body\n",
            baseline=b"Body\n",
        )
    workspace._check_report_evidence(
        pending,
        f"{_A}\n\n> Fee $50\n",
        ["Fee $50"],
        candidate=b"Body\n",
        baseline=b"Body\n",
    )


def test_adjacent_swap_lists_only_the_moved_line() -> None:
    diff, _ = monitor.line_set_diff(["b", "a", "c"], ["a", "b", "c"])
    assert diff.endswith(
        f"@@ {monitor.REORDER_DIFF_NOTICE} @@\n-a\n"
        f"@@ {monitor.MOVED_TO_DIFF_NOTICE} @@\n b\n+a"
    )
    assert monitor.line_set_diff(["a"], ["a"]) == ("--- previous\n+++ current", None)


def test_moved_item_with_a_repeated_line_lists_only_that_item() -> None:
    def item(index: int) -> list[str]:
        return [f"Item {index}", f"Details {index}", "Add to cart"]

    items = [item(index) for index in range(1, 1500)]
    old = "\n".join(line for lines in items for line in lines) + "\n"
    moved = [*items[1:], items[0]]
    new = "\n".join(line for lines in moved for line in lines) + "\n"
    diff = str(monitor.compare_text(new, old, max_diff_lines=50)["diff"])
    assert diff.endswith(
        f"@@ {monitor.REORDER_DIFF_NOTICE} @@\n-Item 1\n-Details 1\n-Add to cart\n"
        f"@@ {monitor.MOVED_TO_DIFF_NOTICE} @@\n Details 1499\n+Add to cart\n"
        "+Item 1\n+Details 1"
    )
    _evidence(["Item 1", "Removed: Details 1"], new, old, diff)
    for excerpt in ("Details 700", "Removed: Item 700"):
        with pytest.raises(WorkspaceError, match=r"is not (added|removed) text"):
            _evidence([excerpt], new, old, diff)


def test_reorder_among_repeated_lines_is_marked_but_not_listed() -> None:
    diff, _ = monitor.line_set_diff(["b", "a", "b", "a"], ["a", "b", "a", "b"])
    assert diff.endswith(f"@@ {monitor.REORDER_DIFF_NOTICE} @@")


def test_block_move_on_a_large_page_lists_only_the_moved_block() -> None:
    rows = [f"row {index}" for index in range(5000)]
    block = [f"notice {index}" for index in range(10)]
    old = "\n".join([*rows[:100], *block, *rows[100:]]) + "\n"
    new = "\n".join([*rows[:4000], *block, *rows[4000:]]) + "\n"
    diff = str(monitor.compare_text(new, old, max_diff_lines=50)["diff"])
    assert f"@@ {monitor.REORDER_DIFF_NOTICE} @@\n row 99\n-notice 0\n" in diff
    assert f"@@ {monitor.MOVED_TO_DIFF_NOTICE} @@\n row 3999\n+notice 0\n" in diff
    assert "row 2000" not in diff
    # Global counts are equal, so only the positional diff can admit these.
    _evidence(["notice 3", "Removed: notice 3"], new, old, diff)
    for excerpt in ("row 2000", "Removed: row 2000"):
        with pytest.raises(WorkspaceError, match=r"is not (added|removed) text"):
            _evidence([excerpt], new, old, diff)


def test_line_set_sides_of_unequal_length_alternate() -> None:
    assert monitor.line_set_diff(["b", "c"], ["a"])[0].endswith("@@\n-a\n+b\n+c")
    assert monitor.line_set_diff(["c"], ["a", "b"])[0].endswith("@@\n-a\n+c\n-b")


def test_bounded_line_set_keeps_both_sides_of_a_replacement() -> None:
    old = "".join(f"old price {index}\n" for index in range(3000))
    new = "".join(f"new price {index}\n" for index in range(3000))
    diff, bound = monitor.line_set_diff(
        new.splitlines(), old.splitlines(), max_diff_lines=10
    )
    assert bound == "lines"
    assert "-old price 0\n+new price 0" in diff
    # A line beyond the bound is still verified against the whole versions.
    _evidence(["new price 2999", "Removed: old price 2999"], new, old, diff)


def _nothing(*_args: object) -> None:
    return None


def _interrupt(*_args: object) -> NoReturn:
    message = "interrupted"
    raise WorkspaceError(message)


def test_interrupted_finalization_completes_only_the_accepted_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, target_id, revision = _restore_omitted_review(tmp_path)
    decision = {
        "target_id": target_id,
        "revision": revision,
        "material": True,
        "report": f"## Alpha\n\n{_A}\n\n> Updated 2 May\n",
        "evidence": ["Updated 2 May"],
    }
    write_report = workspace._write_report
    monkeypatch.setattr(workspace, "_write_report", _interrupt)
    with pytest.raises(WorkspaceError, match="interrupted"):
        finalize(tmp_path, decision)
    snapshot = _state(tmp_path) / "snapshots" / f"{target_id}.txt"
    assert "Updated 2 May" in snapshot.read_text()
    monkeypatch.setattr(workspace, "_write_report", write_report)
    for other in (
        {**decision, "report": f"{_A}\n\n> Updated 2 May\n"},
        {"target_id": target_id, "revision": revision, "material": False},
    ):
        with pytest.raises(WorkspaceError, match="does not match the accepted"):
            finalize(tmp_path, other)
    with pytest.raises(WorkspaceError, match="archival cannot be adopted"):
        finalize(tmp_path, decision, archive_evidence=True)
    assert finalize(tmp_path, decision)["action"] == "finalized"


def _limit_review(tmp_path: Path, old: str, new: str) -> tuple[str, str, str]:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    run_id = _check(tmp_path, targets)
    _ingest(tmp_path, targets, target_id, run_id, old)
    close_run(tmp_path, run_id=run_id)
    run_id = _check(tmp_path, targets)
    review = _ingest(tmp_path, targets, target_id, run_id, new)
    return target_id, run_id, str(review["revision"])


def _report_text(tmp_path: Path, run_id: str) -> str:
    return (tmp_path / "output" / "report" / f"{run_id}.md").read_text()


def _accepted_before_the_run(tmp_path: Path, target_id: str) -> None:
    """Date the baseline well before the review's run, as a real run is."""
    snapshot = _state(tmp_path) / "snapshots" / f"{target_id}.txt"
    stamp = snapshot.stat().st_mtime_ns - 3600 * 10**9
    os.utime(snapshot, ns=(stamp, stamp))


def test_discarded_target_completes_its_accepted_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    report = f"## Alpha\n\n{_A}\n\n> Limit 5\n"
    decision = {
        "target_id": target_id,
        "revision": revision,
        "material": True,
        "report": report,
        "evidence": ["Limit 5"],
    }
    write_report = workspace._write_report
    monkeypatch.setattr(workspace, "_write_report", _interrupt)
    with pytest.raises(WorkspaceError, match="interrupted"):
        finalize(tmp_path, decision)
    monkeypatch.setattr(workspace, "_write_report", write_report)
    with pytest.raises(WorkspaceError, match="accepted decision was completed"):
        workspace.discard_pending(tmp_path, target_id)
    assert "> Limit 5" in _report_text(tmp_path, run_id)
    assert not workspace.pending_reviews(tmp_path)["reviews"]


def test_disabled_target_keeps_its_accepted_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    decision = {
        "target_id": target_id,
        "revision": revision,
        "material": True,
        "report": f"## Alpha\n\n{_A}\n\n> Limit 5\n",
        "evidence": ["Limit 5"],
    }
    monkeypatch.setattr(workspace, "_write_report", _interrupt)
    with pytest.raises(WorkspaceError, match="interrupted"):
        finalize(tmp_path, decision)
    monkeypatch.undo()
    targets = _targets(tmp_path, f"Alpha,{_A},false\n")
    check(tmp_path, targets, agent_fetch=True)
    # The decision was completed, never dropped, so the closed run reports it.
    assert "> Limit 5" in _report_text(tmp_path, run_id)
    snapshot = _state(tmp_path) / "snapshots" / f"{target_id}.txt"
    assert snapshot.read_text() == "Limit 5\n"
    assert workspace._read_run_manifest(_state(tmp_path), run_id) is None


def test_moved_baseline_withdraws_an_accepted_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    decision = {
        "target_id": target_id,
        "revision": revision,
        "material": True,
        "report": f"## Alpha\n\n{_A}\n\n> Limit 5\n",
        "evidence": ["Limit 5"],
    }
    monkeypatch.setattr(workspace, "_write_report", _interrupt)
    with pytest.raises(WorkspaceError, match="interrupted"):
        finalize(tmp_path, decision)
    monkeypatch.undo()
    # A concurrent writer moves the baseline before the decision completes.
    (_state(tmp_path) / "snapshots" / f"{target_id}.txt").write_text("Limit 6\n")
    assert finalize(tmp_path, decision)["action"] == "snapshot_conflict"
    assert workspace._read_recovery_record(_state(tmp_path), target_id) is None
    assert not (tmp_path / "output" / "report" / f"{run_id}.md").exists()
    assert workspace.discard_pending(tmp_path, target_id)["action"] == "discarded"


def test_discard_withdraws_an_accepted_decision_whose_baseline_moved(
    tmp_path: Path,
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    state = _state(tmp_path)
    workspace._write_recovery_record(
        state,
        workspace._decision_record(target_id, revision, f"{_A}\n\n> Limit 5\n", run_id),
    )
    (state / "snapshots" / f"{target_id}.txt").write_text("Limit 6\n")
    assert workspace.discard_pending(tmp_path, target_id)["action"] == "discarded"
    assert not (tmp_path / "output" / "report" / f"{run_id}.md").exists()


@pytest.mark.parametrize("resolve", ["finalize", "discard"])
def test_section_an_earlier_version_left_unpromoted_is_retracted(
    tmp_path: Path, resolve: str
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    _accepted_before_the_run(tmp_path, target_id)
    # An earlier version wrote the section, then stopped before promoting.
    workspace._write_report(tmp_path, run_id, "other", "Other section")
    workspace._write_report(tmp_path, run_id, target_id, f"{_A}\n\n> Limit 5\n")
    if resolve == "finalize":
        decision = {"target_id": target_id, "revision": revision, "material": False}
        assert finalize(tmp_path, decision)["action"] == "finalized"
    else:
        workspace.discard_pending(tmp_path, target_id)
    text = _report_text(tmp_path, run_id)
    assert "Limit 5" not in text
    assert "Other section" in text


def test_section_an_earlier_version_committed_completes_only_itself(
    tmp_path: Path,
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    report = f"{_A}\n\n> Limit 5\n"
    # An earlier version wrote the section and promoted, then stopped.
    workspace._write_report(tmp_path, run_id, target_id, report)
    (_state(tmp_path) / "snapshots" / f"{target_id}.txt").write_text("Limit 5\n")
    decision = {
        "target_id": target_id,
        "revision": revision,
        "material": True,
        "report": report,
        "evidence": ["Limit 5"],
    }
    for other in (
        {"target_id": target_id, "revision": revision, "material": False},
        {**decision, "report": f"{_A}\n\n> Limit 5 now\n"},
    ):
        with pytest.raises(WorkspaceError, match="already written"):
            finalize(tmp_path, other)
    assert finalize(tmp_path, decision)["action"] == "finalized"
    assert "> Limit 5" in _report_text(tmp_path, run_id)


def test_discard_keeps_a_section_an_earlier_version_committed(
    tmp_path: Path,
) -> None:
    target_id, run_id, _ = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    workspace._write_report(tmp_path, run_id, target_id, f"{_A}\n\n> Limit 5\n")
    (_state(tmp_path) / "snapshots" / f"{target_id}.txt").write_text("Limit 5\n")
    workspace.discard_pending(tmp_path, target_id)
    assert "> Limit 5" in _report_text(tmp_path, run_id)


def test_report_section_removal_is_bounded_to_valid_sections(tmp_path: Path) -> None:
    run_id = "20260101T000000Z-" + "a" * 8
    workspace._write_report(tmp_path, run_id, "other", "Other section")
    before = _report_text(tmp_path, run_id)
    workspace._remove_report_section(tmp_path, run_id, "alpha")
    assert _report_text(tmp_path, run_id) == before
    report = tmp_path / "output" / "report" / f"{run_id}.md"
    report.write_text(before + "<!-- wsum:target alpha:start -->\nOpen\n")
    with pytest.raises(WorkspaceError, match="invalid managed section"):
        workspace._remove_report_section(tmp_path, run_id, "alpha")


def test_accepted_decision_record_is_validated(tmp_path: Path) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    state = _state(tmp_path)
    record = workspace._decision_record(target_id, revision, None, run_id)
    with pytest.raises(WorkspaceError, match="recovery record is invalid"):
        workspace._write_recovery_record(state, {**record, "report": ""})
    other = workspace._decision_record(target_id, "b" * 32, None, run_id)
    with pytest.raises(WorkspaceError, match="records conflict"):
        workspace._complete_decision(tmp_path, state, other)


def test_promoted_omitted_review_admits_no_unverifiable_evidence(
    tmp_path: Path,
) -> None:
    _, target_id, revision = _restore_omitted_review(tmp_path)
    state = _state(tmp_path)
    candidate = workspace._candidate_path(state, target_id)
    # An earlier version promoted, then stopped before writing the report.
    (state / "snapshots" / f"{target_id}.txt").write_bytes(candidate.read_bytes())
    decision = {
        "target_id": target_id,
        "revision": revision,
        "material": True,
        "report": f"{_A}\n\n> Updated 2 May\n\n> Removed: Updated 1 May\n",
        "evidence": ["Updated 2 May", "Removed: Updated 1 May"],
    }
    # Neither version's change survives: a phrase absent from the candidate
    # need never have been on the page, and one present may be unchanged.
    for excerpt in (
        "Updated 2 May",
        "Removed: Updated 1 May",
        "Removed: Fee waived for life",
        "Limit is 5",
    ):
        with pytest.raises(WorkspaceError, match="cannot be verified"):
            finalize(
                tmp_path,
                {**decision, "report": f"{_A}\n\n> {excerpt}\n", "evidence": [excerpt]},
            )
    assert workspace.pending_reviews(tmp_path)["reviews"]


def test_promoted_review_keeps_unchanged_text_out_of_evidence(
    tmp_path: Path,
) -> None:
    target_id, _, revision = _limit_review(
        tmp_path, "Limit is 5; reviewed May\n", "Limit is 5; reviewed June\n"
    )
    snapshot = _state(tmp_path) / "snapshots" / f"{target_id}.txt"
    snapshot.write_text("Limit is 5; reviewed June\n")
    decision = {
        "target_id": target_id,
        "revision": revision,
        "material": True,
        "report": f"{_A}\n\n> Limit is 5\n\n> Removed: Limit is 5\n",
    }
    for excerpt in ("Limit is 5", "Removed: Limit is 5"):
        with pytest.raises(WorkspaceError, match=r"is not (added|removed) text"):
            finalize(tmp_path, {**decision, "evidence": [excerpt]})
    accepted = {
        **decision,
        "report": f"{_A}\n\n> reviewed June\n\n> Removed: reviewed May\n",
        "evidence": ["reviewed June", "Removed: reviewed May"],
    }
    assert finalize(tmp_path, accepted)["action"] == "finalized"


def test_promoted_review_without_a_section_falls_back_to_its_diff(
    tmp_path: Path,
) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    _baselines(tmp_path, targets)
    run_id = _check(tmp_path, targets)
    review = _ingest(tmp_path, targets, target_id, run_id, "Limit is 5.\n")
    # An earlier version promoted, then stopped before writing the report;
    # another target's section already exists.
    state = _state(tmp_path)
    (state / "snapshots" / f"{target_id}.txt").write_text("Limit is 5.\n")
    workspace._write_report(tmp_path, run_id, "other", "Other section")
    decision = {
        "target_id": target_id,
        "revision": str(review["revision"]),
        "material": True,
        "report": f"{_A}\n\n> Limit is 5.\n\n> Removed: Limit is 10.\n",
        "evidence": ["Limit is 5.", "Removed: Limit is 10."],
    }
    with pytest.raises(WorkspaceError, match="is not added text"):
        finalize(tmp_path, {**decision, "evidence": ["Limit is 6."]})
    assert finalize(tmp_path, decision)["action"] == "finalized"
    report = tmp_path / "output" / "report" / f"{run_id}.md"
    assert "Removed: Limit is 10." in report.read_text()


def test_baseline_moved_during_finalization_is_a_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_id, revision = _review(tmp_path)

    def conflict(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {"action": "snapshot_conflict"}

    monkeypatch.setattr(workspace, "_promote_snapshot", conflict)
    decision = {"target_id": target_id, "revision": revision, "material": False}
    assert finalize(tmp_path, decision) == {
        "action": "snapshot_conflict",
        "target_id": target_id,
    }


@pytest.mark.parametrize("body", ["Body", "Body 2"])
def test_numbered_text_scheme_baseline_upgrades_without_a_review(
    tmp_path: Path, body: str
) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    one, two, plain = (
        "https://a.example/one",
        "https://a.example/two",
        "https://a.example/plain",
    )
    links: list[object] = [
        {"url": one, "text": "Download"},
        {"url": one, "text": "Download"},
        {"url": two, "text": "Download"},
        plain,
    ]
    run_id = _check(tmp_path, targets)
    _ingest(tmp_path, targets, target_id, run_id, "Body\n", links=links)
    close_run(tmp_path, run_id=run_id)

    def digest(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    # Commits between the bare and the label schemes removed exact duplicates
    # first, then numbered repeated text: one -> Download, two -> Download #2.
    second = digest("Download\n#2")
    snapshot = _state(tmp_path) / "snapshots" / f"{target_id}.txt"
    snapshot.write_text(
        "Body\n"
        f"[a:href:sha256:{digest(one)}:text:sha256:{digest('Download')}]\n"
        f"[a:href:sha256:{digest(two)}:text:sha256:{second}]\n"
        f"[a:href:sha256:{digest(plain)}]\n",
        encoding="utf-8",
    )
    run_id = _check(tmp_path, targets)
    result = _ingest(tmp_path, targets, target_id, run_id, f"{body}\n", links=links)
    if body == "Body":
        assert result["action"] == "unchanged"
        assert ":text:" not in snapshot.read_text()
    else:
        # Only the body changed: the diff shows no link edit.
        assert result["action"] == "review"
        diff = str(result["diff"])
        assert "+Body 2" in diff
        changed = [line for line in diff.splitlines() if line[:1] in {"+", "-"}]
        assert not [line for line in changed if "[a:href" in line]


# --- Review 6246586450 follow-ups ---


def _dated_page(rows: list[str], first: str, last: str) -> str:
    return "\n".join([f"Updated {first}", *rows, f"Reviewed {last}"]) + "\n"


def test_added_copy_of_an_unmoved_line_is_not_a_removal() -> None:
    rows = [f"row {index}" for index in range(3000)]
    old_rows = [*rows[:5], "Fee $5", *rows[5:]]
    new_rows = [*old_rows[:-5], "Fee $5", *old_rows[-5:]]
    old = _dated_page(old_rows, "May", "May")
    new = _dated_page(new_rows, "June", "June")
    diff = str(monitor.compare_text(new, old, max_diff_lines=50)["diff"])
    assert monitor.LINE_SET_DIFF_NOTICE in diff
    assert "+Fee $5" in diff
    # The existing copy never moved, so no reorder is invented.
    assert monitor.REORDER_DIFF_NOTICE not in diff
    assert "-Fee $5" not in diff
    _evidence(["Fee $5", "Updated June"], new, old, diff)
    with pytest.raises(WorkspaceError, match="is not removed text"):
        _evidence(["Removed: Fee $5"], new, old, diff)


def test_lines_listed_together_never_form_an_unseen_sentence() -> None:
    rows = [f"row {index}" for index in range(5000)]
    old = "\n".join(rows) + "\n"
    new = "\n".join([*rows[:10], "Fee", *rows[10:4990], "$50", *rows[4990:]]) + "\n"
    diff = str(monitor.compare_text(new, old, max_diff_lines=50)["diff"])
    assert f"@@ {monitor.LINE_SET_DIFF_NOTICE} @@\n+Fee\n+$50" in diff
    _evidence(["Fee", "$50"], new, old, diff)
    with pytest.raises(WorkspaceError, match="is not added text"):
        _evidence(["Fee $50"], new, old, diff)
    # A promoted review checks the same contiguity against its candidate.
    with pytest.raises(WorkspaceError, match="is not added text"):
        workspace._check_report_evidence(
            {"url": _A, "diff": diff},
            f"{_A}\n\n> Fee $50\n",
            ["Fee $50"],
            candidate=new.encode(),
            baseline=new.encode(),
            promoted=True,
        )


def test_promoted_bounded_diff_cannot_remove_text_still_present() -> None:
    # The bound ended after the removal, before its replacement.
    diff = "--- previous\n+++ current\n@@ -1 +1 @@\n-Limit is 5; reviewed May"
    candidate = b"Limit is 5; reviewed June\n"

    def check_excerpt(excerpt: str) -> None:
        workspace._check_report_evidence(
            {"url": _A, "diff": diff},
            f"{_A}\n\n> {excerpt}\n",
            [excerpt],
            candidate=candidate,
            baseline=candidate,
            promoted=True,
        )

    check_excerpt("Removed: reviewed May")
    with pytest.raises(WorkspaceError, match="is not removed text"):
        check_excerpt("Removed: Limit is 5")


def test_truncated_linked_text_never_ends_inside_a_clipped_number() -> None:
    def pending(text: str, *, truncated: bool) -> dict[str, object]:
        document = {"url": _B, "text": text, "fidelity": "verbatim"}
        document["truncated"] = truncated  # type: ignore[assignment]
        return {"url": _A, "diff": "", "link_review": {"documents": [document]}}

    def check_excerpt(document: dict[str, object], excerpt: str) -> None:
        workspace._check_report_evidence(
            document,
            f"{_A}\n\n> {excerpt}\n",
            [excerpt],
            candidate=b"Body\n",
            baseline=b"Body\n",
        )

    # The child said "Fee $50" but was clipped between the 5 and the 0.
    with pytest.raises(WorkspaceError, match="is not added text"):
        check_excerpt(pending("Plan A Fee $5", truncated=True), "Fee $5")
    check_excerpt(pending("Plan A Fee $5", truncated=True), "Plan A")
    check_excerpt(pending("Plan A Fee $5", truncated=False), "Fee $5")


@pytest.mark.parametrize("problem", ["marker", "size"])
def test_unrenderable_report_is_rejected_before_the_decision_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    report = f"{_A}\n\n> Limit 5\n"
    bad = report + f"\n{workspace._COVERAGE_START}\n"
    if problem == "size":
        # The section fits, but the aggregate run report would not.
        workspace._write_report(tmp_path, run_id, "other", "x" * 5000)
        size = len(_report_text(tmp_path, run_id).encode())
        monkeypatch.setattr(workspace, "_MAX_SNAPSHOT_BYTES", size + 50)
        bad = report
    decision = {
        "target_id": target_id,
        "revision": revision,
        "material": True,
        "report": bad,
        "evidence": ["Limit 5"],
    }
    with pytest.raises(WorkspaceError, match=r"reserved marker|report size"):
        finalize(tmp_path, decision)
    assert workspace._read_recovery_record(_state(tmp_path), target_id) is None
    snapshot = _state(tmp_path) / "snapshots" / f"{target_id}.txt"
    assert snapshot.read_text() == "Limit 4\n"
    monkeypatch.undo()
    if problem == "size":
        workspace._remove_report_section(tmp_path, run_id, "other")
    corrected = {**decision, "report": report}
    assert finalize(tmp_path, corrected)["action"] == "finalized"
    assert "> Limit 5" in _report_text(tmp_path, run_id)


def test_unrenderable_accepted_decision_is_withdrawn_not_blocking(
    tmp_path: Path,
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    state = _state(tmp_path)
    # An earlier version accepted this decision before rendering it.
    bad = f"{_A}\n\n> Limit 5\n\n<!-- wsum:coverage:start -->\n"
    workspace._write_recovery_record(
        state, workspace._decision_record(target_id, revision, bad, run_id)
    )
    # Reads (and check) withdraw it instead of failing on every invocation.
    reviews = cast(
        "list[dict[str, object]]", workspace.pending_reviews(tmp_path)["reviews"]
    )
    assert [review["revision"] for review in reviews] == [revision]
    assert workspace._read_recovery_record(state, target_id) is None
    workspace._write_recovery_record(
        state, workspace._decision_record(target_id, revision, bad, run_id)
    )
    retry = {
        "target_id": target_id,
        "revision": revision,
        "material": True,
        "report": bad,
        "evidence": ["Limit 5"],
    }
    with pytest.raises(WorkspaceError, match="withdrawn"):
        finalize(tmp_path, retry)
    corrected = {**retry, "report": f"{_A}\n\n> Limit 5\n"}
    assert finalize(tmp_path, corrected)["action"] == "finalized"
    # A withdrawn decision does not block an explicit discard either.
    (tmp_path / "other").mkdir()
    target_id, run_id, revision = _limit_review(
        tmp_path / "other", "Limit 4\n", "Limit 5\n"
    )
    other_state = _state(tmp_path / "other")
    workspace._write_recovery_record(
        other_state, workspace._decision_record(target_id, revision, bad, run_id)
    )
    discarded = workspace.discard_pending(tmp_path / "other", target_id)
    assert discarded["action"] == "discarded"


def test_later_revision_cannot_replace_a_reported_change_in_its_run(
    tmp_path: Path,
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    report = f"{_A}\n\n> Limit 5\n"
    finalize(
        tmp_path,
        {
            "target_id": target_id,
            "revision": revision,
            "material": True,
            "report": report,
            "evidence": ["Limit 5"],
        },
    )
    with pytest.raises(WorkspaceError, match="reported change in this run"):
        _ingest(tmp_path, targets, target_id, run_id, "Limit 5 now\n")
    assert not workspace.pending_reviews(tmp_path)["reviews"]
    # An unchanged observation is still accepted, and the section stays.
    assert _ingest(tmp_path, targets, target_id, run_id, "Limit 5\n")["action"] == (
        "unchanged"
    )
    assert "> Limit 5" in _report_text(tmp_path, run_id)
    newer = _check(tmp_path, targets)
    assert _ingest(tmp_path, targets, target_id, newer, "Limit 6\n")["action"] == (
        "review"
    )


def test_discard_keeping_a_reported_section_keeps_its_coverage(
    tmp_path: Path,
) -> None:
    target_id, run_id, _ = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    workspace._write_report(tmp_path, run_id, target_id, f"{_A}\n\n> Limit 5\n")
    (_state(tmp_path) / "snapshots" / f"{target_id}.txt").write_text("Limit 5\n")
    workspace.discard_pending(tmp_path, target_id)
    closed = close_run(tmp_path, run_id=run_id)
    assert closed["not_observed"] == []
    assert "> Limit 5" in _report_text(tmp_path, run_id)


def test_promoted_unreported_discard_is_reported_as_discarded(
    tmp_path: Path,
) -> None:
    target_id, run_id, _ = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    (_state(tmp_path) / "snapshots" / f"{target_id}.txt").write_text("Limit 5\n")
    workspace.discard_pending(tmp_path, target_id)
    outcome = cast("dict[str, object]", _outcomes(tmp_path, run_id)[target_id])
    assert outcome["action"] == "discarded"


def test_interrupted_discard_completes_and_cannot_be_finalized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    monkeypatch.setattr(workspace, "_settle_discarded_review", _interrupt)
    with pytest.raises(WorkspaceError, match="interrupted"):
        workspace.discard_pending(tmp_path, target_id)
    monkeypatch.undo()
    decision = {"target_id": target_id, "revision": revision, "material": False}
    with pytest.raises(WorkspaceError, match="no valid pending decision"):
        finalize(tmp_path, decision)
    outcome = cast("dict[str, object]", _outcomes(tmp_path, run_id)[target_id])
    assert outcome["action"] == "discarded"
    snapshot = _state(tmp_path) / "snapshots" / f"{target_id}.txt"
    assert snapshot.read_text() == "Limit 4\n"


@pytest.mark.parametrize("resolve", ["finalize", "discard"])
def test_retracting_the_last_section_leaves_no_report(
    tmp_path: Path, resolve: str
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    _accepted_before_the_run(tmp_path, target_id)
    # An earlier version wrote the only section, then stopped before promoting.
    workspace._write_report(tmp_path, run_id, target_id, f"{_A}\n\n> Limit 5\n")
    if resolve == "finalize":
        decision = {"target_id": target_id, "revision": revision, "material": False}
        assert finalize(tmp_path, decision)["action"] == "finalized"
    else:
        workspace.discard_pending(tmp_path, target_id)
    assert not (tmp_path / "output" / "report" / f"{run_id}.md").exists()
    closed = close_run(tmp_path, run_id=run_id)
    assert closed["report_path"] is None


def test_report_removal_failure_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = "20260101T000000Z-" + "a" * 8
    workspace._write_report(tmp_path, run_id, "alpha", "Only section")
    monkeypatch.setattr(Path, "unlink", _fail)
    with pytest.raises(WorkspaceError, match="cannot remove report"):
        workspace._remove_report_section(tmp_path, run_id, "alpha")


# --- Review 6255228761 follow-ups ---


def test_edited_line_on_a_large_page_never_certifies_its_unchanged_part() -> None:
    rows = [f"row {index}" for index in range(3000)]
    old = "\n".join(["Limit is 5; reviewed May", *rows, "Footer May"]) + "\n"
    new = "\n".join(["Limit is 5; reviewed June", *rows, "Footer June"]) + "\n"
    diff = str(monitor.compare_text(new, old, max_diff_lines=50)["diff"])
    assert monitor.LINE_SET_DIFF_NOTICE in diff
    _evidence(["reviewed June", "Removed: reviewed May"], new, old, diff)
    for excerpt in ("Limit is 5", "Removed: Limit is 5"):
        with pytest.raises(WorkspaceError, match=r"is not (added|removed) text"):
            _evidence([excerpt], new, old, diff)
    # After promotion only the retained line-set diff remains: same answer.
    with pytest.raises(WorkspaceError, match="is not added text"):
        workspace._check_report_evidence(
            {"url": _A, "diff": diff, "diff_truncated": True},
            f"{_A}\n\n> Limit is 5\n",
            ["Limit is 5"],
            candidate=new.encode(),
            baseline=new.encode(),
            promoted=True,
        )


def test_clipped_retained_removal_never_ends_inside_a_number() -> None:
    # The bound cut the old line "Plan B Fee $50" between the 5 and the 0.
    diff = (
        "--- previous\n+++ current\n@@ -1,2 +1,2 @@\n"
        "-Plan A Fee $40\n+Plan A Fee $45\n-Plan B Fee $5"
    )
    candidate = b"Plan A Fee $45\nPlan B Fee $60\n"

    def check_excerpt(excerpt: str) -> None:
        workspace._check_report_evidence(
            {"url": _A, "diff": diff, "diff_truncated": True, "diff_bound": "bytes"},
            f"{_A}\n\n> {excerpt}\n",
            [excerpt],
            candidate=candidate,
            baseline=candidate,
            promoted=True,
        )

    check_excerpt("Removed: Plan A Fee $40")
    for excerpt in ("Removed: Fee $5", "Removed: Plan B Fee $5"):
        with pytest.raises(WorkspaceError, match="is not removed text"):
            check_excerpt(excerpt)


def _limit_decision(target_id: str, revision: str, report: str) -> dict[str, object]:
    return {
        "target_id": target_id,
        "revision": revision,
        "material": True,
        "report": report,
        "evidence": ["Limit 5"],
    }


def test_archive_rejects_an_unrenderable_report_before_freezing_it(
    tmp_path: Path,
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    report = f"{_A}\n\n> Limit 5\n"
    bad = _limit_decision(target_id, revision, f"{report}\n{workspace._COVERAGE_START}")
    with pytest.raises(WorkspaceError, match="reserved marker"):
        finalize(tmp_path, bad, targets=targets, archive_evidence=True)
    assert workspace._read_recovery_record(_state(tmp_path), target_id) is None
    assert not (tmp_path / "internal" / "evidence").exists()
    snapshot = _state(tmp_path) / "snapshots" / f"{target_id}.txt"
    assert snapshot.read_text() == "Limit 4\n"
    good = _limit_decision(target_id, revision, report)
    result = finalize(tmp_path, good, targets=targets, archive_evidence=True)
    assert "evidence_path" in result
    assert "> Limit 5" in _report_text(tmp_path, run_id)


@pytest.mark.parametrize(
    ("resolve", "staged"),
    [
        ("retry", True),
        ("correct", True),
        ("correct", False),
        ("discard", True),
        ("close", True),
    ],
)
def test_frozen_unrenderable_archive_is_withdrawn_not_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolve: str, staged: bool
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    state = _state(tmp_path)
    report = f"{_A}\n\n> Limit 5\n"
    bad = f"{report}\n{workspace._COVERAGE_START}"
    # An earlier version froze the archive, then (when staged) staged its
    # evidence and promoted before failing to write the report.
    monkeypatch.setattr(workspace, "_withdraw_if_unrenderable", _nothing)
    if not staged:
        monkeypatch.setattr(workspace, "_complete_archive", _interrupt)
    with pytest.raises(WorkspaceError, match=r"reserved marker|interrupted"):
        workspace._prepare_archive(tmp_path, state, target_id, bad, targets)
    monkeypatch.undo()
    assert workspace._read_recovery_record(state, target_id)["kind"] == "archive"  # type: ignore[index]
    good = _limit_decision(target_id, revision, report)
    if resolve in {"retry", "correct"}:
        if resolve == "retry":
            with pytest.raises(WorkspaceError, match="withdrawn"):
                finalize(
                    tmp_path,
                    _limit_decision(target_id, revision, bad),
                    targets=targets,
                    archive_evidence=True,
                )
        result = finalize(tmp_path, good, targets=targets, archive_evidence=True)
        assert result["action"] == "finalized"
        assert "> Limit 5" in _report_text(tmp_path, run_id)
    elif resolve == "discard":
        assert workspace.discard_pending(tmp_path, target_id)["action"] == "discarded"
    else:
        # The archive no longer blocks closing; its review is simply pending.
        closed = close_run(tmp_path, run_id=run_id)
        assert closed == {**closed, "blocked": 0, "pending": [target_id]}
    assert workspace._read_recovery_record(state, target_id) is None


def test_closing_never_stores_a_report_the_core_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    finalize(tmp_path, _limit_decision(target_id, revision, f"{_A}\n\n> Limit 5\n"))
    path = tmp_path / "output" / "report" / f"{run_id}.md"
    # The merged sections sit exactly at their limit; coverage still fits.
    monkeypatch.setattr(workspace, "_MAX_SNAPSHOT_BYTES", path.stat().st_size)
    closed = close_run(tmp_path, run_id=run_id)
    assert closed["action"] == "run_closed"
    assert workspace._COVERAGE_START in workspace._read_optional_report(path).decode()  # type: ignore[union-attr]
    assert workspace._read_run_manifest(_state(tmp_path), run_id) is None
    before = path.read_bytes()
    monkeypatch.setattr(workspace, "_MAX_REPORT_BYTES", len(before) - 1)
    with pytest.raises(WorkspaceError, match="report size is invalid"):
        workspace._store_report(path, before)
    assert path.read_bytes() == before


@pytest.mark.parametrize("resolve", ["pending", "discard"])
def test_transient_failure_never_withdraws_an_accepted_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolve: str
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    state = _state(tmp_path)
    record = workspace._decision_record(
        target_id, revision, f"{_A}\n\n> Limit 5\n", run_id
    )
    workspace._write_recovery_record(state, record)
    monkeypatch.setattr(workspace, "_report_dir", _interrupt)
    resolver = (
        (lambda: workspace.pending_reviews(tmp_path))
        if resolve == "pending"
        else (lambda: workspace.discard_pending(tmp_path, target_id))
    )
    with pytest.raises(WorkspaceError, match="interrupted"):
        resolver()
    monkeypatch.undo()
    assert workspace._read_recovery_record(state, target_id) == record
    assert workspace.pending_reviews(tmp_path)["reviews"] == []
    assert "> Limit 5" in _report_text(tmp_path, run_id)


def _second_revision_in_a_reported_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str, str]:
    """Reach an earlier version's state: a run that reported, then admitted.

    Returns:
        The target ID, the run ID, and the later revision admitted to the run.
    """
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    finalize(tmp_path, _limit_decision(target_id, revision, f"{_A}\n\n> Limit 5\n"))
    monkeypatch.setattr(workspace, "_report_section", _nothing)
    second = _ingest(tmp_path, targets, target_id, run_id, "Limit 5 (see note)\n")
    monkeypatch.undo()
    return target_id, run_id, str(second["revision"])


def test_upgraded_second_revision_never_erases_the_first_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_id, run_id, revision = _second_revision_in_a_reported_run(
        tmp_path, monkeypatch
    )
    decision = {"target_id": target_id, "revision": revision, "material": False}
    for resolve in (
        lambda: finalize(tmp_path, decision),
        lambda: workspace.discard_pending(tmp_path, target_id),
    ):
        with pytest.raises(WorkspaceError, match="section 'keep'"):
            resolve()
    assert "> Limit 5" in _report_text(tmp_path, run_id)
    workspace.discard_pending(tmp_path, target_id, section="keep")
    assert "> Limit 5" in _report_text(tmp_path, run_id)
    # The second revision's change was not reported, and coverage says so.
    closed = close_run(tmp_path, run_id=run_id)
    assert [item["action"] for item in closed["not_observed"]] == ["discarded"]  # type: ignore[union-attr,index]


def test_upgraded_second_revision_cannot_replace_the_first_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_id, run_id, revision = _second_revision_in_a_reported_run(
        tmp_path, monkeypatch
    )
    decision = {
        **_limit_decision(target_id, revision, f"{_A}\n\n> see note\n"),
        "evidence": ["see note"],
    }
    with pytest.raises(WorkspaceError, match="section 'keep'"):
        finalize(tmp_path, decision)
    assert "> Limit 5\n" in _report_text(tmp_path, run_id)


def test_direct_close_sees_the_discard_it_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_id, run_id, _ = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    workspace._write_report(tmp_path, run_id, "other", "Other section")
    monkeypatch.setattr(workspace, "_settle_discarded_review", _interrupt)
    with pytest.raises(WorkspaceError, match="interrupted"):
        workspace.discard_pending(tmp_path, target_id)
    monkeypatch.undo()
    closed = close_run(tmp_path, run_id=run_id)
    assert [item["action"] for item in closed["not_observed"]] == ["discarded"]  # type: ignore[union-attr,index]
    assert "not observed in this run" in _report_text(tmp_path, run_id)


def test_unverifiable_promoted_review_is_discarded_not_dismissed(
    tmp_path: Path,
) -> None:
    _, target_id, revision = _restore_omitted_review(tmp_path)
    state = _state(tmp_path)
    candidate = workspace._candidate_path(state, target_id)
    # An earlier version promoted, then stopped before writing the report.
    (state / "snapshots" / f"{target_id}.txt").write_bytes(candidate.read_bytes())
    run_id = str(workspace._read_pending(state, target_id)["run_id"])
    decision = {
        "target_id": target_id,
        "revision": revision,
        "material": False,
        "accept_truncated": True,
    }
    with pytest.raises(WorkspaceError, match="discard the review"):
        finalize(tmp_path, decision)
    workspace.discard_pending(tmp_path, target_id)
    outcome = cast("dict[str, object]", _outcomes(tmp_path, run_id)[target_id])
    assert outcome["action"] == "discarded"


def test_withdrawal_keeps_the_archive_until_its_staged_evidence_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_id, _, _ = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    state = _state(tmp_path)
    bad = f"{_A}\n\n> Limit 5\n\n{workspace._COVERAGE_START}"
    monkeypatch.setattr(workspace, "_withdraw_if_unrenderable", _nothing)
    with pytest.raises(WorkspaceError, match="reserved marker"):
        workspace._prepare_archive(tmp_path, state, target_id, bad, targets)
    monkeypatch.undo()
    monkeypatch.setattr(workspace.shutil, "rmtree", _fail)
    assert workspace.pending_reviews(tmp_path)["blocked"] == [
        {"error": "cannot remove staged evidence", "target_id": target_id}
    ]
    assert workspace._read_recovery_record(state, target_id)["kind"] == "archive"  # type: ignore[index]
    monkeypatch.undo()
    assert workspace.pending_reviews(tmp_path)["reviews"]
    assert workspace._read_recovery_record(state, target_id) is None


def test_section_beside_a_moved_baseline_is_retracted_on_discard(
    tmp_path: Path,
) -> None:
    target_id, run_id, _ = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    workspace._write_report(tmp_path, run_id, "other", "Other section")
    workspace._write_report(tmp_path, run_id, target_id, f"{_A}\n\n> Limit 5\n")
    # A concurrent writer moved the baseline: nothing shows the section's owner.
    (_state(tmp_path) / "snapshots" / f"{target_id}.txt").write_text("Limit 6\n")
    workspace.discard_pending(tmp_path, target_id)
    assert "Limit 5" not in _report_text(tmp_path, run_id)


# --- Review 6257681209 follow-ups ---


def _promoted_check(excerpt: str, diff: str, candidate: str, **pending: object) -> None:
    workspace._check_report_evidence(
        {"url": _A, "diff": diff, "diff_truncated": True, **pending},
        f"{_A}\n\n> {excerpt}\n",
        [excerpt],
        candidate=candidate.encode(),
        baseline=candidate.encode(),
        promoted=True,
    )


def test_complete_line_set_diff_never_certifies_an_unchanged_price() -> None:
    rows = [f"row {index}" for index in range(3000)]
    old = "\n".join(["Header", *rows, "May Fee $5"]) + "\n"
    new = "\n".join([*rows, "June Fee $5"]) + "\n"
    result = monitor.compare_text(new, old, max_diff_lines=200)
    diff = str(result["diff"])
    assert monitor.LINE_SET_DIFF_NOTICE in diff
    assert (result["diff_truncated"], result["diff_bound"]) == (True, None)
    _promoted_check("June Fee $5", diff, new, diff_bound=None)
    # The listing is complete, so the removed "May Fee $5" balances "Fee $5".
    for bound in ({"diff_bound": None}, {}):
        with pytest.raises(WorkspaceError, match="is not added text"):
            _promoted_check("Fee $5", diff, new, **bound)


def test_cut_line_set_section_admits_added_lines_only_once_removals_end() -> None:
    notice = f"@@ {monitor.LINE_SET_DIFF_NOTICE} @@"
    candidate = "Plan B Fee $5\nPlan C Fee $6\n"
    # A removed line balancing "Plan B Fee $5" may follow beyond the cut.
    cut = f"--- previous\n+++ current\n{notice}\n-Plan A\n+Plan B Fee $5"
    with pytest.raises(WorkspaceError, match="is not added text"):
        _promoted_check("Plan B Fee $5", cut, candidate, diff_bound="lines")
    _promoted_check("Removed: Plan A", cut, candidate, diff_bound="lines")
    # Two added lines in a row show that every removed line was listed.
    listed = f"{cut}\n+Plan C Fee $6"
    _promoted_check("Plan B Fee $5", listed, candidate, diff_bound="lines")


def test_incomplete_child_keeps_a_whole_parent_line_quotable() -> None:
    diff = "--- previous\n+++ current\n@@ -1 +1 @@\n-Open\n+Applications suspended"
    candidate = "Applications suspended\n"
    # An incomplete linked document set diff_truncated, but no bound cut it.
    _promoted_check("Applications suspended", diff, candidate, diff_bound=None)
    with pytest.raises(WorkspaceError, match="is not added text"):
        _promoted_check("Applications suspended", diff, candidate, diff_bound="bytes")


def test_review_records_which_bound_cut_its_diff(tmp_path: Path) -> None:
    target_id, _, _ = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    pending = workspace._read_pending(_state(tmp_path), target_id)
    assert pending["diff_bound"] is None
    record = {**pending, "diff_bound": "middle"}
    with pytest.raises(WorkspaceError, match="pending decision is invalid"):
        workspace._validate_pending_context(record)


def test_linked_evidence_needs_no_page_diff(monkeypatch: pytest.MonkeyPatch) -> None:
    added = "\n".join(f"line {index}" for index in range(100_000))
    groups = workspace._diff_groups(f"@@ -1 +1,100000 @@\n-x\n+{added[0:]}")
    assert groups == [([workspace._evidence_text(added.split("\n")[0])], ["x"])]
    diff = "@@ -1 +1,100000 @@\n" + "\n".join(f"+{line}" for line in added.split("\n"))
    assert workspace._diff_groups(diff) == [([workspace._evidence_text(added)], [])]
    monkeypatch.setattr(monitor, "_bounded_diff", _interrupt)
    workspace._check_report_evidence(
        {
            "url": _A,
            "diff": "",
            "link_review": {
                "documents": [
                    {
                        "url": _B,
                        "fidelity": "verbatim",
                        "truncated": False,
                        "text": "Fee $9 now",
                    }
                ]
            },
        },
        f"{_A}\n\n> Fee $9 now\n",
        ["Fee $9 now"],
        candidate=b"short\n" + added.encode(),
        baseline=b"short\n",
    )


def _promoted_at(tmp_path: Path, target_id: str, run_id: str, offset_ns: int) -> None:
    """Stamp the baseline ``offset_ns`` after the start second of ``run_id``."""
    started = datetime.strptime(run_id[:15] + "+0000", "%Y%m%dT%H%M%S%z")
    stamp = int(started.timestamp()) * 10**9 + offset_ns
    snapshot = _state(tmp_path) / "snapshots" / f"{target_id}.txt"
    os.utime(snapshot, ns=(stamp, stamp))


def _in_run_baseline_section(tmp_path: Path) -> tuple[str, str, str]:
    """An earlier version wrote this review's section, then stopped.

    The baseline was promoted within this run's start second (as when an
    earlier run closed just before it started), so ownership is unresolved.
    The stamp is set explicitly: how far apart the two runs really start
    depends on the machine's speed.

    Returns:
        The target ID, the run ID, and the review's revision.
    """
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    _promoted_at(tmp_path, target_id, run_id, 500 * 10**6)
    workspace._write_report(tmp_path, run_id, target_id, f"{_A}\n\n> Limit 5\n")
    pending = workspace._read_pending(_state(tmp_path), target_id)
    assert workspace._section_owner(_state(tmp_path), pending) == "unresolved"
    return target_id, run_id, revision


@pytest.mark.parametrize(
    ("offset_ns", "owner"),
    [
        (-3600 * 10**9, "stale"),
        (-2 * 10**9, "stale"),
        (-(10**9) - 1, "stale"),
        (-(10**9), "unresolved"),
        (-(10**6), "unresolved"),
        (0, "unresolved"),
        (500 * 10**6, "unresolved"),
        (3600 * 10**9, "unresolved"),
    ],
)
def test_section_owner_follows_the_promotion_stamp(
    tmp_path: Path, offset_ns: int, owner: str
) -> None:
    target_id, run_id, _ = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    _promoted_at(tmp_path, target_id, run_id, offset_ns)
    pending = workspace._read_pending(_state(tmp_path), target_id)
    assert workspace._section_owner(_state(tmp_path), pending) == owner


def test_unresolved_section_is_never_kept_or_retracted_silently(
    tmp_path: Path,
) -> None:
    target_id, run_id, revision = _in_run_baseline_section(tmp_path)
    review = cast(
        "list[dict[str, object]]",
        workspace.pending_reviews(tmp_path, target_id=target_id)["reviews"],
    )[0]
    assert review["report_section"] == "unresolved"
    decisions = [
        {"target_id": target_id, "revision": revision, "material": False},
        _limit_decision(target_id, revision, f"{_A}\n\n> Limit 5\n"),
    ]
    for decision in decisions:
        with pytest.raises(WorkspaceError, match="section 'keep'"):
            finalize(tmp_path, decision)
    with pytest.raises(WorkspaceError, match="section 'keep'"):
        workspace.discard_pending(tmp_path, target_id)
    with pytest.raises(WorkspaceError, match="section must be"):
        workspace.discard_pending(tmp_path, target_id, section="maybe")
    assert "> Limit 5" in _report_text(tmp_path, run_id)
    assert workspace.pending_reviews(tmp_path)["reviews"]


@pytest.mark.parametrize("choice", ["retract", "keep"])
def test_unresolved_section_follows_the_discard_choice(
    tmp_path: Path, choice: str
) -> None:
    target_id, run_id, _ = _in_run_baseline_section(tmp_path)
    workspace.discard_pending(tmp_path, target_id, section=choice)
    closed = close_run(tmp_path, run_id=run_id)
    assert [item["action"] for item in closed["not_observed"]] == ["discarded"]  # type: ignore[union-attr,index]
    if choice == "retract":
        assert closed["report_path"] is None
        assert not (tmp_path / "output" / "report" / f"{run_id}.md").exists()
    else:
        assert "> Limit 5" in _report_text(tmp_path, run_id)


def test_interrupted_discard_on_an_unresolved_section_waits_for_a_choice(
    tmp_path: Path,
) -> None:
    target_id, run_id, _ = _in_run_baseline_section(tmp_path)
    state = _state(tmp_path)
    # An earlier version recorded the discard without a choice, then stopped.
    workspace._write_recovery_record(
        state,
        {
            "kind": "cleanup",
            "material": None,
            "purpose": "discard",
            "report_sha256": None,
            "revision": None,
            "run_id": None,
            "target_id": target_id,
            "version": workspace._RECOVERY_RECORD_VERSION,
        },
    )
    listed = workspace.pending_reviews(tmp_path)
    assert listed["reviews"] == []
    assert cast("list[dict[str, str]]", listed["blocked"])[0]["target_id"] == target_id
    assert close_run(tmp_path, run_id=run_id)["blocked"] == 1
    result = workspace.discard_pending(tmp_path, target_id, section="retract")
    assert result == {"action": "discarded", "run_id": run_id, "target_id": target_id}
    assert not (tmp_path / "output" / "report" / f"{run_id}.md").exists()
    assert close_run(tmp_path, run_id=run_id)["action"] == "run_closed"


def test_discard_and_cleanup_records_are_validated() -> None:
    record: dict[str, object] = {
        "kind": "cleanup",
        "material": None,
        "purpose": "discard",
        "report_sha256": None,
        "revision": None,
        "run_id": None,
        "section": "later",
        "target_id": "alpha",
        "version": workspace._RECOVERY_RECORD_VERSION,
    }
    with pytest.raises(WorkspaceError, match="record is invalid"):
        workspace._validate_recovery_record(record, "alpha")
    finalized = workspace._finalize_cleanup_record(
        "alpha",
        "a" * 32,
        material=False,
        report=None,
        run_id="20260101T000000Z-" + "a" * 8,
    )
    with pytest.raises(WorkspaceError, match="record is invalid"):
        workspace._validate_recovery_record({**finalized, "section": "keep"}, "alpha")
    decided = workspace._decision_record(
        "alpha", "a" * 32, "report", "20260101T000000Z-" + "a" * 8
    )
    with pytest.raises(WorkspaceError, match="record is invalid"):
        workspace._validate_recovery_record({**decided, "replaces": "x"}, "alpha")


@pytest.mark.parametrize("material", [True, False])
def test_legacy_decision_settles_the_stale_section_before_promoting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, material: bool
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    _accepted_before_the_run(tmp_path, target_id)
    state = _state(tmp_path)
    workspace._write_report(tmp_path, run_id, "other", "Other section")
    workspace._write_report(tmp_path, run_id, target_id, f"{_A}\n\n> stale\n")
    report = f"{_A}\n\n> Limit 5\n" if material else None
    record = workspace._decision_record(target_id, revision, report, run_id)
    del record["replaces"]
    workspace._write_recovery_record(state, record)
    # Stop after the promotion: the stale verdict must already be durable.
    monkeypatch.setattr(workspace, "_write_report", _interrupt)
    monkeypatch.setattr(workspace, "_remove_report_section", _interrupt)
    with pytest.raises(WorkspaceError, match="interrupted"):
        workspace.pending_reviews(tmp_path)
    monkeypatch.undo()
    upgraded = cast(
        "dict[str, object]", workspace._read_recovery_record(state, target_id)
    )
    assert upgraded["replaces"] == workspace._text_sha256(f"{_A}\n\n> stale")
    workspace.pending_reviews(tmp_path)
    text = _report_text(tmp_path, run_id)
    assert "> stale" not in text
    assert ("> Limit 5" in text) is material


def _legacy_decision(tmp_path: Path, report: str | None) -> tuple[str, str, str]:
    """An earlier version accepted a decision on an unresolved section, then stopped.

    Returns:
        The target ID, the run ID, and the review's revision.
    """
    target_id, run_id, revision = _in_run_baseline_section(tmp_path)
    record = workspace._decision_record(target_id, revision, report, run_id)
    del record["replaces"]
    workspace._write_recovery_record(_state(tmp_path), record)
    return target_id, run_id, revision


def _assert_blocked(tmp_path: Path, target_id: str) -> None:
    listed = workspace.pending_reviews(tmp_path)
    assert listed["reviews"] == []
    assert cast("list[dict[str, str]]", listed["blocked"])[0]["target_id"] == target_id


@pytest.mark.parametrize(
    ("report", "choice"),
    [
        (None, "retract"),
        (None, "keep"),
        (f"{_A}\n\n> Limit 5 (corrected)\n", "retract"),
        (f"{_A}\n\n> Limit 5 (corrected)\n", "keep"),
    ],
)
def test_legacy_decision_on_an_unresolved_section_waits_for_a_choice(
    tmp_path: Path, report: str | None, choice: str
) -> None:
    target_id, run_id, revision = _legacy_decision(tmp_path, report)
    state = _state(tmp_path)
    record = workspace._read_recovery_record(state, target_id)
    _assert_blocked(tmp_path, target_id)
    assert close_run(tmp_path, run_id=run_id)["blocked"] == 1
    with pytest.raises(WorkspaceError, match="section 'keep'"):
        workspace.discard_pending(tmp_path, target_id)
    if report is not None:
        with pytest.raises(WorkspaceError, match="section 'keep'"):
            finalize(tmp_path, _limit_decision(target_id, revision, report))
    # Nothing is published or dropped until the choice is made.
    assert workspace._read_recovery_record(state, target_id) == record
    snapshot = state / "snapshots" / f"{target_id}.txt"
    assert snapshot.read_text() == "Limit 4\n"
    assert "corrected" not in _report_text(tmp_path, run_id)
    result = workspace.discard_pending(tmp_path, target_id, section=choice)
    assert result["action"] == "finalized"
    assert snapshot.read_text() == "Limit 5\n"
    closed = close_run(tmp_path, run_id=run_id)
    # The accepted decision completed, so the review stays observed.
    assert closed["not_observed"] == []
    if report is None and choice == "retract":
        assert closed["report_path"] is None
        return
    text = _report_text(tmp_path, run_id)
    assert ("> Limit 5\n" in text) is (choice == "keep")
    assert ("corrected" in text) is (report is not None)


def test_promoted_legacy_non_material_decision_never_keeps_a_section_silently(
    tmp_path: Path,
) -> None:
    target_id, run_id, revision = _legacy_decision(tmp_path, None)
    state = _state(tmp_path)
    pending = workspace._read_pending(state, target_id)
    # The decision promoted its candidate, then stopped before cleanup.
    workspace._promote_snapshot(
        state,
        target_id=target_id,
        expected_sha256=pending["expected_sha256"],
        candidate_sha256=pending["candidate_sha256"],
    )
    assert workspace._section_owner(state, pending) == "review"
    _assert_blocked(tmp_path, target_id)
    decision = {"target_id": target_id, "revision": revision, "material": False}
    with pytest.raises(WorkspaceError, match="section 'keep'"):
        finalize(tmp_path, decision)
    assert "> Limit 5" in _report_text(tmp_path, run_id)
    result = workspace.discard_pending(tmp_path, target_id, section="retract")
    assert result["action"] == "finalized"
    closed = close_run(tmp_path, run_id=run_id)
    assert closed["report_path"] is None
    assert closed["not_observed"] == []


@pytest.mark.parametrize("kind", ["decided", "archive"])
def test_accepted_second_revision_is_reported_after_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    target_id, run_id, revision = _second_revision_in_a_reported_run(
        tmp_path, monkeypatch
    )
    state = _state(tmp_path)
    second = f"{_A}\n\n> see note\n"
    # An earlier version accepted the second revision, then stopped.
    if kind == "decided":
        record = workspace._decision_record(target_id, revision, second, run_id)
        del record["replaces"]
        workspace._write_recovery_record(state, record)
    else:
        targets = _targets(tmp_path, f"Alpha,{_A},true\n")
        monkeypatch.setattr(workspace, "_complete_archive", _interrupt)
        with pytest.raises(WorkspaceError, match="interrupted"):
            workspace._prepare_archive(tmp_path, state, target_id, second, targets)
        monkeypatch.undo()
        intent = cast(
            "dict[str, object]", workspace._read_recovery_record(state, target_id)
        )
        del intent["replaces"]
        workspace._write_recovery_record(state, intent)
    # The first report looks just like an unaccepted draft: only a person can
    # say the section is kept, and nothing is published or archived until then.
    _assert_blocked(tmp_path, target_id)
    assert "> see note" not in _report_text(tmp_path, run_id)
    assert not list((tmp_path / "internal").glob("evidence/*/committed.json"))
    result = workspace.discard_pending(tmp_path, target_id, section="keep")
    assert result["action"] == "finalized"
    assert ("evidence_path" in result) is (kind == "archive")
    assert workspace.pending_reviews(tmp_path)["reviews"] == []
    text = _report_text(tmp_path, run_id)
    assert text.count(f"<!-- wsum:target {target_id}:start -->") == 1
    assert text.index("> Limit 5") < text.index("> see note")
    # Merging the same report again changes nothing.
    assert workspace._merged_section(
        workspace._report_section(tmp_path, run_id, target_id), second, None
    ) == workspace._report_section(tmp_path, run_id, target_id)


def test_withdrawn_archive_returns_its_frozen_diff_to_the_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets, target_id, revision = _restore_omitted_review(tmp_path)
    state = _state(tmp_path)
    run_id = str(workspace._read_pending(state, target_id)["run_id"])
    report = f"{_A}\n\n> Updated 2 May\n\n> Removed: Updated 1 May\n"
    bad = f"{report}\n{workspace._COVERAGE_START}"
    # An earlier version froze the listed lines, staged and promoted, and
    # then failed on the reserved marker.
    monkeypatch.setattr(workspace, "_withdraw_if_unrenderable", _nothing)
    with pytest.raises(WorkspaceError, match="reserved marker"):
        workspace._prepare_archive(tmp_path, state, target_id, bad, targets)
    monkeypatch.undo()
    snapshot = state / "snapshots" / f"{target_id}.txt"
    assert "Updated 2 May" in snapshot.read_text()
    assert workspace.pending_reviews(tmp_path)["reviews"]
    pending = workspace._read_pending(state, target_id)
    assert "+Updated 2 May" in str(pending["diff"])
    assert pending["diff_bound"] is None
    decision = {
        "target_id": target_id,
        "revision": revision,
        "material": True,
        "report": report,
        "evidence": ["Updated 2 May", "Removed: Updated 1 May"],
    }
    result = finalize(tmp_path, decision, targets=targets, archive_evidence=True)
    assert "evidence_path" in result
    assert "> Updated 2 May" in _report_text(tmp_path, run_id)


def test_restored_diff_at_the_default_bound_counts_as_cut(tmp_path: Path) -> None:
    _, target_id, revision = _restore_omitted_review(tmp_path)
    state = _state(tmp_path)
    run_id = str(workspace._read_pending(state, target_id)["run_id"])
    # Many short lines reach only the line bound: every listed line is whole.
    lines = ["--- previous", "+++ current", *(["+x"] * 198)]
    intent = {"target_id": target_id, "revision": revision, "diff": "\n".join(lines)}
    workspace._restore_frozen_diff(state, intent)
    assert workspace._read_pending(state, target_id)["diff_bound"] == "lines"
    # A listing at the byte bound may end mid-word.
    wide = "\n".join(["--- previous", "+++ current", "+" + "x" * 65_600])[:65_536]
    workspace._restore_frozen_diff(state, {**intent, "diff": wide})
    assert workspace._read_pending(state, target_id)["diff_bound"] == "bytes"
    diff = wide
    # Another revision's intent never rewrites this review.
    workspace._restore_frozen_diff(state, {**intent, "revision": "b" * 32, "diff": "x"})
    assert workspace._read_pending(state, target_id)["diff"] == diff
    workspace._remove_pending(state, target_id)
    workspace._restore_frozen_diff(state, intent)
    assert run_id


def test_accepted_decision_reserves_its_room_in_the_run_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets = _targets(tmp_path)
    ids = _ids(targets)
    run_id = _check(tmp_path, targets)
    for target_id in ids.values():
        _ingest(tmp_path, targets, target_id, run_id, "Limit 4\n")
    close_run(tmp_path, run_id=run_id)
    run_id = _check(tmp_path, targets)
    revisions = {
        url: str(_ingest(tmp_path, targets, target_id, run_id, "Limit 5\n")["revision"])
        for url, target_id in ids.items()
    }
    padding = "x" * 3000
    decisions = {
        url: _limit_decision(ids[url], revisions[url], f"{url}\n\n> Limit 5\n{padding}")
        for url in (_A, _B)
    }
    # A's decision is accepted, then interrupted before its section is written.
    monkeypatch.setattr(workspace, "_write_report", _interrupt)
    with pytest.raises(WorkspaceError, match="interrupted"):
        finalize(tmp_path, decisions[_A])
    monkeypatch.undo()
    both = workspace._render_run_report(
        run_id,
        ids[_B],
        str(decisions[_B]["report"]),
        workspace._render_run_report(
            run_id, ids[_A], str(decisions[_A]["report"]), None
        ).encode(),
    )
    # Each fits on its own, but not both: B cannot take A's room.
    monkeypatch.setattr(workspace, "_MAX_SNAPSHOT_BYTES", len(both.encode()) - 1)
    with pytest.raises(WorkspaceError, match="report size is invalid"):
        finalize(tmp_path, decisions[_B])
    assert workspace._read_recovery_record(_state(tmp_path), ids[_B]) is None
    assert finalize(tmp_path, decisions[_A])["action"] == "finalized"
    assert padding in _report_text(tmp_path, run_id)


def test_line_set_header_alone_is_no_change() -> None:
    assert workspace._diff_groups(f"@@ {monitor.LINE_SET_DIFF_NOTICE} @@") == []


def test_legacy_decision_without_a_section_completes_as_written(
    tmp_path: Path,
) -> None:
    target_id, run_id, revision = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    state = _state(tmp_path)
    record = workspace._decision_record(
        target_id, revision, f"{_A}\n\n> Limit 5\n", run_id
    )
    del record["replaces"]
    workspace._write_recovery_record(state, record)
    assert workspace.pending_reviews(tmp_path)["reviews"] == []
    assert "> Limit 5" in _report_text(tmp_path, run_id)


def test_other_runs_and_dismissals_reserve_no_room(tmp_path: Path) -> None:
    targets = _targets(tmp_path)
    ids = _ids(targets)
    run_id = _check(tmp_path, targets)
    for target_id in ids.values():
        _ingest(tmp_path, targets, target_id, run_id, "Limit 4\n")
    close_run(tmp_path, run_id=run_id)
    run_id = _check(tmp_path, targets)
    for target_id in ids.values():
        review = _ingest(tmp_path, targets, target_id, run_id, "Limit 5\n")
        workspace._write_recovery_record(
            _state(tmp_path),
            workspace._decision_record(
                target_id, str(review["revision"]), None, run_id
            ),
        )
    assert workspace._outstanding_sections(tmp_path, run_id, ids[_A]) == []


def test_retried_discard_reports_the_discard_it_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_id, run_id, _ = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    monkeypatch.setattr(workspace, "_settle_discarded_review", _interrupt)
    with pytest.raises(WorkspaceError, match="interrupted"):
        workspace.discard_pending(tmp_path, target_id)
    monkeypatch.undo()
    assert workspace.discard_pending(tmp_path, target_id) == {
        "action": "discarded",
        "run_id": run_id,
        "target_id": target_id,
    }
    # A discard interrupted after removing the review reports no run.
    workspace._write_recovery_record(
        _state(tmp_path),
        {
            "kind": "cleanup",
            "material": None,
            "purpose": "discard",
            "report_sha256": None,
            "revision": None,
            "run_id": None,
            "section": None,
            "target_id": target_id,
            "version": workspace._RECOVERY_RECORD_VERSION,
        },
    )
    assert workspace.discard_pending(tmp_path, target_id)["run_id"] is None


# --- Review 6261260767 follow-ups ---


def test_page_line_like_a_file_header_stays_in_its_change() -> None:
    rows = [f"row {index}" for index in range(3000)]
    old = "\n".join(["Header", "-- previous", *rows, "May Fee $5"]) + "\n"
    new = "\n".join([*rows, "June Fee $5"]) + "\n"
    result = monitor.compare_text(new, old, max_diff_lines=200)
    diff = str(result["diff"])
    # The removed page line "-- previous" is listed as "--- previous".
    assert diff.count("--- previous") == 2
    _promoted_check("June Fee $5", diff, new, diff_bound=None)
    for bound in ({"diff_bound": None}, {}):
        with pytest.raises(WorkspaceError, match="is not added text"):
            _promoted_check("Fee $5", diff, new, **bound)


def test_legacy_truncated_review_is_clipped_only_at_the_byte_bound() -> None:
    candidate = "Applications suspended\n"
    head = "--- previous\n+++ current\n@@ -1,2 +1,2 @@\n-"
    tail = "\n+Applications suspended"
    # A review from an earlier version, truncated by an incomplete child.
    _promoted_check("Applications suspended", head + "Open" + tail, candidate)
    padding = "y" * (monitor._DEFAULT_MAX_DIFF_BYTES - len(head) - len(tail))
    with pytest.raises(WorkspaceError, match="is not added text"):
        _promoted_check("Applications suspended", head + padding + tail, candidate)


def test_restored_diff_is_synced_again_when_a_retry_finds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, target_id, revision = _restore_omitted_review(tmp_path)
    state = _state(tmp_path)
    diff = "--- previous\n+++ current\n@@ -1 +1 @@\n-Updated 1 May\n+Updated 2 May"
    intent = {"target_id": target_id, "revision": revision, "diff": diff}
    directory = workspace._pending_paths(state, target_id)[0].parent
    original = workspace._fsync_directory
    synced: list[Path] = []

    def fsync(path: Path) -> None:
        if path == directory:
            synced.append(path)
            if len(synced) < 3:
                raise OSError
        original(path)

    monkeypatch.setattr(workspace, "_fsync_directory", fsync)
    with pytest.raises(WorkspaceError, match="cannot fsync pending directory"):
        workspace._restore_frozen_diff(state, intent)
    # The replacement is visible, but its rename is not yet known durable.
    assert workspace._read_pending(state, target_id)["diff"] == diff
    with pytest.raises(WorkspaceError, match="cannot fsync pending directory"):
        workspace._restore_frozen_diff(state, intent)
    workspace._restore_frozen_diff(state, intent)
    assert len(synced) == 3


def _two_reviews(
    tmp_path: Path, rows: str | None = None
) -> tuple[dict[str, str], str, dict[str, str]]:
    """Return the target IDs, the run ID, and the revisions of two reviews."""
    targets = _targets(tmp_path, rows)
    ids = _ids(targets)
    run_id = _check(tmp_path, targets)
    for target_id in ids.values():
        _ingest(tmp_path, targets, target_id, run_id, "Limit 4\n")
    close_run(tmp_path, run_id=run_id)
    run_id = _check(tmp_path, targets)
    revisions = {
        url: str(_ingest(tmp_path, targets, target_id, run_id, "Limit 5\n")["revision"])
        for url, target_id in ids.items()
    }
    return ids, run_id, revisions


def test_unwritable_other_decision_never_withdraws_a_valid_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids, run_id, revisions = _two_reviews(tmp_path)
    state = _state(tmp_path)
    small = _limit_decision(ids[_A], revisions[_A], f"{_A}\n\n> Limit 5\n")
    huge = f"{_B}\n\n> Limit 5\n" + "x" * 100_000
    # An earlier version accepted B's oversized report; A is accepted too.
    workspace._write_recovery_record(
        state, workspace._decision_record(ids[_B], revisions[_B], huge, run_id)
    )
    monkeypatch.setattr(workspace, "_write_report", _interrupt)
    with pytest.raises(WorkspaceError, match="interrupted"):
        finalize(tmp_path, small)
    monkeypatch.undo()
    alone = workspace._render_run_report(run_id, ids[_A], str(small["report"]), None)
    # A fits; B never fits, even without A.
    monkeypatch.setattr(workspace, "_MAX_SNAPSHOT_BYTES", len(alone.encode()) + 50_000)
    assert finalize(tmp_path, small)["action"] == "finalized"
    assert "> Limit 5" in _report_text(tmp_path, run_id)
    with pytest.raises(WorkspaceError, match="report size is invalid"):
        finalize(tmp_path, _limit_decision(ids[_B], revisions[_B], huge))
    assert workspace._read_recovery_record(state, ids[_B]) is None


def test_reservation_never_spends_room_an_unwritten_replacement_frees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids, run_id, revisions = _two_reviews(tmp_path)
    state = _state(tmp_path)
    # A's stale section is large; its accepted correction is small and unwritten.
    workspace._write_report(tmp_path, run_id, ids[_A], f"{_A}\n\n" + "s" * 3000)
    stale = cast("str", workspace._report_section(tmp_path, run_id, ids[_A]))
    correction = f"{_A}\n\n> Limit 5\n"
    workspace._write_recovery_record(
        state,
        workspace._decision_record(
            ids[_A], revisions[_A], correction, run_id, workspace._text_sha256(stale)
        ),
    )
    b_report = f"{_B}\n\n> Limit 5\n" + "x" * 2000
    merged = workspace._render_run_report(
        run_id,
        ids[_B],
        b_report,
        workspace._render_run_report(run_id, ids[_A], correction, None).encode(),
    )
    # The merged report fits, but writing B before A's correction would not.
    monkeypatch.setattr(workspace, "_MAX_SNAPSHOT_BYTES", len(merged.encode()) + 100)
    decision = _limit_decision(ids[_B], revisions[_B], b_report)
    with pytest.raises(WorkspaceError, match="report size is invalid"):
        finalize(tmp_path, decision)
    assert workspace._read_recovery_record(state, ids[_B]) is None
    snapshot = state / "snapshots" / f"{ids[_B]}.txt"
    assert snapshot.read_text() == "Limit 4\n"
    # Once A's correction is written, B fits.
    assert (
        finalize(tmp_path, _limit_decision(ids[_A], revisions[_A], correction))[
            "action"
        ]
        == "finalized"
    )
    assert finalize(tmp_path, decision)["action"] == "finalized"
    text = _report_text(tmp_path, run_id)
    assert "s" * 3000 not in text
    assert "x" * 2000 in text


def test_retried_discard_still_names_unread_linked_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_id, _ = _linked_review(tmp_path, [{"url": _B, "error": "HTTP 404"}])
    monkeypatch.setattr(workspace, "_settle_discarded_review", _interrupt)
    with pytest.raises(WorkspaceError, match="interrupted"):
        workspace.discard_pending(tmp_path, target_id)
    monkeypatch.undo()
    assert workspace.discard_pending(tmp_path, target_id)["unverified_links"] == [_B]


def test_unresolved_other_section_is_reserved_as_kept(tmp_path: Path) -> None:
    report = f"{_A}\n\n> Limit 5 (corrected)\n"
    target_id, run_id, _ = _legacy_decision(tmp_path, report)
    assert workspace._outstanding_sections(tmp_path, run_id, "other") == [
        (target_id, report, None)
    ]


def test_reserved_marker_in_another_decision_reserves_no_room(
    tmp_path: Path,
) -> None:
    ids, run_id, revisions = _two_reviews(tmp_path)
    bad = f"{_B}\n\n> Limit 5\n{workspace._COVERAGE_START}"
    workspace._write_recovery_record(
        _state(tmp_path),
        workspace._decision_record(ids[_B], revisions[_B], bad, run_id),
    )
    report = f"{_A}\n\n> Limit 5\n"
    assert (
        finalize(tmp_path, _limit_decision(ids[_A], revisions[_A], report))["action"]
        == "finalized"
    )


def test_legacy_decision_whose_report_is_written_completes_as_is(
    tmp_path: Path,
) -> None:
    # The unresolved section is exactly the accepted report: it was written.
    target_id, run_id, _ = _legacy_decision(tmp_path, f"{_A}\n\n> Limit 5\n")
    assert workspace.pending_reviews(tmp_path) == {"reviews": []}
    text = _report_text(tmp_path, run_id)
    assert text.count("> Limit 5") == 1
    assert workspace._read_recovery_record(_state(tmp_path), target_id) is None


def test_legacy_archive_without_a_section_completes_as_frozen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_id, run_id, _ = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    state = _state(tmp_path)
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    monkeypatch.setattr(workspace, "_complete_archive", _interrupt)
    with pytest.raises(WorkspaceError, match="interrupted"):
        workspace._prepare_archive(
            tmp_path, state, target_id, f"{_A}\n\n> Limit 5\n", targets
        )
    monkeypatch.undo()
    intent = cast(
        "dict[str, object]", workspace._read_recovery_record(state, target_id)
    )
    del intent["replaces"]
    workspace._write_recovery_record(state, intent)
    assert workspace.pending_reviews(tmp_path) == {"reviews": []}
    assert "> Limit 5" in _report_text(tmp_path, run_id)
    assert list((tmp_path / "internal").glob("evidence/*/committed.json"))


# --- Review 6262217102 follow-ups ---


@pytest.mark.parametrize("material", [True, False])
def test_accepted_decision_is_written_after_the_room_others_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, material: bool
) -> None:
    ids, run_id, revisions = _two_reviews(tmp_path)
    state = _state(tmp_path)
    # A's stale section is large; its accepted correction (or retraction)
    # frees that room, but is not written yet.
    workspace._write_report(tmp_path, run_id, ids[_A], f"{_A}\n\n" + "s" * 3000)
    stale = cast("str", workspace._report_section(tmp_path, run_id, ids[_A]))
    correction = f"{_A}\n\n> Limit 5\n" if material else None
    workspace._write_recovery_record(
        state,
        workspace._decision_record(
            ids[_A], revisions[_A], correction, run_id, workspace._text_sha256(stale)
        ),
    )
    # An earlier version accepted B without checking its room.
    b_report = f"{_B}\n\n> Limit 5\n" + "x" * 2000
    workspace._write_recovery_record(
        state, workspace._decision_record(ids[_B], revisions[_B], b_report, run_id)
    )
    after = workspace._render_run_report(
        run_id,
        ids[_B],
        b_report,
        None
        if correction is None
        else workspace._render_run_report(run_id, ids[_A], correction, None).encode(),
    )
    # B fits once A frees its room, but not beside A's stale section.
    monkeypatch.setattr(workspace, "_MAX_SNAPSHOT_BYTES", len(after.encode()) + 100)
    assert (
        finalize(tmp_path, _limit_decision(ids[_B], revisions[_B], b_report))["action"]
        == "finalized"
    )
    assert workspace._read_recovery_record(state, ids[_A]) is None
    assert workspace.pending_reviews(tmp_path) == {"reviews": []}
    text = _report_text(tmp_path, run_id)
    assert "s" * 3000 not in text
    assert "x" * 2000 in text
    assert ("> Limit 5\n" in text.split(ids[_B])[0]) is material


def test_fresh_decision_never_spends_room_an_accepted_one_needs_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids, run_id, revisions = _two_reviews(
        tmp_path, f"Alpha,{_A},true\nBeta,{_B},true\nGamma,{_GAMMA},true\n"
    )
    state = _state(tmp_path)
    workspace._write_report(tmp_path, run_id, ids[_A], f"{_A}\n\n" + "s" * 2500)
    stale = cast("str", workspace._report_section(tmp_path, run_id, ids[_A]))
    correction = f"{_A}\n\n> Limit 5\n"
    workspace._write_recovery_record(
        state,
        workspace._decision_record(
            ids[_A], revisions[_A], correction, run_id, workspace._text_sha256(stale)
        ),
    )
    b_report = f"{_B}\n\n> Limit 5\n" + "x" * 3000
    workspace._write_recovery_record(
        state, workspace._decision_record(ids[_B], revisions[_B], b_report, run_id)
    )
    c_report = f"{_GAMMA}\n\n> Limit 5\n" + "y" * 1500
    report_path = tmp_path / "output" / "report" / f"{run_id}.md"
    now = workspace._render_run_report(
        run_id, ids[_GAMMA], c_report, report_path.read_bytes()
    ).encode()
    monkeypatch.setattr(workspace, "_MAX_SNAPSHOT_BYTES", len(now) + 100)
    # C fits now, and B never fits beside A's stale section; but once A is
    # written, B fits only without C.
    with pytest.raises(WorkspaceError, match="report size is invalid"):
        finalize(tmp_path, _limit_decision(ids[_GAMMA], revisions[_GAMMA], c_report))
    assert workspace._read_recovery_record(state, ids[_GAMMA]) is None
    listed = workspace.pending_reviews(tmp_path)
    assert [review["target_id"] for review in listed["reviews"]] == [ids[_GAMMA]]  # type: ignore[union-attr,index]
    text = _report_text(tmp_path, run_id)
    assert "x" * 3000 in text
    assert "y" * 1500 not in text


def test_room_others_free_is_written_once_per_recovery(
    tmp_path: Path,
) -> None:
    ids, run_id, revisions = _two_reviews(tmp_path)
    state = _state(tmp_path)
    workspace._write_report(tmp_path, run_id, ids[_A], f"{_A}\n\n" + "s" * 3000)
    stale = cast("str", workspace._report_section(tmp_path, run_id, ids[_A]))
    workspace._write_recovery_record(
        state,
        workspace._decision_record(
            ids[_A], revisions[_A], None, run_id, workspace._text_sha256(stale)
        ),
    )
    # A recovery already freeing A's room never starts it again.
    token = workspace._SHRINKS_IN_PROGRESS.set(frozenset({ids[_A]}))
    try:
        workspace._write_shrinking_decisions(tmp_path, run_id, ids[_B])
    finally:
        workspace._SHRINKS_IN_PROGRESS.reset(token)
    assert workspace._read_recovery_record(state, ids[_A]) is not None
    workspace._write_shrinking_decisions(tmp_path, run_id, ids[_B])
    assert workspace._read_recovery_record(state, ids[_A]) is None
    assert not (tmp_path / "output" / "report" / f"{run_id}.md").exists()


def test_unwritable_smaller_replacement_frees_no_room() -> None:
    run_id = "20260101T000000Z-" + "a" * 8
    existing = workspace._render_run_report(run_id, "alpha", "s" * 100, None).encode()
    stale = workspace._text_sha256("s" * 100)
    bad = f"short {workspace._COVERAGE_START}"
    shrunk, merged, shrinking = workspace._shrunk_report(
        run_id, existing, [("alpha", bad, stale), ("beta", None, stale)]
    )
    assert shrunk == existing
    assert merged == [("alpha", bad)]
    assert shrinking == []


def _promoted_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> tuple[str, str, str]:
    """An earlier version accepted an unwritable report and promoted, then failed.

    The review's run section is unresolved: a draft or an earlier report.

    Returns:
        The target ID, the run ID, and the review's revision.
    """
    bad = f"{_A}\n\n> Limit 5 (corrected)\n{workspace._COVERAGE_START}"
    target_id, run_id, revision = _in_run_baseline_section(tmp_path)
    state = _state(tmp_path)
    pending = workspace._read_pending(state, target_id)
    if kind == "decided":
        record = workspace._decision_record(target_id, revision, bad, run_id)
        workspace._promote_snapshot(
            state,
            target_id=target_id,
            expected_sha256=pending["expected_sha256"],
            candidate_sha256=pending["candidate_sha256"],
        )
    else:
        targets = _targets(tmp_path, f"Alpha,{_A},true\n")
        monkeypatch.setattr(workspace, "_withdraw_if_unrenderable", _nothing)
        with pytest.raises(WorkspaceError, match="reserved marker"):
            workspace._prepare_archive(tmp_path, state, target_id, bad, targets)
        monkeypatch.undo()
        record = cast(
            "dict[str, object]", workspace._read_recovery_record(state, target_id)
        )
    del record["replaces"]
    workspace._write_recovery_record(state, record)
    assert workspace._section_owner(state, pending) == "review"
    return target_id, run_id, revision


@pytest.mark.parametrize("kind", ["decided", "archive"])
@pytest.mark.parametrize("choice", ["keep", "retract"])
def test_withdrawn_legacy_decision_keeps_the_section_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, choice: str
) -> None:
    target_id, run_id, revision = _promoted_legacy(tmp_path, monkeypatch, kind)
    state = _state(tmp_path)
    _assert_blocked(tmp_path, target_id)
    with pytest.raises(WorkspaceError, match="withdrawn"):
        workspace.discard_pending(tmp_path, target_id, section=choice)
    # The choice is applied, and the review waits for a corrected decision.
    assert workspace._read_recovery_record(state, target_id) is None
    listed = workspace.pending_reviews(tmp_path)
    assert [review["target_id"] for review in listed["reviews"]] == [target_id]  # type: ignore[union-attr,index]
    assert "report_section" not in workspace._pending_review(state, target_id)
    report_path = tmp_path / "output" / "report" / f"{run_id}.md"
    assert report_path.exists() is (choice == "keep")
    corrected = f"{_A}\n\n> Limit 5 (corrected)\n"
    result = finalize(
        tmp_path,
        _limit_decision(target_id, revision, corrected),
        targets=_targets(tmp_path, f"Alpha,{_A},true\n"),
        archive_evidence=kind == "archive",
    )
    assert result["action"] == "finalized"
    closed = close_run(tmp_path, run_id=run_id)
    assert closed["not_observed"] == []
    text = _report_text(tmp_path, run_id)
    assert "corrected" in text
    assert ("> Limit 5\n" in text) is (choice == "keep")


@pytest.mark.parametrize("choice", ["keep", "retract"])
def test_discarding_after_a_withdrawal_follows_the_section_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, choice: str
) -> None:
    target_id, run_id, _ = _promoted_legacy(tmp_path, monkeypatch, "decided")
    state = _state(tmp_path)
    # The choice is recorded, then the withdrawal stops before acting on it.
    monkeypatch.setattr(workspace, "_retract_settled_section", _nothing)
    with pytest.raises(WorkspaceError, match="withdrawn"):
        workspace.discard_pending(tmp_path, target_id, section=choice)
    monkeypatch.undo()
    assert "> Limit 5" in _report_text(tmp_path, run_id)
    # Discarding needs no repeated choice and never reads the section as
    # this review's committed report.
    assert workspace.discard_pending(tmp_path, target_id)["action"] == "discarded"
    closed = close_run(tmp_path, run_id=run_id)
    assert [item["action"] for item in closed["not_observed"]] == ["discarded"]  # type: ignore[union-attr,index]
    assert (closed["report_path"] is None) is (choice == "retract")
    assert workspace._read_recovery_record(state, target_id) is None


@pytest.mark.parametrize("settled", ["stale", "kept"])
def test_withdrawn_promoted_decision_accepts_a_corrected_one(
    tmp_path: Path, settled: str
) -> None:
    bad = f"{_A}\n\n> Limit 5 (corrected)\n{workspace._COVERAGE_START}"
    target_id, run_id, revision = _in_run_baseline_section(tmp_path)
    state = _state(tmp_path)
    section = cast("str", workspace._report_section(tmp_path, run_id, target_id))
    replaces = workspace._text_sha256(section) if settled == "stale" else None
    workspace._write_recovery_record(
        state, workspace._decision_record(target_id, revision, bad, run_id, replaces)
    )
    pending = workspace._read_pending(state, target_id)
    workspace._promote_snapshot(
        state,
        target_id=target_id,
        expected_sha256=pending["expected_sha256"],
        candidate_sha256=pending["candidate_sha256"],
    )
    with pytest.raises(WorkspaceError, match="withdrawn"):
        finalize(tmp_path, _limit_decision(target_id, revision, bad))
    corrected = f"{_A}\n\n> Limit 5 (corrected)\n"
    result = finalize(tmp_path, _limit_decision(target_id, revision, corrected))
    assert result["action"] == "finalized"
    text = _report_text(tmp_path, run_id)
    assert "corrected" in text
    assert ("> Limit 5\n" in text) is (settled == "kept")


def test_section_choice_binds_only_its_section(tmp_path: Path) -> None:
    target_id, run_id, _ = _in_run_baseline_section(tmp_path)
    state = _state(tmp_path)
    workspace._record_section_choice(state, target_id, "keep")
    pending = workspace._read_pending(state, target_id)
    section = workspace._report_section(tmp_path, run_id, target_id)
    assert workspace._settled_choice(pending, section) == "keep"
    assert workspace._settled_choice(pending, "another section") is None
    assert workspace._settled_choice(pending, None) is None
    # Recording the same choice again changes nothing.
    workspace._record_section_choice(state, target_id, "keep")
    assert workspace._read_pending(state, target_id) == pending
    workspace._remove_report_section(tmp_path, run_id, target_id)
    workspace._record_section_choice(state, target_id, "retract")
    assert workspace._read_pending(state, target_id) == pending
    workspace._remove_pending(state, target_id)
    workspace._record_section_choice(state, target_id, "retract")


@pytest.mark.parametrize(
    "settled",
    [
        "keep",
        {"choice": "maybe", "sha256": "a" * 64},
        {"choice": "keep", "sha256": "x"},
        {"choice": "keep", "sha256": 1},
        {"choice": "keep"},
    ],
)
def test_invalid_section_choice_is_rejected(tmp_path: Path, settled: object) -> None:
    target_id, _, _ = _limit_review(tmp_path, "Limit 4\n", "Limit 5\n")
    state = _state(tmp_path)
    pending = workspace._read_pending(state, target_id)
    path = workspace._pending_paths(state, target_id)[0]
    path.write_text(json.dumps({**pending, "settled_section": settled}))
    with pytest.raises(WorkspaceError, match="pending decision is invalid"):
        workspace._read_pending(state, target_id)


def test_agent_fetch_never_requests_a_blocked_target(tmp_path: Path) -> None:
    target_id, run_id, _ = _legacy_decision(tmp_path, None)
    targets = _targets(tmp_path)
    ids = _ids(targets)
    result = check(tmp_path, targets, compact=True, agent_fetch=True)
    outcomes = {
        str(item["target_id"]): item
        for item in cast("list[dict[str, object]]", result["targets"])
    }
    assert outcomes[target_id]["action"] == "error"
    assert "section 'keep'" in str(outcomes[target_id]["error"])
    assert outcomes[ids[_B]]["action"] == "agent_fetch_required"
    manifest = _manifest(tmp_path, str(result["run_id"]))
    assert list(cast("dict[str, object]", manifest["targets"])) == [ids[_B]]
    # The blocked target's run is not handed off to the new run.
    entry = cast("dict[str, dict[str, object]]", _manifest(tmp_path, run_id)["targets"])
    assert "handed_off_to" not in cast("dict[str, object]", entry[target_id]["outcome"])


def test_other_runs_accepted_reports_reserve_no_room(tmp_path: Path) -> None:
    ids, run_id, revisions = _two_reviews(tmp_path)
    other_run = "20260101T000000Z-" + "b" * 8
    workspace._write_recovery_record(
        _state(tmp_path),
        workspace._decision_record(ids[_B], revisions[_B], "report", other_run),
    )
    assert workspace._outstanding_sections(tmp_path, run_id, ids[_A]) == []


def _accepted_before_room(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, str], str, dict[str, str]]:
    """A (listed first) was accepted too large to write before Gamma shrinks.

    Returns:
        The target IDs, the run ID, and the revisions.
    """
    ids, run_id, revisions = _two_reviews(
        tmp_path, f"Alpha,{_A},true\nGamma,{_GAMMA},true\n"
    )
    state = _state(tmp_path)
    workspace._write_report(tmp_path, run_id, ids[_GAMMA], f"{_GAMMA}\n\n" + "s" * 3000)
    stale = cast("str", workspace._report_section(tmp_path, run_id, ids[_GAMMA]))
    correction = f"{_GAMMA}\n\n> Limit 5\n"
    workspace._write_recovery_record(
        state,
        workspace._decision_record(
            ids[_GAMMA],
            revisions[_GAMMA],
            correction,
            run_id,
            workspace._text_sha256(stale),
        ),
    )
    a_report = f"{_A}\n\n> Limit 5\n" + "x" * 2000
    workspace._write_recovery_record(
        state, workspace._decision_record(ids[_A], revisions[_A], a_report, run_id)
    )
    after = workspace._render_run_report(
        run_id,
        ids[_A],
        a_report,
        workspace._render_run_report(run_id, ids[_GAMMA], correction, None).encode(),
    )
    monkeypatch.setattr(workspace, "_MAX_SNAPSHOT_BYTES", len(after.encode()) + 100)
    return ids, run_id, revisions


def test_listing_writes_room_a_later_target_frees_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids, run_id, _ = _accepted_before_room(tmp_path, monkeypatch)
    assert workspace.pending_reviews(tmp_path) == {"reviews": []}
    text = _report_text(tmp_path, run_id)
    assert "s" * 3000 not in text
    assert "x" * 2000 in text
    assert workspace._read_recovery_record(_state(tmp_path), ids[_A]) is None


def test_decision_waiting_for_room_stays_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids, run_id, revisions = _accepted_before_room(tmp_path, monkeypatch)
    state = _state(tmp_path)
    record = workspace._read_recovery_record(state, ids[_A])
    recover = workspace._recover_pending

    def blocked(state: Path, target_id: str, **kwargs: str | None) -> object:
        if target_id == ids[_GAMMA]:
            _interrupt()
        return recover(state, target_id, **kwargs)

    # Gamma cannot complete now: A waits, accepted, instead of being withdrawn.
    monkeypatch.setattr(workspace, "_recover_pending", blocked)
    decision = _limit_decision(
        ids[_A], revisions[_A], str(cast("dict[str, object]", record)["report"])
    )
    with pytest.raises(WorkspaceError, match="free room"):
        finalize(tmp_path, decision)
    monkeypatch.setattr(workspace, "_recover_pending", recover)
    assert workspace._read_recovery_record(state, ids[_A]) == record
    # A listing shows A as blocked while Gamma, listed later, completes.
    monkeypatch.setattr(workspace, "_write_shrinking_decisions", _nothing)
    listed = workspace.pending_reviews(tmp_path)
    assert listed["reviews"] == []
    assert [item["target_id"] for item in listed["blocked"]] == [ids[_A]]  # type: ignore[union-attr,index]
    assert workspace._read_recovery_record(state, ids[_GAMMA]) is None
    assert finalize(tmp_path, decision)["action"] == "finalized"
    assert "x" * 2000 in _report_text(tmp_path, run_id)
