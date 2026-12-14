# Integration Guide

`backlog-md-py` is intended to be consumed as a normal Python package by
projects that need local-file Backlog.md compatibility without a Node or Bun
runtime dependency.

The project is stable starting with the 1.0 release line. The first
agent-critical local-file cutover validation passed on 2026-05-13, and the
supported release contract is documented in `docs/stability-policy.md`. Keep
live-repository mutation behind copied-repository smoke tests and review for
each consuming project.

## Install

Tagged releases publish distributions to PyPI and attach the same artifacts to
the GitHub Release. For released versions, install with:

```bash
python -m pip install backlog-md-py
```

For unreleased commits, install directly from the repository:

```bash
python -m pip install "git+https://github.com/rmusser01/backlog-md-py.git"
```

The `backlog-py-mcp` stdio entry point is installed by default and does not
require the Python MCP SDK.

The optional Textual terminal board is installed separately:

```bash
python -m pip install "backlog-md-py[tui]"
```

For local development against a checkout:

```bash
uv venv --python 3.13 .venv
source .venv/bin/activate
uv pip install -e ".[dev]"
```

## CLI Entry Points

The installed command is intentionally named `backlog-py` so projects make an
explicit cutover decision before replacing an upstream `backlog` command:

```bash
backlog-py --help
backlog-py --cwd /path/to/project task list --plain
backlog-py --cwd /path/to/project task list --status "In Progress" --priority high -a codex -l implementation --milestone "Release 1" --parent TASK-1 --plain
backlog-py --cwd /path/to/project task create "Implementation task" -d "Implementation notes." -s "To Do" --plan "1. Inspect current code." --final-summary "Initial PR summary." --parent TASK-1 --milestone "Release 1" --ordinal 1000 --ref "https://github.com/org/repo/issues/123" --doc "docs/design.md" --modified-file "src/api.py" -a codex -l implementation --priority high --ac "Behavior covered" --dod "Tests pass" --no-dod-defaults --dep 1 --plain
backlog-py --cwd /path/to/project task edit TASK-2 --plan "1. Patch focused scope." --append-plan "2. Verify behavior." --milestone "Release 2" --ordinal 2000 --ref "src/api.py,tests/test_api.py" --doc "docs/verification.md" --modified-file "src/api.py,tests/test_api.py" -a reviewer -l ready --priority medium --notes "Implementation details." --ac "Regression covered" --dod "Package check passes" --remove-ac 1 --append-final-summary "Ready for review." --plain
backlog-py --cwd /path/to/project task archive TASK-2 --plain
backlog-py --cwd /path/to/project task renumber TASK-2 TASK-9 --plain
backlog-py --cwd /path/to/project cleanup
backlog-py --cwd /path/to/project doc create "Setup Guide" --path guides --type guide --tags setup,runbook --content "Install and smoke-test the integration."
backlog-py --cwd /path/to/project doc update doc-1 --title "Setup Handbook" --path runbooks --type runbook --tags setup,verified --content "Updated runbook body."
backlog-py --cwd /path/to/project doc list lessons
backlog-py --cwd /path/to/project doc view lessons-testing-evidence.md
backlog-py --cwd /path/to/project decision create "Use PostgreSQL for primary database" -s accepted
backlog-py --cwd /path/to/project search "query" --plain
backlog-py --cwd /path/to/project search "query" --type document --plain
backlog-py --cwd /path/to/project search "query" --modified-file "src/api.py" --limit 5 --plain
backlog-py --cwd /path/to/project board
backlog-py --cwd /path/to/project board export Backlog.md --force --export-version v1.45.2
backlog-py --cwd /path/to/project board export --readme --export-version v1.45.2
backlog-py --cwd /path/to/project tui
```

The compatibility report is read-only and does not need a project path:

```bash
backlog-py compat status
backlog-py compat status --json
backlog-py compat evidence-template --output release-evidence/browser-release-evidence.json
backlog-py compat status --release-evidence release-evidence/browser-release-evidence.json
```

The report distinguishes feature coverage from release evidence. A fully
implemented inventory can still report `fullBrowserReleaseReady: false` when
browser release gates such as rich-edit E2E coverage and desktop/mobile
screenshot checks still need recorded evidence. See
`docs/browser-release-validation.md` for the JSON manifest format.
The plain and JSON status output also includes `coverageScope`/`coverage_scope`
metadata and the audited upstream baseline covered by the explicit inventory;
release-evidence manifests repeat that baseline and are rejected when they do
not match it.

