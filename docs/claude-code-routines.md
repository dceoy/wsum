# Claude Code Routines: Google Workspace runbook

Use `web-update-report-gws` as the **only entrypoint**. It is self-contained: it bundles the monitoring core and research
for reporting, so no other skill needs to be installed. It persists each core
operation and delivers completed canonical Markdown reports to Drive.

## Configure the Routine

Provide two resources:

- **Targets:** a local CSV, Drive CSV URL/ID, or Google Spreadsheet URL/ID.
- **Output:** one existing Google Drive folder URL/ID dedicated to the workspace.

Optionally provide exactly one `Context source:` pointing to a Google Doc or
Drive Markdown file URL/ID. Inline `Common context:` and multiple sources
are unsupported; context is not required.

The runtime needs Python 3.11+ with `pypdf`, local scratch space, the
installed skills, the Google Drive connector (and the Docs/Sheets
connectors for context or a selected tab), and the host agent's Web fetch tool, which reads every
monitored page and linked document (the bundled scripts make no network
requests). A search
tool helps with external verification but is not required for fact-only
reports. Run at most **one non-overlapping Routine** per workspace.

### Example

```text
/web-update-report-gws
Targets: <CSV_OR_SPREADSHEET_URL>
Output: <DRIVE_FOLDER_URL>
Context source: <OPTIONAL_DOC_OR_DRIVE_MD_URL>
```

The optional last line may be omitted. The skill exports the first worksheet
of a Spreadsheet as CSV through Drive and cross-checks it against the Sheets
`get_values` reading of the same tab; any mismatch fails closed. No tab name
or A1 range is needed.

## Drive persistence

Use the existing authorized Google connectors plus local Python only. No
Cloud Run, extra Drive API credentials, Apps Script or server is needed.
See the [skill](../skills/web-update-report-gws/SKILL.md#google-connector-transport).

Each checkpoint is **one immutable file**
`workspace-<YYYYMMDDTHHMMSSZ>-<sha256>.json.gz` (`wsum-snap-1`): gzip of a
canonical JSON list of every `output/` and `internal/` file with its text,
size, SHA-256 and (for baselines) exact `mtime_ns`. The SHA-256 of the
compressed bytes is part of the name, so a download is checked against an
independent digest.

1. Resolve the bound output folder and immutable `wsum-text.binding.json`.
   List `workspaces/`, select the active generation with `gws.py snapshots`,
   download it, and `restore` into a new directory. Validate the delivery
   ledger before any monitoring work.
2. Project current Spreadsheet or CSV input and run the bundled core with
   the synchronous checkpoint after every `pending`, `check`, `ingest`,
   `discard` and `finalize` transition.
3. Checkpoint: re-list, `next-generation` (stale active snapshot fails
   closed; unchanged workspace skips the upload), `pack`, `create_file` with
   the printed file-reference `base64Content` (`application/gzip`,
   conversion disabled), download the new ID, `verify-download --sha256`,
   re-list and require it to be the unique newest generation. Then trash the
   generations beyond the newest three.
4. Publish completed reports only after pending reviews clear: a byte-exact
   Markdown file, verified with `verify-download` before `ledger --record`,
   plus a Google Doc converted from it and checked with `verify-doc`; a Doc
   failure is reported as a warning and does not block the ledger. Then
   checkpoint again.

The file reference makes the connector upload the local file's own bytes, and
downloads land on disk, so no state passes through model context. One writer
per workspace; timestamp and listing checks are not locks.

## Failure handling

Missing bound resources, incomplete listings or downloads, unknown files in
`workspaces/`, digest mismatches, corrupt newest snapshots, unsafe paths and a
stale expected identity all stop. A failure is not an empty first run, and no
older generation is silently selected. Cleanup failures can leave extra files
without invalidating an already verified commit. Monitored pages are read only
with the main agent's Web fetch tool; never fetch them from Python or the
shell, and never change or work around the container's network policy. Keep
resolved context, credentials and tokens out of persisted state.

## Offline tests

`tests/test_gws.py` covers deterministic packing, byte-exact restore with
`mtime_ns`, tampered, corrupt and unsafe snapshots, listing and retention
rules, the stale-writer guard, a two-session lifecycle against an in-memory
Drive, Spreadsheet export projection, context normalization, Google Doc text
verification against a captured live export, and report delivery retry after
a failed ledger checkpoint. No Google credentials are used.

## Claude Code on the web profile

Claude Code on the web is a supported runtime profile for
`web-update-report-gws`. Status reflects one live session on 2026-12-07.

**Verified live:**

- The repository's skills are visible through `.claude/skills`.
- `python -m pip install "pypdf>=6.21.1,<8"` succeeds from PyPI. Install it
  at the start of every session: packages and local files do not survive the
  session, so durable state lives only in Drive.
- Drive `create_file` with a file-reference `base64Content` and
  `download_file_content` round-trip byte-exact (SHA-256) for a 159 KB UTF-8
  text and a 130 KB gzip file; folder creation, `parentId` listing and
  `trash_file` work.
- A Spreadsheet's first tab exports as CSV to disk exactly and matches the
  Sheets `get_values` reading of that tab (a truncated export was rejected); a Google Doc
  exports as `text/plain` for context; a Markdown upload with conversion
  enabled becomes a Google Doc whose `text/markdown` export passes
  `verify-doc`.
- End to end: targets from a Spreadsheet, context from a Google Doc, state
  committed in one session and restored in fresh workspaces from the Drive
  listing alone, a baseline, an unchanged run and a material change with
  checkpoints after each mutating command, report delivery as Markdown file
  plus Google Doc with read-back verification, ledger record, and
  three-generation retention.
- The container reaches `pypi.org` and `raw.githubusercontent.com`; Google
  APIs answer 401 without credentials and other hosts are blocked. The skills
  never fetch monitored pages from the container.

**Monitored pages: main-agent Web fetch only.** Core `check --agent-fetch`
fetches nothing and returns each due target as

```json
{
  "action": "agent_fetch_required",
  "reason": "agent_fetch",
  "url": "<target>",
  "run_id": "...",
  "target_id": "...",
  "link_depth": 1,
  "max_links": 100
}
```

The agent reads `url` with the host's Web fetch tool (in this environment the
`web-fetch` subagent), saves the page text and its link list to scratch
files, and records them with core `ingest`; newly added links come back as
`agent_links_required` and are fetched the same way. Observed behaviour:

