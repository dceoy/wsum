# wsum

Local-first Agent Skills for monitoring public web pages, PDFs, and feeds, researching meaningful changes, and producing cited Markdown reports. **The AI agent fetches pages with its Web fetch tool and handles materiality decisions and research; Python handles normalization, diffing, and durable state without network access.** Google Workspace delivery is optional.

Where the Web fetch tool summarizes or quote-limits pages instead of returning them verbatim (as on Claude Code on the web), list-like pages such as news indexes, changelogs, release feeds and advisories use **item mode**: the agent asks for the page's update entries as JSON and the core reviews only entries it has never seen, so new posts are still caught without a full copy of the page. See [the workspace reference](skills/web-update-report/references/workspace-api.md).

## Choose an entrypoint

| Goal                                               | Invoke                                                           | Required skills |
| -------------------------------------------------- | ---------------------------------------------------------------- | --------------- |
| Monitor targets and create reports locally         | [`web-update-report`](skills/web-update-report/SKILL.md)         | Report          |
| Restore state and deliver reports via Google Drive | [`web-update-report-gws`](skills/web-update-report-gws/SKILL.md) | GWS             |

`web-update-report` bundles the deterministic monitoring core (`scripts/workspace.py`, `scripts/monitor.py`) and includes research and drafting for material changes. The former standalone `web-update-monitor` skill is merged into it; uninstall `web-update-monitor` and use `web-update-report` instead. Each skill is self-contained (`web-update-report-gws` bundles its own copy of the core); install only the chosen skill from the [packaging workflow](https://github.com/dceoy/wsum/actions/workflows/agent-skills-package.yml?query=branch%3Amain), or use this checkout's `.agents/skills/` discovery links (`.claude/skills/` points to them). Invoke only the chosen entrypoint.

## Quick start

### Local reporting

Use Python 3.11–3.14 and a host agent with Skill discovery and shell execution. From a checkout:

```bash
git clone https://github.com/dceoy/wsum.git
cd wsum
uv sync --no-dev
source .venv/bin/activate
```

Create `targets.csv` (see below) in the agent's working directory, then invoke:

```text
/web-update-report
```

By default, the skill reads `./targets.csv`, uses `.` as its persistent workspace, and reads `./context.md` **if present**. Missing `context.md` means no common context; missing/invalid `targets.csv` or an invalid existing context file is an error. Relative paths are resolved from the agent's working directory, not from the installed skill directory.

Override any of these paths when needed:

```text
/web-update-report
Targets: /absolute/path/to/targets.csv
Workspace: /absolute/path/to/workspace
Context source: /absolute/path/to/context.md
```

Only one external `Context source:` is supported (a local Markdown file); inline `Common context:` is no longer an input. An explicit source overrides the default `context.md`. The CSV and workspace remain independent paths. The skill validates input, creates a missing workspace root safely, resumes pending reviews, and writes reports under `output/report/` inside the selected workspace. **The first successful check establishes baselines; it does not produce a change report.** Subsequent material changes can produce one report per check run. No Google tools are required.

### Google Workspace reporting (optional)

Install `web-update-report-gws` (it bundles its own copy of the core) and invoke:

```text
/web-update-report-gws
Targets: <LOCAL_CSV_OR_DRIVE_CSV_OR_GOOGLE_SHEET>
Output: <EXISTING_DEDICATED_DRIVE_FOLDER>
```

The wrapper restores the newest verified workspace snapshot (one immutable gzip file per generation in Drive), validates the current target table, runs its bundled monitor/research/finalize workflow, checkpoints core operations, and delivers **completed** reports to Drive as a byte-exact Markdown file plus a Google Doc copy. Uploads use connector file references and downloads land on disk, so no state passes through model context. Optional context is one explicit Google Doc/Drive Markdown `Context source:`; inline context and local Markdown paths are **not** supported by this wrapper.

See the [GWS Skill](skills/web-update-report-gws/SKILL.md) and [Claude Code Routines runbook](docs/claude-code-routines.md) for folder binding, snapshot transport, exact-byte verification, recovery, and limits. Earlier `wsum-text-1` and `wsum-json-1` folders require a fresh workspace. The Claude Code on the web profile was verified live end to end in one session; scheduled Routines and the other items listed in the runbook remain unverified.

## How it works

```mermaid
flowchart LR
    CSV["Local targets CSV"] --> LOCAL["web-update-report"]
    GCSV["Drive CSV / Google Sheet"] --> GWS["web-update-report-gws"]
    GWS -->|"Restore + validate"| MON
    LOCAL --> MON["Bundled core (copy in each skill): check / pending"]
    MON -->|"Changed / resumed review"| REVIEW{"Material?"}
    REVIEW -->|Yes| RESEARCH["Research within the invoked skill"]
    REVIEW -->|No| FINAL["Core finalize"]
    RESEARCH -->|"Cited section"| FINAL
    FINAL -->|"Material only"| MD["output/report/<run-id>.md"]
    MD -->|"Completed GWS run"| GWS
    GWS -->|"Verified delivery"| DRIVE["Drive Markdown report"]
```

A new URL establishes its baseline without research. Each subsequent changed URL has one pending review; repeated CSV interests for the same URL share a fetch. The monitor persists candidate evidence and recovery state, while the agent evaluates semantic keywords, the optional single run-wide context, and newly linked documents. Material updates receive research; non-material changes advance the baseline without a report. The GWS wrapper persists each core transition and withholds delivery while reviews remain pending.

## Targets and workspace

Provide a UTF-8 CSV. Only `name` and `url` are required; optional columns are `publisher`, `category`, `keywords`, `priority`, and `enabled`. For example:

```csv
name,url,keywords,enabled
API updates,https://example.com/releases,breaking API changes,true
Pricing updates,https://example.com/releases,Report pricing changes,true
```

These are **placeholder URLs**, not live monitoring targets. Replace them before running. Repeated exact URLs share one fetch, and changes are material if they match any enabled interest. See the [CSV contract](skills/web-update-report/references/workspace-api.md#workspace) for validation and traversal limits.

Local state is separate from the targets CSV:

```text
workspace/
├── output/report/             # canonical run-level Markdown reports
└── internal/
    ├── state/snapshots/        # accepted baselines
    ├── state/observations/     # last checked and baseline updated (UTC)
    ├── state/pending/          # resumable reviews
    ├── state/recovery/         # interrupted transactions
    └── evidence/               # optional captured source evidence
```

Only `output/` is user-facing. Do not edit `internal/` by hand. The GWS wrapper additionally stores input projection and delivery metadata under `internal/gws/` and verified snapshots in Drive.

## Core CLI (optional)

For debugging or manual orchestration, the bundled core provides a deterministic CLI. Its workspace root must already exist:

```bash
mkdir -p /path/to/workspace
python skills/web-update-report/scripts/workspace.py \
  --workspace /path/to/workspace --targets /path/to/targets.csv check --compact
```

`check` alone does **not** perform an AI materiality review or finalize reports. Use `web-update-report` for end-to-end local reporting. See [core commands](skills/web-update-report/references/workspace-api.md#interface) for `pending`, `finalize`, `ingest`, and recovery behavior.

## Development

```bash
uv sync
uv run pytest
```

[CI](.github/workflows/ci.yml) runs tests, linting, security checks, and validation of both canonical Agent Skills with [`skills-ref`](https://github.com/agentskills/agentskills/tree/main/skills-ref).

Keep operational targets CSVs, downloaded content, `output/`, `internal/`, and credentials out of Git. Browser-rendered sources require separately controlled public-network egress; Web fetch failures must not silently trigger a browser.
