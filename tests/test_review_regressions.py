"""Cross-interface regressions using isolated Markdown projects."""

import json
from http.client import HTTPConnection

import pytest
from click.testing import CliRunner

from backlog_py.browser.service import start_browser_service
from backlog_py.cli.main import main
from backlog_py.core.doctor import diagnose
from backlog_py.core.init import init_project
from backlog_py.core.repository import MutableRepository, ReadOnlyRepository, TaskMutationError
from backlog_py.mcp.protocol import handle_jsonrpc_message
from backlog_py.orchestration import (
    OrchestrationLeaseConflict,
    OrchestrationService,
    TaskSplitItem,
)
from backlog_py.tui.data import LocalBoardDataSource
from backlog_py.tui.models import dependency_state_for_task


@pytest.fixture
def project(tmp_path):
    return init_project(tmp_path / "example", no_git=True).project


@pytest.fixture
def browser(project):
    server = start_browser_service(project, host="127.0.0.1", port=0)

    def request(path, data=None):
        conn = HTTPConnection(server.host, server.port, timeout=5)
        try:
            if data is None:
                conn.request("GET", path)
            else:
                headers = {"Origin": server.root_url.rstrip("/"), "Content-Type": "application/json"}
                conn.request("POST", path, json.dumps(data), headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    try:
        yield request
    finally:
        server.shutdown()


def test_browser_shows_existing_notes_before_replacing_them(project, browser):
    task = MutableRepository(project).create_task(title="Migration", notes="Previous decision")
    task.path.write_text(task.raw_source.replace("SECTION:IMPLEMENTATION_NOTES", "SECTION:NOTES"))
    status, detail = browser("/api/tasks/TASK-1")
    assert status == 200
    displayed = detail["implementationNotes"]
    status, _ = browser(
        "/api/tasks/TASK-1/edit",
        {"implementationNotes": displayed + "\nNew decision", "revision": detail["revision"]},
    )
    assert status == 200
    saved = task.path.read_text()
    assert "Previous decision" in saved, (displayed, saved)
    assert "Previous decision" in displayed


def test_browser_prefers_canonical_notes_when_both_markers_exist(project, browser):
    task = MutableRepository(project).create_task(title="Migration", notes="Current decision")
    legacy = "<!-- SECTION:NOTES:BEGIN -->\nOld decision\n<!-- SECTION:NOTES:END -->\n"
    task.path.write_text(task.raw_source + legacy)
    status, detail = browser("/api/tasks/TASK-1")
    assert status == 200
    assert detail["implementationNotes"] == "Current decision"


def test_browser_refuses_stale_checklist_position(project, browser):
    task = MutableRepository(project).create_task(title="Release", acceptance_criteria=["Build", "Ship"])
    status, detail = browser("/api/tasks/TASK-1")
    assert status == 200 and detail["acceptanceCriteria"][0]["text"] == "Build"
    MutableRepository(project).edit_task(task.id, remove_ac=[1])
    before = task.path.read_bytes()
    status, result = browser(
        "/api/tasks/TASK-1/checklist",
        {"section": "acceptanceCriteria", "index": 1, "checked": True, "revision": detail["revision"]},
    )
    assert status == 409, result
    assert task.path.read_bytes() == before


def test_split_respects_active_lease_on_parent(project):
    task = MutableRepository(project).create_task(title="Release")
    service = OrchestrationService(project)
    lease = service.claim_task(task.id, actor="alice", expected_version=0)
    before = task.path.read_bytes()
    with pytest.raises(OrchestrationLeaseConflict):
        service.split_task(
            task.id,
            mode="child",
            items=[TaskSplitItem(title="Package")],
            actor="bob",
            expected_version=lease.version,
            transition_to_status="review",
        )
    assert task.path.read_bytes() == before
    assert len(MutableRepository(project).list_tasks()) == 1


def test_release_keeps_completed_work_terminal(project):
    task = MutableRepository(project).create_task(title="Release")
    service = OrchestrationService(project)
    lease = service.claim_task(task.id, actor="alice", expected_version=0)
    review = service.transition_task(task.id, "review", actor="alice", expected_version=lease.version)
    done = service.transition_task(task.id, "complete", actor="alice", expected_version=review.version)
    assert service.queue().items[0].category == "terminal"
    service.release_task(task.id, actor="alice", expected_version=done.version)
    assert service.queue().items[0].category == "terminal"


def test_windows_line_endings_preserve_run_history(project):
    task = MutableRepository(project).create_task(title="Release")
    service = OrchestrationService(project)
    service.record_run(task.id, actor="alice", result="succeeded", summary="Tested")
    assert service.queue().items[0].category == "eligible"
    task.path.write_bytes(task.path.read_text().replace("\n", "\r\n").encode())
    item = service.queue().items[0]
    assert item.category == "eligible", item.run_history_issues
    service.claim_task(task.id, actor="bob", expected_version=0)
    assert b"\n" not in task.path.read_bytes().replace(b"\r\n", b"")


def test_windows_line_endings_preserved_through_history_retention(project, monkeypatch):
    from backlog_py.orchestration import history

    monkeypatch.setattr(history, "MAX_RUN_HISTORY_ENTRIES", 3)
    task = MutableRepository(project).create_task(title="Release")
    task.path.write_bytes(task.raw_source.replace("\n", "\r\n").encode())
    service = OrchestrationService(project)
    for number in range(5):
        service.record_run(task.id, actor="alice", result="succeeded", summary=f"Test {number}")
        assert b"\n" not in task.path.read_bytes().replace(b"\r\n", b"")
    result = history.parse_run_history(task.path.read_bytes().decode())
    assert not result.issues
    assert [entry.summary for entry in result.events[1:]] == ["Test 3", "Test 4"]


@pytest.mark.parametrize("new_id", ["DOC-2", "doc-2"])
def test_document_update_refuses_duplicate_id(project, new_id):
    def call(name, **kwargs):
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {"project": str(project.root), **kwargs}},
        }
        return handle_jsonrpc_message(message)["result"]

    for name in ("alpha", "beta"):
        assert not call("document_create", path=name, title=name, content=name)["isError"]
    original = (project.backlog_dir / "docs" / "alpha.md").read_bytes()
    result = call("document_update", pathOrId="DOC-1", metadata={"id": new_id})
    assert result["isError"], result["content"][0]["text"]
    assert (project.backlog_dir / "docs" / "alpha.md").read_bytes() == original