Unfiltered `search` output includes matching tasks, documents, and decisions.
Search uses deterministic fuzzy ranking: exact token and substring matches rank
ahead of ordered-subsequence matches such as `authn` to `authentication`, and
equal scores preserve the existing stable task, document, or decision order. Use
`--type task`, `--type document`, or `--type decision` to narrow result classes.
Task-specific filters such as `--status`, `--priority`, and `--modified-file`
keep default search restricted to tasks.

Documents with a non-empty frontmatter `title` use that title. Without one,
the first nonblank literal unindented `# ` heading supplies the displayed title.
Content-only updates and directory-only moves keep frontmatterless documents
frontmatterless; directory moves also preserve the original line endings and
bytes.

The module entry point is equivalent:

```bash
python -m backlog_py --cwd /path/to/project task list --plain
```

Do not alias this command to `backlog` for production use until the cutover gate
for your target project is satisfied and the aliasing decision is explicit.

## Generated Agent Instructions

Use the generator to add or refresh a Backlog.md workflow section in common
agent instruction files:

```bash
backlog-py --cwd /path/to/project agents --update-instructions
```

The command updates `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, and
`.github/copilot-instructions.md`. The generated block is delimited by
Backlog-owned markers and can be refreshed idempotently while preserving local
instructions outside the block.

The generated workflow tells agents to search before creating tasks, keep task
status and implementation notes current, check Acceptance Criteria and
Definition of Done items, add a Final Summary before marking work Done, read
the MCP workflow resources, and fall back to the CLI with explicit `--cwd`
paths when MCP is unavailable. It also warns agents not to manually edit files
under `backlog/` unless both MCP and CLI paths are unavailable and a human
explicitly approves the exception.

When themed `backlog/docs/lessons-*.md` files exist, the generated instructions
also tell agents to discover them with `backlog-py --cwd <repo> doc list lessons`
and read relevant entries with `backlog-py --cwd <repo> doc view <path>` before
work. The completion hook is conditional: add a concise claim → incident →
action lesson only when the work yields reusable, evidence-backed guidance;
most tasks add nothing.

For multi-agent environments, the block recommends a shared singleton daemon:

```bash
backlog-py daemon ensure
backlog-py daemon status --json
```

Agents can also call the read-only MCP `project_status` tool before
write-heavy work to inspect recent task activity and project lock metadata.

## Orchestration Coordination

Orchestration metadata is optional frontmatter used to coordinate multi-agent
task ownership, run history, and workflow state. It does not run agents, proxy
LLM calls, or replace the Markdown files as the source of truth.

Use these read-only CLI reports before claiming work:

```bash
backlog-py --cwd /path/to/project orchestration status --plain
backlog-py --cwd /path/to/project orchestration queue --plain
backlog-py --cwd /path/to/project orchestration eligible --plain
backlog-py --cwd /path/to/project orchestration claims --plain
backlog-py --cwd /path/to/project orchestration stale-leases --plain
```

The equivalent MCP tools are `orchestration_status`, `orchestration_queue`,
`orchestration_eligible`, `orchestration_claims`, and
`orchestration_stale_leases`. Queue categories are:

- `eligible`: claimable work with complete dependencies and no active lease.
- `claimed`: work with an active, unexpired lease.
- `stale_claim`: work whose lease has expired.
- `blocked_by_dependencies`: work waiting on incomplete dependencies.
- `in_workflow`: work already in a non-terminal orchestration state.
- `terminal`: completed orchestration work.
- `invalid`: malformed orchestration metadata or malformed run history.

Each new claim checks the task's dependencies again under the project write
lock. A dependency counts as complete when it is in the completed directory,
has a completed board status, or has reached a terminal orchestration state.
Missing and unfinished dependencies block the claim. The CLI lists their IDs
and MCP returns them in `conflict.details.incomplete_dependencies`. A failed
claim leaves the lease, version and run history unchanged. A retry matching a
previously successful idempotency key still returns the original event.

Use mutation commands with the latest `orchestration.version` from the queue
payload. Supply an idempotency key when retrying client-side operations:

```bash
backlog-py --cwd /path/to/project orchestration claim TASK-1 --actor codex --expected-version 3 --idempotency-key claim-TASK-1-codex --plain
backlog-py --cwd /path/to/project orchestration record-run TASK-1 --actor codex --result succeeded --summary "Implemented parser fix." --file src/parser.py --verification "uv run --extra dev python -m pytest tests/test_parser.py -q" --plain
backlog-py --cwd /path/to/project orchestration transition TASK-1 review --actor codex --expected-version 4 --plain
backlog-py --cwd /path/to/project orchestration release TASK-1 --actor codex --expected-version 5 --reason "Blocked on review." --plain
backlog-py --cwd /path/to/project orchestration split TASK-1 --mode child --actor codex --expected-version 5 --item "Add parser regression tests" --plain
```

The equivalent MCP mutation tools are `orchestration_claim_task`,
`orchestration_record_run`, `orchestration_transition_task`,
`orchestration_release_task`, and `orchestration_split_task`.

Run history is stored in the task Markdown under a generated `Run History`
section. Each event has a YAML metadata block plus a human-readable summary:

````markdown
## Run History
<!-- SECTION:RUN_HISTORY:BEGIN -->
<!-- RUN_HISTORY_ENTRY:BEGIN -->
```yaml
event_id: run-1
type: record_run
actor: codex
timestamp: 2026-06-26T18:04:00Z
result: succeeded
task_id: TASK-1
files:
  - src/parser.py
