"""Tests for the ``items`` fidelity: structured update entries as a seen-item ledger."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import pytest
import workspace
from workspace import WorkspaceError, load_targets

if TYPE_CHECKING:
    from pathlib import Path

_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
_COPY = "2026-12-12 11:00 UTC"


def _targets(tmp_path: Path) -> tuple[Path, str]:
    targets = tmp_path / "targets.csv"
    targets.write_text(
        "name,url,keywords,enabled\nNews,https://news.example/,,true\n",
        encoding="utf-8",
    )
    return targets, str(load_targets(targets)[0]["target_id"])


def _open_run(root: Path, target_id: str, run_number: int) -> str:
    run_id = f"20261001T00000{run_number}Z-deadbeef"
    state = root / "internal" / "state"
    state.mkdir(parents=True, exist_ok=True)
    workspace._write_run_manifest(
        state,
        {
            "schema": "wsum.run/1",
            "run_id": run_id,
            "targets": {target_id: {"name": "News", "outcome": None}},
        },
    )
    return run_id


class _Site:
    """Drive one target through successive item-mode ingests."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.targets, self.target_id = _targets(tmp_path)
        self.runs = 0

    def ingest(
        self,
        items: list[dict[str, object]],
        retrieved_at: str | None = _COPY,
        **options: Any,  # ruff: ignore[any-type]
    ) -> dict[str, object]:
        self.runs += 1
        run_id = _open_run(self.root, self.target_id, self.runs)
        path = self.root / f"items-{self.runs}.json"
        path.write_text(
            json.dumps({"items": items, "retrieved_at": retrieved_at}),
            encoding="utf-8",
        )
        options.setdefault("now", _NOW)
        return workspace.ingest_agent_fetch(
            self.root,
            self.targets,
            target_id=self.target_id,
            run_id=run_id,
            input_path=path,
            fidelity="items",
            **options,
        )

    def snapshot(self) -> str:
        path = self.root / "internal" / "state" / "snapshots" / f"{self.target_id}.txt"
        return path.read_text(encoding="utf-8")

    def diff(self) -> str:
        pending = workspace.pending_reviews(
            self.root, targets=self.targets, target_id=self.target_id
        )
        reviews = cast("list[dict[str, Any]]", pending["reviews"])
        return str(reviews[0]["diff"])


def _item(
    title: str, url: str | None = None, date: str | None = None
) -> dict[str, object]:
    return {"title": title, "date": date, "url": url}


def test_items_baseline_then_unchanged_despite_rewording_and_reordering(
    tmp_path: Path,
) -> None:
    site = _Site(tmp_path)
    first = [
        _item("Post one", "https://news.example/p/1", "Dec 1"),
        _item("Post two", "https://news.example/p/2/"),
        _item("Changelog 1.2"),
    ]
    result = site.ingest(first)
    assert result["action"] == "baseline_created"
    assert result["new_items"] == 3
    assert result["retrieved_at"] == "2026-12-12T11:00Z"
    assert site.snapshot() == (
        "wsum-items/1 copy=2026-12-12T11:00Z\n"
        "- Post one | Dec 1 | https://news.example/p/1\n"
        "- Post two | - | https://news.example/p/2/\n"
        "- Changelog 1.2 | - | -\n"
    )
    again = [
        _item("Changelog   1.2!"),
        _item("Second post", "https://NEWS.example/p/2?utm_source=x#top"),
    ]
    result = site.ingest(again, retrieved_at="2026-12-12T11:30:00Z")
    assert result["action"] == "unchanged"
    assert result["new_items"] == 0


def test_items_new_entry_triggers_review_with_only_the_new_line(
    tmp_path: Path,
) -> None:
    site = _Site(tmp_path)
    site.ingest([_item("Old", "https://news.example/old")])
    result = site.ingest(
        [
            _item(
                "New | big", "https://news.example:8443/new?id=7&ref=x#frag", "Dec 12"
            ),
            _item("New | big", "https://news.example:8443/new?id=7"),
            _item("Old", "https://news.example/old"),
        ],
        retrieved_at=None,
    )
    assert result["action"] == "review"
    assert result["new_items"] == 1
    assert result["retrieved_at"] == "unknown"
    diff = site.diff()
    assert "+- New / big | Dec 12 | https://news.example:8443/new?id=7&ref=x" in diff
    assert "-- Old" not in diff