@pytest.mark.parametrize("dependencies", ["TASK-1, TASK-2", ["TASK-1, TASK-2"]])
def test_renumber_repoints_comma_separated_dependencies(project, dependencies):
    repo = MutableRepository(project)
    repo.create_task(title="Build", status="Done")
    repo.create_task(title="Test", status="Done")
    task = repo.create_task(title="Ship")
    repo.replace_task_frontmatter_values(task.id, {"dependencies": dependencies})
    service = OrchestrationService(project)
    assert service.queue().items[2].category == "eligible"
    repo.renumber_task("TASK-1", "TASK-9")
    assert repo.get_task(task.id).parsed.frontmatter["dependencies"] == ["TASK-9", "TASK-2"]
    item = next(item for item in service.queue().items if item.task_id == task.id)
    assert item.category == "eligible", item.dependency_ids


def test_cycle_check_includes_scalar_dependency(project):
    repo = MutableRepository(project)
    first = repo.create_task(title="Build")
    second = repo.create_task(title="Test")
    repo.replace_task_frontmatter_values(second.id, {"dependencies": first.id})
    with pytest.raises(TaskMutationError, match="Circular"):
        repo.edit_task(first.id, dependencies=[second.id])


@pytest.mark.parametrize("explicit_id", [True, False])
def test_doctor_detects_padded_id_collision(project, explicit_id):
    task = MutableRepository(project).create_task(title="Zulu")
    other = task.path.with_name("task-001 - Alpha.md")
    source = task.raw_source.replace("TASK-1", "TASK-001").replace("Zulu", "Alpha")
    other.write_text(source if explicit_id else source.replace("id: TASK-001\n", ""))
    report = diagnose(project)
    assert report.duplicate_ids and set(report.duplicate_ids[0].paths) == {task.path, other}
    assert len(ReadOnlyRepository(project).list_tasks()) == 1


def test_cli_edit_refuses_ambiguous_task_id(project):
    task = MutableRepository(project).create_task(title="Zulu")
    other = task.path.with_name("task-001 - Alpha.md")
    other.write_text(task.raw_source.replace("TASK-1", "TASK-001").replace("Zulu", "Alpha"))
    before = {path: path.read_bytes() for path in (task.path, other)}
    args = ["--cwd", str(project.root), "task", "edit", "TASK-1", "--status", "Done", "--plain"]
    result = CliRunner().invoke(main, args)
    assert other.read_bytes() == before[other], result.output
    assert task.path.read_bytes() == before[task.path] and result.exit_code != 0
    assert task.path.name in result.output and other.name in result.output
    assert "task renumber" in result.output
    repo = MutableRepository(project)
    repo.renumber_task(str(other), "TASK-9")
    assert repo.edit_task("TASK-001", status="Done").title == "Zulu"
    assert repo.get_task("TASK-9").title == "Alpha"