- Web fetch reaches only hosts its own policy allows. `raw.githubusercontent.com`,
  `pypi.org` and `github.com` worked; `docs.python.org`, `w3.org`, `arxiv.org`
  and `example.com` failed with a lookup error. A refused fetch leaves the
  baseline unchanged and is recorded with `workspace.py record-failure`.
- Fetch text is model-mediated and not reliably verbatim. A 96-character
  plain-text page came back verbatim, but the same page at 205 characters
  came back as a summary (the fetcher cited quote limits for sources that are
  not pre-approved), HTML is converted to Markdown, and a large page was
  truncated. Snapshots compare fetch output, not source bytes. That live run
  predates the fidelity gate and reported the change with the summary noted
  under limitations; the skills now ingest such a read with
  `--fidelity partial`, which records `fetch_incomplete` and never a baseline
  or `unchanged`.
- Web fetch caches a URL for about 15 minutes, so a change made within that
  window is seen on a later run, not the current one.
- Web fetch often answers from a stored copy and says when it was retrieved
  (hours to 34 days old in a 49-target test). Item mode
  (`ingest --fidelity items`, see the reference) asks Web fetch only for the
  page's update entries as JSON, keeps a ledger of entries already seen, and
  reviews only entries never seen before. In that test it gave 39 usable
  baselines where verbatim mode gave 1; a second run found 30 unchanged, held
  5 stale copies back as `stale_copy`, and raised 4 reviews caused by the
  extraction listing or titling entries differently, which the agent
  finalized as non-material. A copy older than `--max-copy-age-days`
  (default 7) never reports `unchanged`.

**Covered by tests, not yet run live:** the `--fidelity` gate, labelled link
lists, the baseline registry (a lost snapshot fails closed instead of
re-baselining), run manifests with `record-failure` and `close-run` (a run
publishes only when every requested target has an outcome, and its report
states its coverage, listing targets it did not observe), and evidence-bound
material decisions (the report must cite the monitored URL and quote excerpts
from the retained added text, with removed text quoted as `Removed: …`; a
passage present in both versions never counts, even when a long page is
diffed by line set).

**Not verified:** the environment's network-policy name (the lookup was not
completed), scheduled Routines and unattended runs, Drive CSV and Drive
Markdown context inputs on this profile, PDF targets, linked-document rounds,
workspaces near the size limits, and concurrent writers.

**Direct CLI mode (not used by the skills).** Without `--agent-fetch`,
`workspace.py check` still fetches targets itself. `monitor.py` then selects
proxy mode per request from `HTTPS_PROXY`/`HTTP_PROXY` (honoring `NO_PROXY`),
using a CONNECT tunnel with end-to-end TLS for `https://` targets; DNS and
destination-IP enforcement for hostnames are delegated to the proxy. A proxy
HTTP 403 is reported as `agent_fetch_required` with `reason: egress_denied`,
and an origin HTTP 403 as `reason: http_403`.