verification:
  - uv run --extra dev python -m pytest tests/test_parser.py -q
```
Implemented parser fix.
<!-- RUN_HISTORY_ENTRY:END -->
<!-- SECTION:RUN_HISTORY:END -->
````

Mutation conflicts are deliberate safety checks. On an expected-version
conflict, refresh `orchestration queue` or `orchestration status`, inspect the
new version and lease owner, then retry only if the work is still yours. On an
idempotency conflict, repeat the original metadata or choose a new idempotency
key for a genuinely new action. Fix malformed run history before recording new
events, and resolve stale leases by checking `stale-leases`, contacting the
lease owner when possible, then releasing or reclaiming according to project
policy.

### TUI vs Automation Interfaces

`backlog-py tui` is a human-facing Textual interface for keyboard board work.
Agents and scripts should keep using plain CLI output, MCP tools, or the daemon
HTTP/MCP path because those surfaces are deterministic and easier to parse. The
TUI supports arrows plus `h/j/k/l` for navigation, `shift+h` / `shift+l` for
adjacent-status moves, and dependency status display for known, open, and
missing dependencies. Press `d` to jump from the selected task to its first
visible dependency; repeated `d` presses cycle through additional visible
dependencies for the same source task. Press `shift+d` to jump to the first
visible task that depends on the selection; repeated `shift+d` presses cycle
through additional visible dependents for the same source task. It keeps a
dependency-navigation history on `backspace`, `p` opens a read-only Markdown
preview for the selected task, `u` edits the selected task's title, status,
description, and metadata, and `x` toggles selected-task Acceptance Criteria or
Definition of Done checklist items. Press `s` to search tasks, documents, and
decisions; task results can jump to visible board cards. Press `c` to edit safe
non-shell project settings such as statuses, default status, browser port,
remote read behavior, and local auto-commit. Press `o` to edit project-level
Definition of Done defaults, one item per line, and `ctrl+s` to save that
multiline dialog. It opportunistically uses an
already-healthy singleton daemon, but it never starts one. When the filter input
is focused, `escape` clears it and returns focus to the board.

Each daemon refresh uses one `task_board` request with `detailed` set to
`true`. This adds `raw_source`, `queueCategory`, `effectiveStatus`, and
`orchestrationVersion` to each row. The default response remains a summary.
If the daemon cannot supply the details, the TUI falls back to local reads.

Saving settings with `c` validates the full change and writes the config
once. Status names must be unique after Unicode normalization and case
folding. The default must appear in the list. Move active tasks to another
status before removing a status they use.

The `u` dialog saves only fields you changed. If someone else changed the
same field, the dialog keeps your draft. Copy the text you want to keep,
close the dialog, and reopen the task to review the latest version.

MCP clients can request the same check with the optional `ifUnchanged`
argument to `task_edit`. For example, sending
`{"taskId":"TASK-1","title":"Package","ifUnchanged":{"title":"Build"}}`
renames the task only if its title is still `Build`. The check and edit run
under the same project write lock. A mismatch leaves all fields unchanged.
Supported keys are `title`, `status`, `description`, `priority`, `milestone`,
`assignees`, `labels`, and `dependencies`. Use arrays for the last three,
and `null` for an unset priority or milestone.

## Python API Use

The current public surface is conservative. Prefer the CLI for subprocess-based
agent integration, or call the pure helper functions directly when embedding in
a Python process:

```python
from pathlib import Path