def test_items_stale_copy_cannot_report_unchanged(tmp_path: Path) -> None:
    site = _Site(tmp_path)
    items = [_item("Old", "https://news.example/old")]
    site.ingest(items)
    by_age = site.ingest(items, retrieved_at="2026-11-01T00:00:00+00:00")
    assert by_age["action"] == "fetch_incomplete"
    assert by_age["reason"] == "stale_copy"
    assert by_age["retrieved_at"] == "2026-11-01T00:00Z"
    older_than_ledger = site.ingest(items, retrieved_at="2026-12-12T10:00Z")
    assert older_than_ledger["reason"] == "stale_copy"
    allowed = site.ingest(
        items, retrieved_at="2026-11-01T00:00Z", max_copy_age_days=365, now=None
    )
    assert allowed["reason"] == "stale_copy"
    fresh_new = site.ingest([_item("Fresh"), *items], retrieved_at="2026-11-01T00:00Z")
    assert fresh_new["action"] == "review"
    added = [line for line in site.diff().splitlines() if line.startswith("+")]
    assert added[-1] == "+- Fresh | - | -"
    assert "+wsum-items/1" not in "\n".join(added)


def test_items_without_copy_times_and_text_baseline(tmp_path: Path) -> None:
    site = _Site(tmp_path)
    run_id = _open_run(tmp_path, site.target_id, 9)
    page = tmp_path / "page.txt"
    page.write_text("Old page text\n", encoding="utf-8")
    created = workspace.ingest_agent_fetch(
        tmp_path,
        site.targets,
        target_id=site.target_id,
        run_id=run_id,
        input_path=page,
        link_depth=0,
    )
    assert created["action"] == "baseline_created"
    result = site.ingest([_item("Entry")], retrieved_at=None)
    assert result["action"] == "review"
    assert "+wsum-items/1 copy=unknown" in site.diff()


def test_items_unchanged_ledger_without_copy_time(tmp_path: Path) -> None:
    site = _Site(tmp_path)
    assert site.ingest([_item("A")], retrieved_at=None)["action"] == "baseline_created"
    assert site.ingest([_item("A")], retrieved_at=None)["action"] == "unchanged"
    assert site.ingest([_item("A")])["action"] == "unchanged"


def test_items_empty_list_is_fetch_incomplete(tmp_path: Path) -> None:
    site = _Site(tmp_path)
    result = site.ingest([])
    assert result["action"] == "fetch_incomplete"
    assert result["reason"] == "no_items"
    assert not (
        tmp_path / "internal" / "state" / "snapshots" / f"{site.target_id}.txt"
    ).exists()


def test_items_ledger_is_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workspace, "_MAX_LEDGER_ITEMS", 2)
    site = _Site(tmp_path)
    site.ingest([_item("A"), _item("B"), _item("C")])
    assert site.snapshot().count("\n- ") == 2


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"items": "x"}, "items array"),
        ({"items": [], "extra": 1}, "items array"),
        ({"items": [1]}, "object of title"),
        ({"items": [{"title": "a", "body": "b"}]}, "object of title"),
        ({"items": [{"title": 1}]}, "title must be a string"),
        ({"items": [{"title": "  "}]}, "title is empty"),
        ({"items": [{"title": "a" * 501}]}, "title is empty"),
        ({"items": [{"title": "a\u0085b\x1bc"}]}, "title is empty"),
        ({"items": [{"title": "a", "date": 5}]}, "date must be a string"),
        ({"items": [{"title": "a", "url": 5}]}, "url must be a string"),
        ({"items": [{"title": "a", "url": "x" * 4097}]}, "url must be a string"),
        ({"items": [{"title": "a", "url": "ftp://h/"}]}, "absolute HTTP"),
        ({"items": [{"title": "a", "url": "/relative"}]}, "absolute HTTP"),
        ({"items": [{"title": "a", "url": "https://u:p@h/"}]}, "absolute HTTP"),
        ({"items": [{"title": "a", "url": "https://h/a b"}]}, "absolute HTTP"),
        ({"items": [{"title": "a", "url": "https://h/a\x7f"}]}, "absolute HTTP"),
        ({"items": [], "retrieved_at": 5}, "string or null"),
        ({"items": [], "retrieved_at": "yesterday"}, "not a UTC timestamp"),
        ({"items": [], "retrieved_at": "2026-12-12T10:00"}, "UTC offset"),
        ({"items": [{"title": "a"}], "retrieved_at": "2026-12-20T00:00Z"}, "future"),
    ],
)
def test_items_rejects_invalid_extractions(
    tmp_path: Path, document: dict[str, object], message: str
) -> None:
    site = _Site(tmp_path)
    run_id = _open_run(tmp_path, site.target_id, 1)
    path = tmp_path / "items.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(WorkspaceError, match=message):
        workspace.ingest_agent_fetch(
            tmp_path,
            site.targets,
            target_id=site.target_id,
            run_id=run_id,
            input_path=path,
            fidelity="items",
            now=_NOW,
        )


