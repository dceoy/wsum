"""Fail-closed observation, run-coverage, baseline and report-evidence rules."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import json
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
    workspace.discard_pending(tmp_path, ids[_GAMMA])
    closed = close_run(tmp_path, run_id=first)
    assert closed["report_path"] is None
    assert [
        item["action"]
        for item in cast("list[dict[str, object]]", closed["not_observed"])
    ] == ["superseded", "removed"]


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
            "not in the review's added text",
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
    with pytest.raises(WorkspaceError, match="not in the review's added text"):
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
    assert ":text:" not in snapshot.read_text()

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
    assert ":text:" in snapshot.read_text()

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
    current = "Body two\n[a:href:sha256:" + "a" * 64 + ":text:sha256:" + "b" * 64 + "]"
    previous = "Body one\n[a:href:sha256:" + "a" * 64 + "]"
    result = monitor.compare_text(
        current, previous, max_diff_lines=50, compare_navigation_markers=True
    )
    assert result["status"] == "changed"
    assert ":text:" not in str(result["diff"])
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
    assert again["coverage"] == "recorded"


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
    with pytest.raises(WorkspaceError, match="not in the review's added text"):
        workspace._check_report_evidence(
            pending, f"{_A} Old limit", ["Old limit"], candidate=b"", baseline=None
        )
    with pytest.raises(WorkspaceError, match="not in the review's removed text"):
        workspace._check_report_evidence(
            pending,
            f"{_A} Removed: New limit",
            ["Removed: New limit"],
            candidate=b"",
            baseline=None,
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
            baseline=None,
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


def test_change_with_an_omitted_diff_can_be_finalized(tmp_path: Path) -> None:
    targets = _targets(tmp_path, f"Alpha,{_A},true\n")
    target_id = _ids(targets)[_A]
    old = "".join(f"row {index}\n" for index in range(2001))
    run_id = _check(tmp_path, targets)
    _ingest(tmp_path, targets, target_id, run_id, old)
    close_run(tmp_path, run_id=run_id)
    run_id = _check(tmp_path, targets)
    review = _ingest(tmp_path, targets, target_id, run_id, old + "Limit is 5.\n")
    assert review["action"] == "review"
    assert "diff omitted" in str(
        workspace._read_pending(_state(tmp_path), target_id)["diff"]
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