from backlog_py.mcp import (
    project_status,
    read_resource,
    task_archive,
    task_board,
    task_complete,
    task_edit,
    task_list,
    task_search,
    task_view,
)
from backlog_py.storage.project import discover_project

project = discover_project(Path("/path/to/copied/project"))
print(read_resource("backlog://workflow/overview"))
print(project_status(project))
print(task_board(project))
print(task_list(project, status="In Progress", assignee="codex", labels=["implementation"], priority="high", milestone="Release 1", search="release", limit=10))
print(task_search(project, "release", status="In Progress", priority="high", modified_files=["src/api.py"], limit=5))
print(task_view(project, "task-1"))
print(task_edit(project, "task-1", ordinal=2000, milestone="Release 2", planSet="1. Patch focused scope.", planAppend=["2. Verify behavior."], addReferences=["src/api.py"], addDocumentation=["docs/verification.md"], modifiedFiles=["src/api.py", "tests/test_api.py"], assignee=["reviewer"], labels=["ready"], priority="medium", notes="Implementation details.", finalSummaryAppend=["Ready for review."]))
print(task_complete(project, "task-1"))
print(task_archive(project, "task-1"))
```

Mutation helpers are available for implemented local-file operations, but callers
should run them against a temporary copy first when integrating a new workflow.

## MCP Server

The package exposes pure MCP-style helper functions and an SDK-free MCP stdio
server without optional dependencies:

```bash
backlog-py-mcp
```

For agent integrations, use one of these patterns:

- Start `backlog-py daemon ensure`, then run `backlog-py-mcp` as the stdio
  compatibility shim. The shim forwards to the singleton daemon when a healthy
  runtime record exists.
- Run `backlog-py-mcp` without a daemon for direct SDK-free stdio mode. This is
  the rollback path, but each client process handles its own requests.
- Call the pure helper functions from Python.
- Wrap `backlog-py --cwd <project> ...` as a subprocess tool.

Every MCP tool accepts a `project` argument containing the path to the Backlog.md
project or a directory inside it. Explicit `project` arguments are preferred for
stateless integrations and override any discovered project hint.

When the argument is omitted, direct stdio mode tries to discover a project from
`BACKLOG_CWD` and then from the process working directory. If no Backlog.md
config is discoverable, read `backlog://init-required` for setup guidance. Agents
should read `backlog://docs/task-workflow` before task mutations.

If existing long-lived agent sessions cannot be restarted and still launch
`backlog mcp start`, use the explicit legacy shim installer:

```bash
backlog-py integration install-legacy-mcp-shim --target "$(command -v backlog)"
```

That wrapper is intentionally narrow: only `backlog mcp start` is redirected to
`backlog-py-mcp`; all other Backlog.md CLI invocations use the backed-up
original command.

See `docs/singleton-daemon.md` for the full daemon lifecycle, local Codex config
shape, and process verification steps.

## Validation For Consumers

For a quick machine-readable inventory check before deeper validation:

```bash
backlog-py compat status --json
backlog-py compat status --json --release-evidence browser-release-evidence.json
```

Read both `agent_cutover_ready` and `full_browser_release_ready`. The first
answers whether agent-critical CLI/MCP/file-format coverage is implemented; the
second answers whether browser-specific release gates have enough evidence for
the inventoried browser release scope. The second is a legacy field name: read
the adjacent `coverage_scope` metadata as well, because neither field asserts
exhaustive upstream WebUI parity.

Before switching a project to `backlog-md-py`, run at least:

```bash
uv run --extra dev python -m pytest tests/test_agent_critical_matrix.py -v
uv run --extra dev python -m pytest tests -v
uv run --extra dev python -m bandit -r src
```

Then run your own mutation smoke test against a copied repository, not against
the live project backlog. See `docs/cutover-validation.md` for a concrete
cutover checklist and `docs/cutover-validation-results-2026-05-13.md` for the
first completed validation record.