def test_items_rejects_too_many_items(tmp_path: Path) -> None:
    site = _Site(tmp_path)
    with pytest.raises(WorkspaceError, match="items array"):
        site.ingest([_item(f"t{index}") for index in range(201)])


def test_items_rejects_corrupt_ledger(tmp_path: Path) -> None:
    site = _Site(tmp_path)
    site.ingest([_item("A")])
    path = tmp_path / "internal" / "state" / "snapshots" / f"{site.target_id}.txt"
    path.write_text("wsum-items/1 copy=unknown\nnot a line\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="item ledger baseline is invalid"):
        site.ingest([_item("A")])


def test_parse_item_ledger_handles_non_ledger_text() -> None:
    assert workspace._parse_item_ledger("") is None
    assert workspace._parse_item_ledger("page text\n") is None


@pytest.mark.parametrize("value", [-1, True, 1.5])
def test_ingest_rejects_invalid_max_copy_age(tmp_path: Path, value: object) -> None:
    site = _Site(tmp_path)
    with pytest.raises(WorkspaceError, match="max_copy_age_days"):
        site.ingest([_item("A")], max_copy_age_days=value)


def test_ingest_rejects_unknown_fidelity(tmp_path: Path) -> None:
    site = _Site(tmp_path)
    run_id = _open_run(tmp_path, site.target_id, 1)
    with pytest.raises(WorkspaceError, match="verbatim, partial, or items"):
        workspace.ingest_agent_fetch(
            tmp_path,
            site.targets,
            target_id=site.target_id,
            run_id=run_id,
            input_path=tmp_path / "missing.json",
            fidelity="summary",
        )


def test_item_key_normalization() -> None:
    assert workspace._item_url_key("https://H.example") == "h.example/"
    assert workspace._item_url_key("https://h.example/a/?b=1&utm_x=2") == (
        "h.example/a?b=1"
    )
    assert workspace._item_title_key("Hello, World!") == "hello world"


def test_items_shared_or_page_links_identify_by_title(tmp_path: Path) -> None:
    site = _Site(tmp_path)
    overview = "https://news.example/overview"
    first = [_item("Note A", overview), _item("Note B", overview)]
    assert site.ingest(first)["action"] == "baseline_created"
    result = site.ingest([
        _item("Note C", overview),
        _item("Note D", "https://news.example/"),
        *first,
    ])
    assert result["action"] == "review"
    assert result["new_items"] == 2


def test_items_link_or_title_match_means_seen(tmp_path: Path) -> None:
    site = _Site(tmp_path)
    site.ingest([_item("Release 1.0"), _item("Post", "https://news.example/p")])
    result = site.ingest([
        _item("Release 1.0", "https://news.example/r/1.0"),
        _item("Post, reworded", "https://news.example/p"),
        _item("Post"),
    ])
    assert result["action"] == "unchanged"


def test_main_ingest_passes_items_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    targets, target_id = _targets(tmp_path)
    received: dict[str, object] = {}

    def fake_ingest(*_args: object, **kwargs: object) -> dict[str, object]:
        received.update(kwargs)
        return {"action": "unchanged", "target_id": target_id, "name": "News"}

    monkeypatch.setattr(workspace, "ingest_agent_fetch", fake_ingest)
    assert (
        workspace.main([
            "--workspace",
            str(tmp_path),
            "--targets",
            str(targets),
            "ingest",
            "--target-id",
            target_id,
            "--run-id",
            "20261001T000000Z-deadbeef",
            "--input",
            str(tmp_path / "items.json"),
            "--fidelity",
            "items",
            "--max-copy-age-days",
            "3",
        ])
        == 0
    )
    assert '"action": "unchanged"' in capsys.readouterr().out
    assert received["fidelity"] == "items"
    assert received["max_copy_age_days"] == 3


def test_items_markup_in_fields_round_trips(tmp_path: Path) -> None:
    site = _Site(tmp_path)
    items = [
        _item("Support <p> in summaries", "https://news.example/a?x=<b>", "<1>"),
        _item("Fix <script> loading"),
        _item("Read <rss> and <feed> too"),
    ]
    assert site.ingest(items)["action"] == "baseline_created"
    assert "<" not in site.snapshot()
    assert "- Support &lt;p> in summaries | &lt;1> | " in site.snapshot()
    assert site.ingest(items)["action"] == "unchanged"


@pytest.mark.parametrize(
    "url",
    [
        "https://news.example:99999/p",
        "http://[::1",
        "http://[abc]/x",
        "https://news.example](https://news.example/post",
    ],
)
def test_items_rejects_malformed_link_authority(tmp_path: Path, url: str) -> None:
    site = _Site(tmp_path)
    with pytest.raises(WorkspaceError, match="item url"):
        site.ingest([_item("Post", url)])