def test_checklist_append_does_not_reuse_surviving_id(project):
    repo = MutableRepository(project)
    items = ["Build", "Test", "Ship"]
    task = repo.create_task(title="Release", acceptance_criteria=items, definition_of_done=items)
    updated = repo.edit_task(
        task.id,
        remove_ac=[2],
        acceptance_criteria_add=["Publish notes"],
        remove_dod=[2],
        definition_of_done_add=["Publish notes"],
    )
    for marker in ("AC", "DOD"):
        assert [item.item_id for item in updated.parsed.checklists[marker]] == ["1", "3", "4"]


@pytest.mark.asyncio
async def test_tui_title_edit_preserves_concurrent_changes(project):
    pytest.importorskip("textual")
    from textual.widgets import Input

    from backlog_py.tui.app import BacklogTuiApp

    task = MutableRepository(project).create_task(title="Build", description="Old description")
    app = BacklogTuiApp(project=project, data_source=LocalBoardDataSource(project), refresh_interval=60)
    async with app.run_test(size=(120, 48)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.press("u")
        await pilot.pause()
        dialog = pilot.app.screen
        dialog.query_one("#edit-title", Input).value = "Package"
        MutableRepository(project).edit_task(task.id, status="Done", description="New description")
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
    current = MutableRepository(project).get_task(task.id)
    assert current.title == "Package"
    assert (current.status, current.description) == ("Done", "New description"), current.title


def test_tui_resolves_padded_dependencies_like_queue(project):
    repo = MutableRepository(project)
    repo.create_task(task_id="TASK-001", title="Build", status="Done")
    task = repo.create_task(title="Publish", dependencies=["TASK-1"])
    item = next(item for item in OrchestrationService(project).queue().items if item.task_id == task.id)
    assert item.category == "eligible"
    board = LocalBoardDataSource(project).load_board()
    state = dependency_state_for_task(board, board.columns["To Do"][0])
    assert not state.is_blocked, state


@pytest.mark.asyncio
async def test_tui_navigates_padded_dependency_in_both_directions(project):
    pytest.importorskip("textual")
    from backlog_py.tui.app import BacklogTuiApp

    repo = MutableRepository(project)
    dependency = repo.create_task(task_id="TASK-001", title="Build", status="Done")
    task = repo.create_task(title="Publish", dependencies=["TASK-1"])
    app = BacklogTuiApp(project=project, data_source=LocalBoardDataSource(project), refresh_interval=60)
    async with app.run_test(size=(120, 48)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.selected_task_id == task.id
        await pilot.press("d")
        assert app.selected_task_id == dependency.id
        await pilot.press("shift+d")
        assert app.selected_task_id == task.id


@pytest.mark.asyncio
async def test_tui_keeps_unsaved_text_on_overlapping_edit(project):
    pytest.importorskip("textual")
    from textual.widgets import TextArea

    from backlog_py.tui.app import BacklogTuiApp

    task = MutableRepository(project).create_task(title="Build", description="Original")
    app = BacklogTuiApp(project=project, data_source=LocalBoardDataSource(project), refresh_interval=60)
    async with app.run_test(size=(120, 48)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.press("u")
        await pilot.pause()
        app.screen.query_one("#edit-description", TextArea).text = "My draft"
        MutableRepository(project).edit_task(task.id, description="Their edit")
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert MutableRepository(project).get_task(task.id).description == "Their edit"
        assert app.screen.query_one("#edit-description", TextArea).text == "My draft"


def test_mcp_field_conflict_rejects_whole_edit(project):
    task = MutableRepository(project).create_task(title="Build", labels=["done"])
    result = handle_jsonrpc_message({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "task_edit",
            "arguments": {
                "project": str(project.root),
                "taskId": task.id,
                "title": "Publish",
                "labels": [],
                "ifUnchanged": {"labels": ["pending"]},
            },
        },
    })
    assert result["result"]["isError"]
    assert task.path.read_text() == task.raw_source
