from __future__ import annotations

import os
import re
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from functools import cached_property
from math import inf, isfinite
from pathlib import Path
from typing import Iterable, Iterator, Sequence, TypedDict

import yaml
from loguru import logger

from backlog_py.core.errors import NotFoundError
from backlog_py.core.ids import (
    format_child_task_id,
    format_numbered_id,
    ids_equivalent,
    numeric_id_key,
    parse_dependency_ids,
    reference_key,
)
from backlog_py.core.models import BacklogConfig, BacklogProject, ParsedTaskMarkdown, TaskMarkdownSection
from backlog_py.core.status_callback import execute_status_callback
from backlog_py.markdown.task_parser import parse_task_markdown, read_task_frontmatter, salvage_frontmatter_id
from backlog_py.runtime.git import (
    GitTaskSnapshot,
    current_task_snapshot_timestamps,
    list_active_branch_task_snapshots,
    maybe_fetch_remote_refs,
    other_checkout_task_file_names,
    uncommitted_task_paths,
)
from backlog_py.search.simple import SearchText, prepare_search_text, ranked_matches
from backlog_py.security.paths import PathContainmentError, assert_path_within_base
from backlog_py.storage.atomic import atomic_replace_text
from backlog_py.storage.config import load_config
from backlog_py.storage.project import discover_project


_TASK_ID_RE = re.compile(r"^[A-Z]+-\d+(?:\.\d+)*$")
_CHECKLIST_LINE_RE = re.compile(r"^(?P<prefix>\s*[-*]\s+\[)[ xX](?P<suffix>\]\s+.*)$")
_SECTION_MARKER_LINE_RE = re.compile(r"^<!-- SECTION:(?P<name>[A-Z0-9_ -]+):(?P<kind>BEGIN|END) -->\s*$")
_NO_STATUS_CALLBACK_UPDATE = object()
_DEFAULT_PRIORITIES = ("high", "medium", "low")
_SECTION_NAME_ALIASES = {
    "IMPLEMENTATION_NOTES": ("IMPLEMENTATION_NOTES", "NOTES"),
}


@dataclass(frozen=True)
class TaskRecord:
    id: str
    title: str
    status: str
    path: Path
    parsed: ParsedTaskMarkdown

    @property
    def description(self) -> str:
        return self.section_content("DESCRIPTION")

    def section_content(self, name: str) -> str:
        """Read the same block an edit would replace, including legacy names."""
        section = _find_section(self.parsed, name)
        return "" if section is None else section.content.strip()

    @property
    def description_or_legacy_body(self) -> str:
        if "DESCRIPTION" in self.parsed.sections:
            return self.description
        return self.body.strip()

    @property
    def body(self) -> str:
        return self.parsed.body

    @property
    def raw_source(self) -> str:
        return self.parsed.raw_source

    @cached_property
    def search_text(self) -> SearchText:
        """Everything a query is matched against, normalised and tokenised once.

        Preparing a task's full source costs far more than scoring it, and a
        record held by a cached scan is searched again and again. The record is
        immutable, so the prepared form stays valid for as long as it lives.
        (``cached_property`` stores into the instance ``__dict__`` directly,
        which a frozen dataclass still allows.)
        """
        return prepare_search_text("\n".join([self.id, self.title, self.status, self.raw_source]))


@dataclass(frozen=True)
class TaskSortResult:
    task_ids: tuple[str, ...]
    changed_task_ids: tuple[str, ...]


@dataclass(frozen=True)
class TaskRenumberResult:
    renamed: tuple[tuple[str, str], ...]
    updated_references: tuple[str, ...]
    # Set when a task FILE was renumbered: references stay with the file that kept the id.
    references_left_on: str | None = None


@dataclass(frozen=True)
class _TaskSourceUpdate:
    task_id: str
    path: Path
    original_source: str
    updated_source: str
    target_path: Path | None = None
    """Where the source goes when it moves; ``path`` is removed once every write in the batch lands."""


@dataclass(frozen=True)
class _VisibleTaskRecord:
    bucket: str
    task: TaskRecord
    committed_at: float


class ReadOnlyRepository:
    def __init__(
        self,
        project: BacklogProject,
        *,
        refresh_remote_refs: bool = True,
        include_active_branch_snapshots: bool = True,
        use_sqlite_index: bool | None = None,
    ) -> None:
        self.project = project
        self._refresh_remote_refs = refresh_remote_refs
        self._include_active_branch_snapshots = include_active_branch_snapshots
        self._use_sqlite_index = _sqlite_index_enabled() if use_sqlite_index is None else use_sqlite_index
        self._remote_refs_refreshed = False
        self._visible_task_records: dict[str, list[TaskRecord]] | None = None
        self._lookup_task_records: list[TaskRecord] | None = None
        self._task_dir_records: dict[Path, list[TaskRecord]] = {}
        self._unparsed_task_paths: set[Path] = set()

    @classmethod
    def from_path(cls, cwd: Path) -> "ReadOnlyRepository":
        return cls(discover_project(Path.cwd(), explicit_cwd=cwd))

    def list_tasks(
        self,
        *,
        status: str | None = None,
        assignee: str | Sequence[str] | None = None,
        labels: str | Sequence[str] | None = None,
        priority: str | None = None,
        milestone: str | None = None,
        parent_task_id: str | None = None,
    ) -> list[TaskRecord]:
        tasks = sorted(self._load_tasks(), key=_task_record_sort_key)
        return [
            task
            for task in tasks
            if _task_matches_filters(
                task,
                task_prefix=self.project.config.task_prefix,
                status=status,
                assignee=assignee,
                labels=labels,
                priority=priority,
                milestone=milestone,
                parent_task_id=parent_task_id,
            )
        ]

    def get_task(self, task_id: str) -> TaskRecord:
        try:
            normalized_lookup_id = _normalize_dependency_id(task_id, self.project.config.task_prefix)
        except TaskMutationError:
            normalized_lookup_id = task_id

        def matches(candidate_id: str) -> bool:
            return ids_equivalent(candidate_id, task_id) or ids_equivalent(candidate_id, normalized_lookup_id)

        for task in self.list_tasks():
            if matches(task.id):
                return task
        for task in self._lookup_task_records_cached():
            if matches(task.id):
                return task
        raise NotFoundError(f"Task not found: {task_id}")

    def _task_lookup_dirs(self) -> tuple[Path, ...]:
        """Directories that back task lookups and id reservation, in priority order.

        Completed and archived tasks are included so that a task never becomes
        unaddressable after being moved, and so their ids are never reused.
        """
        return (
            self.project.backlog_dir / "tasks",
            self.project.backlog_dir / "completed",
            self.project.backlog_dir / "archive" / "tasks",
        )

    def _lookup_task_records_cached(self) -> list[TaskRecord]:
        """Every on-disk task across all buckets, loaded once per repository instance."""
        if self._lookup_task_records is None:
            records: list[TaskRecord] = []
            for directory in self._task_lookup_dirs():
                records.extend(self._task_dir_records_cached(directory))
            self._lookup_task_records = records
        return self._lookup_task_records

    def _task_dir_records_cached(self, directory: Path) -> list[TaskRecord]:
        """Parse one task directory at most once per repository instance.

        ``tasks/`` and ``completed/`` are read by both the visible-record scan
        and the lookup scan; sharing the parse keeps the "everything get_task
        can resolve" invariant (the same files, including duplicate-id losers
        the visible scan drops) at half the I/O.
        """
        cached = self._task_dir_records.get(directory)
        if cached is None:
            cached = _load_tasks_from_dir(directory, unparsed_paths=self._unparsed_task_paths)
            self._task_dir_records[directory] = cached
        return cached

    def _local_task_frontmatters(self) -> Iterator[tuple[Path, str, dict[str, object]]]:
        """Read task and draft metadata even when an owned body section is damaged."""
        for directory in (
            *self._task_lookup_dirs(),
            self.project.backlog_dir / "drafts",
            self.project.backlog_dir / "archive" / "drafts",
        ):
            for record in self._task_dir_records_cached(directory):
                yield record.path, record.id, record.parsed.frontmatter
        for path in self._unparsed_task_paths:
            try:
                frontmatter = read_task_frontmatter(path)
            except (OSError, ValueError):
                continue
            if frontmatter:
                yield path, str(frontmatter.get("id") or _id_from_filename(path)), frontmatter

    def _all_known_task_records(self) -> list[TaskRecord]:
        """Active, completed, and archived tasks — everything ``get_task`` can resolve.

        Dependency and parent validation uses this so that completing a task does
        not retroactively make it unreferenceable.
        """
        records = list(self.list_tasks())
        seen = {reference_key(task.id) for task in records}
        for task in self._lookup_task_records_cached():
            if reference_key(task.id) not in seen:
                seen.add(reference_key(task.id))
                records.append(task)
        return records

    def _reserved_task_ids(self) -> set[str]:
        """Casefolded ids in all task buckets, including unreadable files."""
        ids = {task.id.casefold() for task in self.list_tasks()}
        ids.update(task.id.casefold() for task in self._lookup_task_records_cached())
        for path in self._unparsed_task_paths:
            ids.add(_id_from_filename(path).casefold())
            if salvaged := salvage_frontmatter_id(path):
                ids.add(salvaged.casefold())
        return ids

    def _task_id_is_reserved(self, candidate: str) -> bool:
        """Zero-padding-insensitive reservation check.

        ``TASK-7`` and ``TASK-007`` denote the same task to ``get_task``, so both
        forms must be refused when either is already on disk — otherwise two files
        claim one id and the original becomes unaddressable.
        """
        candidate_key = reference_key(candidate)
        return any(reference_key(reserved) == candidate_key for reserved in self._reserved_task_ids())

    def _invalidate_task_cache(self) -> None:
        self._visible_task_records = None
        self._lookup_task_records = None
        self._task_dir_records.clear()
        self._unparsed_task_paths.clear()

    def _safe_task_path(self, candidate: Path) -> Path:
        """Assert a task file lives under the backlog directory.

        The base must be a trusted anchor, not the candidate's own parent:
        "is X inside its own parent" is vacuously true, and resolving an
        attacker-planted directory symlink would launder an escape into a
        containment pass. Anchoring on the backlog dir means a symlinked
        ``tasks/`` resolves outside it and is rejected.
        """
        return _mutation_path(self.project.backlog_dir, candidate)

    def list_completed_tasks(self) -> list[TaskRecord]:
        return sorted(self._load_completed_tasks(), key=_task_record_sort_key)

    def search_tasks(
        self,
        query: str = "",
        *,
        status: str | None = None,
        assignee: str | Sequence[str] | None = None,
        labels: str | Sequence[str] | None = None,
        priority: str | None = None,
        milestone: str | None = None,
        parent_task_id: str | None = None,
        modified_files: str | Sequence[str] | None = None,
    ) -> list[TaskRecord]:
        tasks = [*self.list_tasks(), *self.list_completed_tasks()]
        filtered = [
            task
            for task in tasks
            if _task_matches_filters(
                task,
                task_prefix=self.project.config.task_prefix,
                status=status,
                assignee=assignee,
                labels=labels,
                priority=priority,
                milestone=milestone,
                parent_task_id=parent_task_id,
            )
            if _matches_modified_file_filters(task, modified_files)
        ]
        return ranked_matches(filtered, query, _search_text)

    def board(self) -> "OrderedDict[str, list[TaskRecord]]":
        statuses = self.project.config.statuses or _statuses_from_tasks(self.list_tasks())
        board: OrderedDict[str, list[TaskRecord]] = OrderedDict((status, []) for status in statuses)
        for task in self.list_tasks():
            board.setdefault(task.status, []).append(task)
        return board

    def _load_tasks(self) -> list[TaskRecord]:
        return list(self._load_visible_task_records()["tasks"])

    def _load_completed_tasks(self) -> list[TaskRecord]:
        return list(self._load_visible_task_records()["completed"])

    def _load_visible_task_records(self) -> dict[str, list[TaskRecord]]:
        if self._visible_task_records is not None:
            return self._visible_task_records
        self._ensure_remote_refs()
        if self._use_sqlite_index:
            from backlog_py.indexing.sqlite import SQLiteIndexError

            try:
                self._visible_task_records = self._load_visible_task_records_from_sqlite_index()
                return self._visible_task_records
            except (OSError, SQLiteIndexError, ValueError) as exc:
                logger.warning("SQLite task index unavailable, falling back to markdown: {}", exc)
        self._visible_task_records = self._load_visible_task_records_from_markdown()
        return self._visible_task_records

    def _load_visible_task_records_from_sqlite_index(self) -> dict[str, list[TaskRecord]]:
        from backlog_py.indexing.sqlite import load_task_sources

        sources = load_task_sources(
            self.project,
            include_active_branch_snapshots=self._include_active_branch_snapshots,
            rebuild=self._build_indexed_task_sources,
        )
        visible: dict[str, list[TaskRecord]] = {"tasks": [], "completed": []}
        for source in sources:
            if source.bucket not in visible:
                raise ValueError(f"Unsupported SQLite index task bucket: {source.bucket}")
            parsed = parse_task_markdown(source.source)
            visible[source.bucket].append(_task_record_from_parsed(self.project.root / source.relative_path, parsed))
        return visible

    def _build_indexed_task_sources(self) -> list["IndexedTaskSource"]:
        from backlog_py.indexing.sqlite import IndexedTaskSource

        # Keep transient rebuild records separate from later task lookups.
        snapshot = ReadOnlyRepository(
            self.project,
            refresh_remote_refs=False,
            include_active_branch_snapshots=self._include_active_branch_snapshots,
            use_sqlite_index=False,
        )
        sources: list[IndexedTaskSource] = []
        candidates = snapshot._visible_task_candidates_from_markdown()
        for bucket in ("tasks", "completed"):
            for candidate in candidates[bucket]:
                try:
                    relative_path = candidate.task.path.relative_to(self.project.root).as_posix()
                except ValueError:
                    continue
                sources.append(
                    IndexedTaskSource(
                        bucket=bucket,
                        relative_path=relative_path,
                        source=candidate.task.raw_source,
                    )
                )
        return sources

    def _load_visible_task_records_from_markdown(self) -> dict[str, list[TaskRecord]]:
        candidates = self._visible_task_candidates_from_markdown()
        return {
            "tasks": [
                candidate.task
                for candidate in candidates["tasks"]
            ],
            "completed": [
                candidate.task
                for candidate in candidates["completed"]
            ],
        }

    def _visible_task_candidates_from_markdown(self) -> dict[str, list[_VisibleTaskRecord]]:
        local = {
            bucket: self._task_dir_records_cached(self.project.backlog_dir / bucket)
            for bucket in ("tasks", "completed")
        }
        branch_records = (
            _load_active_branch_records(self.project) if self._include_active_branch_snapshots else []
        )
        # Commit times only decide between different versions of one id. Every
        # other id resolves the same without them, and finding them is a walk of
        # the project's history: 9 of the 14 seconds a 6,700-task board took.
        versions: dict[str, set[tuple[Path, str]]] = {}
        for task in [*local["tasks"], *local["completed"], *(record.task for record in branch_records)]:
            versions.setdefault(reference_key(task.id), set()).add((task.path, task.raw_source))
        contested = {
            bucket: [task for task in tasks if len(versions[reference_key(task.id)]) > 1]
            for bucket, tasks in local.items()
        }
        # An uncommitted file is newer than any commit, so it wins its id on git
        # status alone -- which is what parallel agents taking one id leave.
        uncommitted = uncommitted_task_paths(
            self.project, [task.path for tasks in contested.values() for task in tasks]
        ) or set()
        settled = {reference_key(task.id) for tasks in contested.values() for task in tasks if task.path in uncommitted}
        candidates: list[_VisibleTaskRecord] = []
        for bucket, tasks in local.items():
            # One batched git call per directory instead of three per file.
            timestamps = current_task_snapshot_timestamps(
                self.project, [task.path for task in contested[bucket] if reference_key(task.id) not in settled]
            )
            for task in tasks:
                if task.path in uncommitted:
                    committed_at = inf
                elif reference_key(task.id) in settled:
                    committed_at = -inf  # loses to the uncommitted file, as any commit time would
                else:
                    committed_at = timestamps.get(task.path, inf)
                candidates.append(_VisibleTaskRecord(bucket, task, committed_at))
        candidates.extend(branch_records)

        # Each record's sort key is carried alongside it, so a candidate is
        # keyed once no matter how many rivals it is compared against.
        selected: dict[str, tuple[_VisibleTaskRecord, float]] = {}
        for candidate in candidates:
            key = reference_key(candidate.task.id)
            candidate_key = _visible_record_key(candidate)
            existing = selected.get(key)
            if existing is None:
                selected[key] = (candidate, candidate_key)
                continue
            current, current_key = existing
            if candidate_key > current_key:
                winner, winner_key, loser = candidate, candidate_key, current
            elif candidate_key < current_key:
                winner, winner_key, loser = current, current_key, candidate
            else:
                # Equal timestamps happen outside a worktree, or when both files
                # are dirty. Break the tie by path so list/board/export do not
                # silently disagree between runs.
                winner, loser = sorted((candidate, current), key=lambda record: str(record.task.path))
                winner_key = candidate_key
            selected[key] = (winner, winner_key)
            if candidate.task.path != current.task.path:
                # Whichever arm resolved it, one of these files is now invisible
                # everywhere until the duplicate id is fixed — always say so.
                logger.warning(
                    "Duplicate task id {}: using {} and ignoring {}",
                    candidate.task.id,
                    winner.task.path,
                    loser.task.path,
                )

        return {
            "tasks": [
                candidate
                for candidate, _ in selected.values()
                if candidate.bucket == "tasks"
            ],
            "completed": [
                candidate
                for candidate, _ in selected.values()
                if candidate.bucket == "completed"
            ],
        }

    def _ensure_remote_refs(self) -> None:
        if not self._refresh_remote_refs:
            return
        if self._remote_refs_refreshed:
            return
        self._remote_refs_refreshed = True
        maybe_fetch_remote_refs(self.project)


def _sqlite_index_enabled() -> bool:
    value = os.environ.get("BACKLOG_PY_SQLITE_INDEX", "")
    return value.strip().casefold() in {"1", "true", "yes", "on"}


def _load_tasks_from_dir(task_dir: Path, *, unparsed_paths: set[Path] | None = None) -> list[TaskRecord]:
    if not task_dir.is_dir():
        return []
    # Anchor on the directory as it actually resolves, so relocating the whole
    # bucket onto another volume keeps working while a single planted link does
    # not. Deliberately laxer than `assert_trusted_subpath`, which refuses even
    # an in-project symlink: that guards a *write* anchor, where a redirect
    # silently corrupts another managed directory. Here the only risk is reading
    # a file the project does not own, so a link staying inside the bucket
    # discloses nothing new.
    resolved_dir = task_dir.resolve()
    records: list[TaskRecord] = []
    for path in sorted(task_dir.glob("*.md")):
        try:
            resolved = path.resolve()
        except OSError as exc:
            logger.warning("Skipping unreadable task file {}: {}", path, exc)
            continue
        if resolved != resolved_dir and not resolved.is_relative_to(resolved_dir):
            # A symlink out of the bucket would otherwise have its contents
            # parsed and surfaced as a task on the board, in search, and through
            # the MCP read tools.
            logger.warning(
                "Skipping task file {}: it resolves to {}, outside {}",
                path,
                resolved,
                resolved_dir,
            )
            continue
        try:
            records.append(_load_task(path))
        except (ValueError, OSError) as exc:
            # A single unparsable file must not make the whole repository
            # unreadable; skip it (as branch snapshots already do) and warn.
            if unparsed_paths is not None:
                unparsed_paths.add(path)
            logger.warning("Skipping unreadable task file {}: {}", path, exc)
    return records


def _load_active_branch_records(project: BacklogProject) -> list[_VisibleTaskRecord]:
    # Branches overwhelmingly share task files: 154 branches of one project held
    # 684,212 copies of 7,451 distinct files. A version contests an id with its
    # newest copy, and on a tie the later copy wins, so keeping one record per
    # version -- its newest copy, re-inserted at the later of tied ones -- picks
    # every winner the full list would, for a hundredth of the parsing.
    newest: dict[tuple[str, str], GitTaskSnapshot] = {}
    for snapshot in list_active_branch_task_snapshots(project):
        key = (snapshot.relative_path, snapshot.source)
        kept = newest.get(key)
        if kept is None or snapshot.committed_at >= kept.committed_at:
            newest.pop(key, None)
            newest[key] = snapshot
    records: list[_VisibleTaskRecord] = []
    for snapshot in newest.values():
        bucket = _bucket_for_snapshot(project, snapshot.relative_path)
        if bucket is None:
            continue
        try:
            parsed = parse_task_markdown(snapshot.source)
        except ValueError:
            continue
        records.append(
            _VisibleTaskRecord(
                bucket=bucket,
                task=_task_record_from_parsed(project.root / snapshot.relative_path, parsed),
                committed_at=snapshot.committed_at,
            )
        )
    return records


def _bucket_for_snapshot(project: BacklogProject, relative_path: str) -> str | None:
    try:
        backlog_path = project.backlog_dir.relative_to(project.root).as_posix()
    except ValueError:
        return None
    if relative_path.startswith(f"{backlog_path}/tasks/"):
        return "tasks"
    if relative_path.startswith(f"{backlog_path}/completed/"):
        return "completed"
    return None


def _visible_record_key(record: _VisibleTaskRecord) -> float:
    return record.committed_at


class TaskMutationError(ValueError):
    """Raised when a task mutation request is invalid or unsupported."""


class ChecklistEdit(TypedDict, total=False):
    check_ac: list[int]
    uncheck_ac: list[int]
    check_dod: list[int]
    uncheck_dod: list[int]


def checklist_edit_arguments(section: str, index: int, *, checked: bool) -> ChecklistEdit:
    if section == "AC":
        return {"check_ac": [index]} if checked else {"uncheck_ac": [index]}
    if section == "DOD":
        return {"check_dod": [index]} if checked else {"uncheck_dod": [index]}
    raise TaskMutationError("Checklist must be AC or DOD")


class MutableRepository(ReadOnlyRepository):
    def __init__(self, project: BacklogProject, *, refresh_remote_refs: bool = True) -> None:
        super().__init__(
            project,
            refresh_remote_refs=refresh_remote_refs,
            include_active_branch_snapshots=False,
            use_sqlite_index=False,
        )

    @classmethod
    def from_path(cls, cwd: Path) -> "MutableRepository":
        return cls(discover_project(Path.cwd(), explicit_cwd=cwd))

    def get_task_for_write(self, task_id: str) -> TaskRecord:
        """A write needs one local file, even if the board picked a duplicate winner."""
        task = self.get_task(task_id)
        self._require_unique_id(reference_key(task.id))
        return task

    def _require_unique_id(self, key: str) -> None:
        carriers = [record for record in self._lookup_task_records_cached() if reference_key(record.id) == key]
        if len(carriers) > 1:
            names = ", ".join(self._display_path(record.path) for record in carriers)
            raise TaskMutationError(
                f"{carriers[0].id} is on {len(carriers)} files ({names}); "
                "name the file to renumber, e.g. `task renumber <file> NEW_ID`"
            )

    def create_task(
        self,
        *,
        title: str,
        task_id: str | None = None,
        status: str | None = None,
        description: str = "",
        plan: str = "",
        notes: str = "",
        final_summary: str = "",
        parent_task_id: str | None = None,
        acceptance_criteria: Sequence[str] | None = None,
        definition_of_done: Sequence[str] | None = None,
        definition_of_done_add: Sequence[str] | None = None,
        disable_definition_of_done_defaults: bool = False,
        dependencies: Sequence[str] | None = None,
        assignees: Sequence[str] | None = None,
        labels: Sequence[str] | None = None,
        priority: str | None = None,
        milestone: str | None = None,
        ordinal: int | float | str | None = None,
        references: Sequence[str] | None = None,
        documentation: Sequence[str] | None = None,
        modified_files: Sequence[str] | None = None,
        on_status_change: str | bool | None = None,
    ) -> TaskRecord:
        current_config = load_config(self.project.config_path)
        normalized_on_status_change = _normalize_on_status_change_create(on_status_change)
        known_tasks = self._all_known_task_records()
        normalized_parent_task_id = _normalize_parent_task_id(
            parent_task_id, known_tasks, current_config.task_prefix
        )
        normalized_id = _normalize_task_id(
            task_id or (
                self._next_child_task_id(normalized_parent_task_id)
                if normalized_parent_task_id is not None
                else self._next_task_id(current_config)
            ),
            current_config.task_prefix,
        )
        if self._task_id_is_reserved(normalized_id):
            raise TaskMutationError(f"Task id already exists: {normalized_id}")
        normalized_dependencies = _normalize_dependency_ids(dependencies, current_config.task_prefix)
        _reject_missing_dependencies(normalized_dependencies, known_tasks)
        _reject_circular_dependencies(normalized_id, normalized_dependencies, known_tasks)
        task_status = current_config.default_status if status is None else status
        if not self._status_is_assignable(task_status, config=current_config):
            raise TaskMutationError(f"Unknown status: {task_status}")
        target = self._task_path(normalized_id, title)
        if target.exists():
            raise TaskMutationError(f"Task path already exists: {target.name}")
        task_definition_of_done = _definition_of_done_for_create(
            explicit=definition_of_done,
            additions=definition_of_done_add,
            defaults=current_config.definition_of_done,
            disable_defaults=disable_definition_of_done_defaults,
        )
        content = _new_task_source(
            task_id=normalized_id,
            title=title,
            status=task_status,
            description=description,
            plan=plan,
            notes=notes,
            final_summary=final_summary,
            acceptance_criteria=acceptance_criteria or (),
            definition_of_done=task_definition_of_done,
            dependencies=normalized_dependencies,
            assignees=_normalize_metadata_list(assignees),
            labels=_normalize_metadata_list(labels),
            priority=_normalize_optional_string(priority),
            milestone=_normalize_optional_string(milestone),
            ordinal=normalize_ordinal_value(ordinal),
            parent_task_id=normalized_parent_task_id,
            references=_normalize_metadata_list(references),
            documentation=_normalize_metadata_list(documentation),
            modified_files=_normalize_metadata_list(modified_files),
            on_status_change=normalized_on_status_change,
            created_date=_current_task_timestamp(current_config.include_datetime_in_dates),
        )
        parse_task_markdown(content)
        _atomic_write_text(target, content, base=self.project.backlog_dir)
        self._invalidate_task_cache()
        return _load_task(target)

    def edit_task(
        self,
        task_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        plan: str | None = None,
        append_plan: Sequence[str] | None = None,
        clear_plan: bool = False,
        notes: str | None = None,
        append_notes: Sequence[str] | None = None,
        acceptance_criteria: Sequence[str] | None = None,
        acceptance_criteria_add: Sequence[str] | None = None,
        definition_of_done_add: Sequence[str] | None = None,
        final_summary: str | None = None,
        append_final_summary: Sequence[str] | None = None,
        clear_final_summary: bool = False,
        check_ac: Sequence[int] | None = None,
        check_dod: Sequence[int] | None = None,
        uncheck_ac: Sequence[int] | None = None,
        uncheck_dod: Sequence[int] | None = None,
        remove_ac: Sequence[int] | None = None,
        remove_dod: Sequence[int] | None = None,
        dependencies: Sequence[str] | None = None,
        assignees: Sequence[str] | None = None,
        labels: Sequence[str] | None = None,
        priority: str | None = None,
        clear_priority: bool = False,
        milestone: str | None = None,
        ordinal: int | float | str | None = None,
        clear_milestone: bool = False,
        references: Sequence[str] | None = None,
        add_references: Sequence[str] | None = None,
        remove_references: Sequence[str] | None = None,
        documentation: Sequence[str] | None = None,
        add_documentation: Sequence[str] | None = None,
        remove_documentation: Sequence[str] | None = None,
        modified_files: Sequence[str] | None = None,
        status: str | None = None,
        on_status_change: str | bool | None = None,
        if_status: str | None = None,
        if_unchanged: dict[str, object] | None = None,
    ) -> TaskRecord:
        if priority is not None and clear_priority:
            raise TaskMutationError("Cannot set and clear priority in one edit")
        if milestone is not None and clear_milestone:
            raise TaskMutationError("Cannot set and clear milestone in one edit")
        task = self.get_task_for_write(task_id)
        if if_status is not None and task.status != if_status:
            raise TaskMutationError(f"{task.id} is {task.status!r}, not {if_status!r}; nothing was changed")
        if if_unchanged:
            _check_edit_fields(task, if_unchanged)
        old_status = task.status
        original_source = task.raw_source
        on_status_change_update = _normalize_on_status_change_update(on_status_change)
        safe_current_path = self._safe_task_path(task.path)
        target_path = safe_current_path
        if title is not None:
            target_path = self._task_path(task.id, title, base_dir=task.path.parent)
            if target_path != safe_current_path and target_path.exists():
                raise TaskMutationError(f"Task path already exists: {target_path.name}")
        normalized_dependencies = None
        if dependencies is not None:
            known_tasks = self._all_known_task_records()
            normalized_dependencies = _normalize_dependency_ids(dependencies, self.project.config.task_prefix)
            _reject_missing_dependencies(normalized_dependencies, known_tasks)
            _reject_circular_dependencies(task.id, normalized_dependencies, known_tasks)
        source = task.raw_source
        parsed = task.parsed
        if description is not None:
            source = _replace_section(source, parsed, "DESCRIPTION", _normalize_block(description))
            parsed = parse_task_markdown(source)
        if plan is not None:
            source = _replace_or_insert_section(source, parsed, "PLAN", _normalize_block(plan))
            parsed = parse_task_markdown(source)
        if append_plan:
            source = _append_to_structured_section(source, parsed, "PLAN", append_plan)
            parsed = parse_task_markdown(source)
        if clear_plan:
            source = _remove_section(source, parsed, "PLAN")
            parsed = parse_task_markdown(source)
        if notes is not None:
            source = _replace_section(source, parsed, "IMPLEMENTATION_NOTES", _normalize_block(notes))
            parsed = parse_task_markdown(source)
        if isinstance(append_notes, str):  # one string is one note, not a list of characters
            append_notes = [append_notes]
        if append_notes:
            source = _append_to_section(source, parsed, "IMPLEMENTATION_NOTES", append_notes)
            parsed = parse_task_markdown(source)
        if final_summary is not None:
            source = _replace_section(source, parsed, "FINAL_SUMMARY", _normalize_block(final_summary))
            parsed = parse_task_markdown(source)
        if append_final_summary:
            source = _append_to_section(source, parsed, "FINAL_SUMMARY", append_final_summary)
            parsed = parse_task_markdown(source)
        if clear_final_summary:
            source = _replace_section(source, parsed, "FINAL_SUMMARY", "")
            parsed = parse_task_markdown(source)
        if acceptance_criteria is not None:
            source = _replace_checklist_items(source, parsed, "AC", acceptance_criteria)
            parsed = parse_task_markdown(source)
        if check_ac:
            source = _set_checklist_indexes(source, parsed, "AC", check_ac, checked=True)
            parsed = parse_task_markdown(source)
        if check_dod:
            source = _set_checklist_indexes(source, parsed, "DOD", check_dod, checked=True)
            parsed = parse_task_markdown(source)
        if uncheck_ac:
            source = _set_checklist_indexes(source, parsed, "AC", uncheck_ac, checked=False)
            parsed = parse_task_markdown(source)
        if uncheck_dod:
            source = _set_checklist_indexes(source, parsed, "DOD", uncheck_dod, checked=False)
            parsed = parse_task_markdown(source)
        if remove_ac:
            source = _remove_checklist_indexes(source, parsed, "AC", remove_ac)
            parsed = parse_task_markdown(source)
        if remove_dod:
            source = _remove_checklist_indexes(source, parsed, "DOD", remove_dod)
            parsed = parse_task_markdown(source)
        if acceptance_criteria_add:
            source = _append_checklist_items(source, parsed, "AC", acceptance_criteria_add)
            parsed = parse_task_markdown(source)
        if definition_of_done_add:
            source = _append_checklist_items(source, parsed, "DOD", definition_of_done_add)
            parsed = parse_task_markdown(source)
        normalized_assignees = _normalize_metadata_list(assignees) if assignees is not None else None
        normalized_labels = _normalize_metadata_list(labels) if labels is not None else None
        normalized_priority = _normalize_optional_string(priority) if priority is not None else None
        normalized_milestone = _normalize_optional_string(milestone) if milestone is not None else None
        normalized_ordinal = normalize_ordinal_value(ordinal) if ordinal is not None else None
        normalized_references = _metadata_update(
            parsed.frontmatter,
            "references",
            replace=references,
            add=add_references,
            remove=remove_references,
        )
        normalized_documentation = _metadata_update(
            parsed.frontmatter,
            "documentation",
            replace=documentation,
            add=add_documentation,
            remove=remove_documentation,
        )
        normalized_modified_files = (
            _normalize_metadata_list(modified_files) if modified_files is not None else None
        )
        if (
            title is not None
            or status is not None
            or normalized_dependencies is not None
            or normalized_assignees is not None
            or normalized_labels is not None
            or normalized_priority is not None
            or clear_priority
            or normalized_milestone is not None
            or normalized_ordinal is not None
            or clear_milestone
            or normalized_references is not None
            or normalized_documentation is not None
            or normalized_modified_files is not None
            or on_status_change_update is not _NO_STATUS_CALLBACK_UPDATE
        ):
            updates: dict[str, object] = {}
            if title is not None:
                updates["title"] = title
            if status is not None:
                if not self._status_is_assignable(status):
                    raise TaskMutationError(f"Unknown status: {status}")
                updates["status"] = status
            if normalized_dependencies is not None:
                updates["dependencies"] = normalized_dependencies
            if normalized_assignees is not None:
                updates["assignee"] = normalized_assignees
            if normalized_labels is not None:
                updates["labels"] = normalized_labels
            if normalized_priority is not None:
                updates["priority"] = normalized_priority
            if clear_priority:
                updates["priority"] = None
            if normalized_milestone is not None:
                updates["milestone"] = normalized_milestone
            if normalized_ordinal is not None:
                updates["ordinal"] = normalized_ordinal
            if clear_milestone:
                updates["milestone"] = None
            if normalized_references is not None:
                updates["references"] = normalized_references
            if normalized_documentation is not None:
                updates["documentation"] = normalized_documentation
            if normalized_modified_files is not None:
                updates["modified_files"] = normalized_modified_files
            if on_status_change_update is not _NO_STATUS_CALLBACK_UPDATE:
                updates["onStatusChange"] = on_status_change_update
                # Clear the snake_case alias too. Leaving it behind lets a planted
                # `on_status_change:` survive a caller's explicit disable and then
                # be picked up by the alias fallback when the callback resolves.
                updates["on_status_change"] = None
            source = _replace_frontmatter_values(source, parsed, updates)
            parsed = parse_task_markdown(source)
        if source != original_source or target_path != safe_current_path:
            include_datetime = load_config(self.project.config_path).include_datetime_in_dates
            source = _replace_frontmatter_values(
                source,
                parsed,
                {"updated_date": _current_task_timestamp(include_datetime)},
            )
            parsed = parse_task_markdown(source)
        parse_task_markdown(source)
        _atomic_write_text(target_path, source, base=self.project.backlog_dir)
        if target_path != safe_current_path:
            safe_current_path.unlink()
        # Invalidate only once the rename is complete. Repopulating between the
        # write and the unlink would cache both files under one id and trip the
        # duplicate-id warning for a rename that is perfectly well-formed.
        self._invalidate_task_cache()
        updated_task = _load_task(target_path)
        if status is not None and updated_task.status != old_status:
            # Carry the caller's own command rather than a "trust me" flag: the
            # flag made the resolver skip its gate and re-read frontmatter, so a
            # planted key could ride in on a call that was disabling the hook.
            trusted_command: str | None = None
            if on_status_change_update is not _NO_STATUS_CALLBACK_UPDATE:
                trusted_command = on_status_change_update
            _run_status_change_callback(
                self.project,
                updated_task,
                old_status,
                updated_task.status,
                caller_supplied_command=trusted_command,
                caller_supplied_callback=on_status_change_update is not _NO_STATUS_CALLBACK_UPDATE,
            )
        return updated_task

    def replace_task_source(self, task_id: str, source: str) -> TaskRecord:
        task = self.get_task_for_write(task_id)
        safe_current_path = self._safe_task_path(task.path)
        parsed = parse_task_markdown(source)
        parsed_id = str(parsed.frontmatter.get("id") or "")
        if parsed_id.casefold() != task.id.casefold():
            raise TaskMutationError(f"Task source id mismatch: expected {task.id}, got {parsed_id or '<missing>'}")
        _atomic_write_text(safe_current_path, source, base=self.project.backlog_dir)
        self._invalidate_task_cache()
        return _load_task(safe_current_path)

    def replace_task_frontmatter_values(self, task_id: str, updates: dict[str, object]) -> TaskRecord:
        task = self.get_task_for_write(task_id)
        source = _replace_frontmatter_values(task.raw_source, task.parsed, updates)
        return self.replace_task_source(task.id, source)

    def status_assignment_options(self, *, config: BacklogConfig | None = None) -> tuple[str, ...]:
        current_config = config or load_config(self.project.config_path)
        return tuple(
            dict.fromkeys(
                status
                for status in [
                    *(current_config.statuses or ()),
                    current_config.default_status,
                    *(task.status for task in self.list_tasks()),
                ]
                if status.strip()
            )
        )

    def _status_is_assignable(self, status: str, *, config: BacklogConfig | None = None) -> bool:
        if not status.strip():
            return False
        current_config = config or load_config(self.project.config_path)
        return not current_config.statuses or status in self.status_assignment_options(config=current_config)

    def move_task_to_status(self, task_id: str, status: str) -> TaskRecord:
        task = self.get_task_for_write(task_id)
        if task.status == status:
            return task

        local_tasks = self.list_tasks()
        if not status.strip() or status not in self.status_assignment_options():
            raise TaskMutationError(f"Unknown status: {status}")
        targets = [
            candidate
            for candidate in local_tasks
            if candidate.status == status and candidate.id != task.id
        ]
        base = max((_task_ordinal(candidate) or 0 for candidate in targets), default=0)
        updates: list[_TaskSourceUpdate] = []
        for target in targets:
            if _task_ordinal(target) is not None:
                continue
            base = _next_task_ordinal(base)
            updates.append(
                _TaskSourceUpdate(
                    task_id=target.id,
                    path=target.path,
                    original_source=target.raw_source,
                    updated_source=_replace_frontmatter_values(
                        target.raw_source, target.parsed, {"ordinal": base}
                    ),
                )
            )

        base = _next_task_ordinal(base)
        config = load_config(self.project.config_path)
        updates.append(
            _TaskSourceUpdate(
                task_id=task.id,
                path=task.path,
                original_source=task.raw_source,
                updated_source=_replace_frontmatter_values(
                    task.raw_source,
                    task.parsed,
                    {
                        "status": status,
                        "ordinal": base,
                        "updated_date": _current_task_timestamp(
                            config.include_datetime_in_dates
                        ),
                    },
                ),
            )
        )
        _write_task_source_batch(self, updates)
        moved = self.get_task(task.id)
        _run_status_change_callback(self.project, moved, task.status, moved.status)
        return moved

    def sort_tasks(self, status: str, *, sort: str, direction: str | None = None) -> TaskSortResult:
        if sort == "priority":
            if direction is not None:
                raise TaskMutationError("Priority sorting does not support a direction")
        elif sort == "created":
            if direction not in {"asc", "desc"}:
                raise TaskMutationError("Created-date sorting requires an asc or desc direction")
        else:
            raise TaskMutationError(f"Unsupported task sort: {sort}")

        config = load_config(self.project.config_path)
        active_tasks = _load_tasks_from_dir(self.project.backlog_dir / "tasks")
        if status not in (config.statuses or ()) and status not in {task.status for task in active_tasks}:
            raise TaskMutationError(f"Unknown status: {status}")
        tasks = [task for task in active_tasks if task.status == status]
        if sort == "priority":
            priorities = config.priorities or _DEFAULT_PRIORITIES
            ordered_tasks = sorted(tasks, key=lambda task: _priority_order_key(task, priorities))
        else:
            valid_tasks: list[tuple[TaskRecord, datetime]] = []
            invalid_tasks: list[TaskRecord] = []
            for task in tasks:
                created = _created_datetime(task)
                if created is None:
                    invalid_tasks.append(task)
                else:
                    valid_tasks.append((task, created))
            valid_tasks.sort(key=lambda item: _task_sort_key(item[0].id))
            valid_tasks.sort(key=lambda item: item[1], reverse=direction == "desc")
            ordered_tasks = [
                *(task for task, _ in valid_tasks),
                *sorted(invalid_tasks, key=lambda task: _task_sort_key(task.id)),
            ]

        changed_task_ids = self._assign_task_ordinals(ordered_tasks)
        return TaskSortResult(
            task_ids=tuple(task.id for task in ordered_tasks),
            changed_task_ids=changed_task_ids,
        )

    def _assign_task_ordinals(self, tasks: Sequence[TaskRecord]) -> tuple[str, ...]:
        updates: list[_TaskSourceUpdate] = []
        for index, task in enumerate(tasks, start=1):
            ordinal = index * 1000
            current_ordinal = task.parsed.frontmatter.get("ordinal")
            updated_source = task.raw_source
            if type(current_ordinal) is not int or current_ordinal != ordinal:
                updated_source = _replace_frontmatter_values(
                    task.raw_source, task.parsed, {"ordinal": ordinal}
                )
            updates.append(
                _TaskSourceUpdate(
                    task_id=task.id,
                    path=task.path,
                    original_source=task.raw_source,
                    updated_source=updated_source,
                )
            )
        return tuple(_write_task_source_batch(self, updates))

    def archive_task(self, task_id: str) -> TaskRecord:
        task = self.get_task_for_write(task_id)
        safe_current_path = self._safe_task_path(task.path)
        archive_root = _mutation_path(self.project.backlog_dir, self.project.backlog_dir / "archive")
        archive_dir = _mutation_path(archive_root, archive_root / "tasks")
        archive_dir.mkdir(parents=True, exist_ok=True)
        target_path = _mutation_path(archive_dir, archive_dir / task.path.name)
        if target_path.exists():
            raise TaskMutationError(f"Archived task path already exists: {target_path.name}")
        os.replace(safe_current_path, target_path)
        self._invalidate_task_cache()
        return _load_task(target_path)

    def complete_task(self, task_id: str) -> TaskRecord:
        task = self.get_task_for_write(task_id)
        if not _is_done_status(task.status):
            raise TaskMutationError(f'Task {task.id} is not Done. Set status to "Done" before completing it.')
        safe_current_path = self._safe_task_path(task.path)
        completed_dir = _mutation_path(self.project.backlog_dir, self.project.backlog_dir / "completed")
        completed_dir.mkdir(parents=True, exist_ok=True)
        target_path = _mutation_path(completed_dir, completed_dir / task.path.name)
        if target_path.exists():
            raise TaskMutationError(f"Completed task path already exists: {target_path.name}")
        os.replace(safe_current_path, target_path)
        self._invalidate_task_cache()
        return _load_task(target_path)

    def _allocation_reserved_ids(self) -> set[str]:
        """Ids a new task must not take: this checkout's and every other one's.

        ``task list`` shows active-branch tasks and warns when one shares a local
        id, so allocating from local files alone handed out ids it then reported
        as duplicates. Other checkouts' ids come from file names, which this
        tool writes as ``<id> - <title>.md``. Explicit ids (``--id``) are still
        checked locally only.
        """
        return self._reserved_task_ids().union(self._other_checkout_task_files())

    def _other_checkout_task_files(self) -> dict[str, str]:
        """Casefolded id -> file name, for the task files on active branches and in other worktrees."""
        return {
            _id_from_filename(Path(name)).casefold(): name
            for name in other_checkout_task_file_names(self.project)
        }

    def renumber_task(self, task_id: str, new_task_id: str) -> TaskRenumberResult:
        """Give a task and its subtasks a new id, and repoint every parent and dependency reference.

        ``TASK-4`` -> ``TASK-9`` also moves ``TASK-4.1`` to ``TASK-9.1``. Only this
        checkout's files change. An id carried by two files is refused, since which
        one a reference means cannot be known; name the file to move instead
        (``task_id`` as a path) and only that file changes, because references and
        subtasks stay with the file that keeps the id.
        """
        config = load_config(self.project.config_path)
        records = self._lookup_task_records_cached()
        by_path = self._task_record_for_path(task_id, records)
        root = by_path if by_path is not None else self.get_task(task_id)
        new_root = _normalize_task_id(new_task_id, config.task_prefix)
        root_key = reference_key(root.id)
        if reference_key(new_root) == root_key:
            raise TaskMutationError(f"{root.id} already has id {new_root}")
        renames = {root_key: new_root}
        if by_path is None:
            depth = root.id.count(".") + 1
            for record in records:
                parts = record.id.strip().split(".", depth)
                if len(parts) > depth and ids_equivalent(".".join(parts[:depth]), root.id):
                    renames[reference_key(record.id)] = f"{new_root}.{parts[-1]}"
        # Ids on active branches and in other worktrees (uncommitted ones included)
        # are not in this checkout's files; a rename onto one recreates the collision.
        elsewhere = self._other_checkout_task_files()
        for old_key, target_id in renames.items():
            if by_path is None:
                self._require_unique_id(old_key)
            if self._task_id_is_reserved(target_id):
                raise TaskMutationError(f"Task id already exists: {target_id}")
            for other_id, name in elsewhere.items():
                if reference_key(other_id) == reference_key(target_id):
                    raise TaskMutationError(f"Task id {target_id} is on another active branch or worktree ({name})")

        updated_date = _current_task_timestamp(config.include_datetime_in_dates)
        updates: list[_TaskSourceUpdate] = []
        renamed: list[tuple[str, str]] = []
        updated_references: list[str] = []
        # Drafts carry the same parent/dependency fields; their draft-N ids never move.
        drafts = [] if by_path is not None else [
            record
            for directory in ("drafts", "archive/drafts")
            for record in _load_tasks_from_dir(self.project.backlog_dir / directory)
        ]
        task_dirs = self._task_lookup_dirs()
        for record in [*records, *drafts]:
            frontmatter = record.parsed.frontmatter
            changes: dict[str, object] = {}
            target_path = None
            new_id = renames.get(reference_key(record.id)) if record.path.parent in task_dirs else None
            if by_path is not None and record.path != root.path:
                new_id = None
            if new_id is not None:
                changes["id"] = new_id
                _, separator, slug = record.path.name.partition(" - ")
                target_path = record.path.with_name(
                    f"{new_id.lower()}{separator}{slug}" if separator else f"{new_id.lower()}{record.path.suffix}"
                )
                renamed.append((record.id, new_id))
            if by_path is not None:
                if not changes:
                    continue
                changes["updated_date"] = updated_date
                updates.append(
                    _TaskSourceUpdate(
                        task_id=record.id,
                        path=record.path,
                        original_source=record.raw_source,
                        updated_source=_replace_frontmatter_values(record.raw_source, record.parsed, changes),
                        target_path=target_path,
                    )
                )
                continue
            parent = frontmatter.get("parent_task_id")
            if isinstance(parent, str) and reference_key(parent) in renames:
                changes["parent_task_id"] = renames[reference_key(parent)]
            dependencies = parse_dependency_ids(frontmatter.get("dependencies"))
            repointed = [renames.get(reference_key(dependency), dependency) for dependency in dependencies]
            if repointed != dependencies:
                changes["dependencies"] = repointed
            if not changes:
                continue
            if new_id is None:
                updated_references.append(record.id)
            changes["updated_date"] = updated_date
            updates.append(
                _TaskSourceUpdate(
                    task_id=record.id,
                    path=record.path,
                    original_source=record.raw_source,
                    updated_source=_replace_frontmatter_values(record.raw_source, record.parsed, changes),
                    target_path=target_path,
                )
            )
        _write_task_source_batch(self, updates)
        return TaskRenumberResult(
            renamed=tuple(sorted(renamed, key=lambda pair: _task_sort_key(pair[0]))),
            updated_references=tuple(sorted(updated_references, key=_task_sort_key)),
            references_left_on=None if by_path is None else self._display_path(root.path),
        )

    def _display_path(self, path: Path) -> str:
        try:
            return path.relative_to(self.project.root).as_posix()
        except ValueError:
            return str(path)

    def _task_record_for_path(self, value: str, records: list[TaskRecord]) -> TaskRecord | None:
        """The task file ``value`` names (relative to the project or the cwd), or None if it is an id."""
        for base in (self.project.root, Path.cwd()):
            candidate = (base / value).resolve()
            if candidate.is_file():
                for record in records:
                    if record.path.resolve() == candidate:
                        return record
                raise TaskMutationError(f"{value} is not a task file in this project")
        return None

    def _next_task_id(self, config: BacklogConfig | None = None) -> str:
        current_config = config or self.project.config
        max_id = 0
        prefix = current_config.task_prefix.upper()
        pattern = re.compile(rf"{re.escape(prefix)}-(\d+)", re.IGNORECASE)
        for task_id in self._allocation_reserved_ids():
            match = pattern.fullmatch(task_id)
            if match is not None:
                max_id = max(max_id, int(match.group(1)))
        return format_numbered_id(f"{prefix}-", max_id + 1, current_config.zero_padded_ids)

    def _next_child_task_id(self, parent_task_id: str) -> str:
        max_id = 0
        if (parent_key := numeric_id_key(parent_task_id)) is not None:
            parent_prefix, parent_segments = parent_key
            depth = len(parent_segments)
            for task_id in self._allocation_reserved_ids():
                if (key := numeric_id_key(task_id)) is None:
                    continue
                prefix, segments = key
                if prefix == parent_prefix and len(segments) > depth and segments[:depth] == parent_segments:
                    max_id = max(max_id, segments[depth])
        return format_child_task_id(parent_task_id, max_id + 1, self.project.config.zero_padded_ids)

    def _task_path(self, task_id: str, title: str, *, base_dir: Path | None = None) -> Path:
        task_dir = base_dir if base_dir is not None else self.project.backlog_dir / "tasks"
        task_dir.mkdir(parents=True, exist_ok=True)
        path = task_dir / f"{task_id.lower()} - {_slug_title(title)}.md"
        return self._safe_task_path(path)


def _check_edit_fields(task: TaskRecord, expected: dict[str, object]) -> None:
    """Compare the fields a form edited against the task read under the write lock."""
    metadata = task.parsed.frontmatter
    current: dict[str, object] = {
        "title": task.title,
        "status": task.status,
        "description": task.description,
        "priority": metadata.get("priority"),
        "milestone": metadata.get("milestone"),
        "assignees": _frontmatter_string_list(metadata.get("assignee")),
        "labels": _frontmatter_string_list(metadata.get("labels")),
        "dependencies": parse_dependency_ids(metadata.get("dependencies")),
    }
    for name, value in expected.items():
        if name not in current:
            raise TaskMutationError(f"Unknown ifUnchanged field: {name}")
        if current[name] != value:
            raise TaskMutationError(f"{task.id} {name} changed. Copy your edits and reopen the task.")


def _write_task_source_batch(
    repository: MutableRepository,
    updates: Sequence[_TaskSourceUpdate],
) -> list[str]:
    prepared: list[tuple[_TaskSourceUpdate, Path, Path]] = []
    for update in updates:
        parse_task_markdown(update.updated_source)
        safe_path = repository._safe_task_path(update.path)
        target = safe_path if update.target_path is None else repository._safe_task_path(update.target_path)
        if target != safe_path and target.exists():
            raise TaskMutationError(f"Task path already exists: {target.name}")
        if update.updated_source != update.original_source or target != safe_path:
            # Parsed task sources omit a UTF-8 BOM that a rollback must keep.
            with safe_path.open("r", encoding="utf-8", newline="") as original:
                prepared.append((replace(update, original_source=original.read()), safe_path, target))

    completed: list[tuple[_TaskSourceUpdate, Path, Path]] = []
    removed: set[Path] = set()
    try:
        for update, path, target in prepared:
            _atomic_write_text(target, update.updated_source, base=repository.project.backlog_dir)
            completed.append((update, path, target))
        for _, path, target in prepared:
            if target != path:
                path.unlink(missing_ok=True)
                removed.add(path)
    except Exception:
        for update, path, target in reversed(completed):
            try:
                if path == target or path in removed:
                    _atomic_write_text(path, update.original_source, base=repository.project.backlog_dir)
                # Keep the published copy if restoring the original failed.
                if target != path:
                    target.unlink()
            except Exception as rollback_error:
                logger.warning("Failed to roll back task {} at {}: {}", update.task_id, path, rollback_error)
        repository._invalidate_task_cache()
        raise
    if prepared:
        repository._invalidate_task_cache()
    return [update.task_id for update, _, _ in prepared]


def _load_task(path: Path) -> TaskRecord:
    # utf-8-sig drops a BOM that would otherwise hide the frontmatter, matching
    # how documents, decisions, and milestones read their own markdown.
    with path.open("r", encoding="utf-8-sig", newline="") as task_file:
        parsed = parse_task_markdown(task_file.read())
    return _task_record_from_parsed(path, parsed)


def _task_record_from_parsed(path: Path, parsed: ParsedTaskMarkdown) -> TaskRecord:
    frontmatter = parsed.frontmatter
    task_id = str(frontmatter.get("id") or _id_from_filename(path))
    return TaskRecord(
        id=task_id,
        title=str(frontmatter.get("title") or ""),
        status=str(frontmatter.get("status") or "To Do"),
        path=path,
        parsed=parsed,
    )


def _task_matches_filters(
    task: TaskRecord,
    *,
    task_prefix: str,
    status: str | None,
    assignee: str | Sequence[str] | None,
    labels: str | Sequence[str] | None,
    priority: str | None,
    milestone: str | None,
    parent_task_id: str | None = None,
) -> bool:
    return (
        _matches_text(task.status, status)
        and _matches_frontmatter_values(task, "assignee", assignee)
        and _matches_frontmatter_values(task, "labels", labels)
        and _matches_frontmatter_text(task, "priority", priority)
        and _matches_frontmatter_text(task, "milestone", milestone)
        and _matches_parent_task_id(task, parent_task_id, task_prefix)
    )


def _matches_frontmatter_text(task: TaskRecord, key: str, requested: str | None) -> bool:
    value = task.parsed.frontmatter.get(key)
    return _matches_text(None if value is None else str(value), requested)


def _matches_parent_task_id(task: TaskRecord, requested: str | None, task_prefix: str) -> bool:
    if requested is None:
        return True
    parent = task.parsed.frontmatter.get("parent_task_id")
    return parent is not None and _task_ids_equal(str(parent), requested, task_prefix)


def _matches_text(actual: str | None, requested: str | None) -> bool:
    if requested is None:
        return True
    normalized_requested = requested.strip().casefold()
    if not normalized_requested:
        return True
    return actual is not None and actual.strip().casefold() == normalized_requested


def _matches_frontmatter_values(
    task: TaskRecord,
    key: str,
    requested: str | Sequence[str] | None,
) -> bool:
    requested_values = _normalize_filter_values(requested)
    if not requested_values:
        return True
    actual_values = {
        value.strip().casefold()
        for value in _frontmatter_string_list(task.parsed.frontmatter.get(key))
        if value.strip()
    }
    return all(value.strip().casefold() in actual_values for value in requested_values)


def _matches_modified_file_filters(
    task: TaskRecord,
    requested: str | Sequence[str] | None,
) -> bool:
    requested_values = _normalize_filter_values(requested)
    if not requested_values:
        return True
    modified_files = [
        value.strip().casefold()
        for value in _frontmatter_string_list(task.parsed.frontmatter.get("modified_files"))
        if value.strip()
    ]
    if not modified_files:
        return False
    # ALL-of, matching every other list filter: --modified-files a,b means the
    # task touched both, not either.
    return all(
        any(requested_value.strip().casefold() in modified_file for modified_file in modified_files)
        for requested_value in requested_values
    )


def _normalize_filter_values(values: str | Sequence[str] | None) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        return _normalize_metadata_list([values])
    return _normalize_metadata_list(values)


def _new_task_source(
    *,
    task_id: str,
    title: str,
    status: str,
    description: str,
    plan: str,
    notes: str,
    final_summary: str,
    acceptance_criteria: Sequence[str],
    definition_of_done: Sequence[str],
    dependencies: Sequence[str],
    assignees: Sequence[str],
    labels: Sequence[str],
    priority: str | None,
    milestone: str | None,
    ordinal: int | float | None,
    parent_task_id: str | None,
    references: Sequence[str],
    documentation: Sequence[str],
    modified_files: Sequence[str],
    on_status_change: str | None,
    created_date: str | None = None,
) -> str:
    frontmatter: dict[str, object] = {
        "id": task_id,
        "title": title,
        "status": status,
    }
    if created_date:
        frontmatter["created_date"] = created_date
    if dependencies:
        frontmatter["dependencies"] = list(dependencies)
    if assignees:
        frontmatter["assignee"] = list(assignees)
    if labels:
        frontmatter["labels"] = list(labels)
    if priority:
        frontmatter["priority"] = priority
    if milestone:
        frontmatter["milestone"] = milestone
    if ordinal is not None:
        frontmatter["ordinal"] = ordinal
    if parent_task_id:
        frontmatter["parent_task_id"] = parent_task_id
    if references:
        frontmatter["references"] = list(references)
    if documentation:
        frontmatter["documentation"] = list(documentation)
    if modified_files:
        frontmatter["modified_files"] = list(modified_files)
    if on_status_change:
        frontmatter["onStatusChange"] = on_status_change
    yaml_text = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip()
    return (
        f"---\n{yaml_text}\n---\n\n"
        "## Description\n\n"
        "<!-- SECTION:DESCRIPTION:BEGIN -->\n"
        f"{_normalize_block(description)}\n"
        "<!-- SECTION:DESCRIPTION:END -->\n\n"
        "## Acceptance Criteria\n"
        "<!-- AC:BEGIN -->\n"
        f"{_render_checklist(acceptance_criteria)}"
        "<!-- AC:END -->\n\n"
        f"{_render_optional_section('PLAN', plan)}"
        "## Implementation Notes\n\n"
        "<!-- SECTION:IMPLEMENTATION_NOTES:BEGIN -->\n"
        f"{_normalize_block(notes)}\n"
        "<!-- SECTION:IMPLEMENTATION_NOTES:END -->\n\n"
        "## Final Summary\n\n"
        "<!-- SECTION:FINAL_SUMMARY:BEGIN -->\n"
        f"{_normalize_block(final_summary)}\n"
        "<!-- SECTION:FINAL_SUMMARY:END -->\n\n"
        "## Definition of Done\n"
        "<!-- DOD:BEGIN -->\n"
        f"{_render_checklist(definition_of_done)}"
        "<!-- DOD:END -->\n"
    )


def _atomic_write_text(path: Path, content: str, base: Path | None = None) -> None:
    """Write ``content`` to ``path`` atomically, contained within ``base``.

    ``base`` is optional so the callers in other modules keep working, but it
    should be supplied wherever a trusted anchor exists: falling back to
    ``path.parent`` asks "is this path inside its own parent", which is
    vacuously true and lets a planted directory symlink redirect the write.
    """
    safe_path = _mutation_path(base if base is not None else path.parent, path)
    atomic_replace_text(safe_path, content)


def _mutation_path(base: Path, candidate: Path) -> Path:
    try:
        return assert_path_within_base(base, candidate)
    except PathContainmentError as exc:
        raise TaskMutationError(str(exc)) from exc


def _replace_section(source: str, parsed: ParsedTaskMarkdown, name: str, content: str) -> str:
    section = _find_section(parsed, name)
    new_section = _render_section_markers(name, content, _detect_newline(source))
    if section is not None:
        section_start = _section_offset(source, section)
        if section_start == -1:
            return source.replace(section.raw.rstrip("\r\n"), new_section, 1)
        section_end = _section_replace_end(source, section_start + len(section.raw), _section_lookup_names(name))
        # The replaced span ends with the END line's own newline; put it back, or
        # the blank line before the next heading is eaten.
        replaced = source[section_start:section_end]
        separator = replaced[len(replaced.rstrip("\r\n")) :]
        if not separator and section_end < len(source):
            # END line closed by a non-CR/LF terminator (U+2028, \f, ...) that
            # str.splitlines honours: still keep it apart from the next line.
            separator = _detect_newline(source)
        return f"{source[:section_start]}{new_section}{separator}{source[section_end:]}"
    cleaned = _remove_orphan_section_marker_lines(source, _section_lookup_names(name))
    return _insert_section(cleaned, name, content)


def _replace_or_insert_section(source: str, parsed: ParsedTaskMarkdown, name: str, content: str) -> str:
    if name in parsed.sections:
        return _replace_section(source, parsed, name, content)
    acceptance_span = parsed.checklist_spans.get("AC") if name == "PLAN" else None
    return _insert_section(source, name, content, after=acceptance_span[1] if acceptance_span else None)


def _append_to_structured_section(
    source: str,
    parsed: ParsedTaskMarkdown,
    name: str,
    items: Sequence[str],
) -> str:
    existing_content = _section_content_for_edit(parsed, name)
    appended = "\n".join(_normalize_block(item) for item in items if _normalize_block(item))
    if not appended:
        return source
    content = appended if not existing_content else f"{existing_content}\n{appended}"
    return _replace_or_insert_section(source, parsed, name, content)


def _remove_section(source: str, parsed: ParsedTaskMarkdown, name: str) -> str:
    section = parsed.sections.get(name)
    if section is None:
        return source
    section_start = _section_offset(source, section)
    if section_start == -1:
        return source
    heading = re.escape(_heading_for_section(name))
    adjacent_heading = re.search(rf"(?m)^{heading}[ \t]*\r?\n(?:[ \t]*\r?\n)*\Z", source[:section_start])
    remove_start = adjacent_heading.start() if adjacent_heading else section_start
    return source[:remove_start] + source[section_start + len(section.raw):]


def _section_offset(source: str, section: TaskMarkdownSection) -> int:
    """Locate a parsed section in ``source``, preferring its recorded offset.

    Chained edits shift later offsets, so the recorded position is only trusted
    when the text still matches; otherwise fall back to a content search.
    """
    if section.start >= 0 and source[section.start : section.end] == section.raw:
        return section.start
    return source.find(section.raw)


def _detect_newline(source: str) -> str:
    """Return the newline that dominates ``source``.

    Deliberately not "any CRLF implies CRLF": a single stray CRLF — a hand
    edit, a bad merge, a paste — would then rewrite every new section of an
    otherwise LF file in CRLF, and because the frontmatter writer consults this
    same helper the whole file flips on the next edit. Ties go to CRLF so a
    pure-CRLF file (and a one-line block) still round-trips unchanged.
    """
    crlf_count = source.count("\r\n")
    if crlf_count == 0:
        return "\n"
    bare_lf_count = source.count("\n") - crlf_count
    return "\r\n" if crlf_count >= bare_lf_count else "\n"


def _find_section(parsed: ParsedTaskMarkdown, name: str) -> TaskMarkdownSection | None:
    for section_name in _section_lookup_names(name):
        section = parsed.sections.get(section_name)
        if section is not None:
            return section
    return None


def _section_lookup_names(name: str) -> tuple[str, ...]:
    return _SECTION_NAME_ALIASES.get(name, (name,))


def _section_content_for_edit(parsed: ParsedTaskMarkdown, name: str) -> str:
    section = _find_section(parsed, name)
    if section is None:
        return ""
    return _strip_section_marker_lines(section.content, _section_lookup_names(name)).rstrip()


def _strip_section_marker_lines(content: str, names: Sequence[str]) -> str:
    name_set = set(names)
    return "".join(line for line in content.splitlines(keepends=True) if not _is_section_marker_line(line, name_set))


def _remove_orphan_section_marker_lines(source: str, names: Sequence[str]) -> str:
    name_set = set(names)
    return "".join(line for line in source.splitlines(keepends=True) if not _is_section_marker_line(line, name_set))


def _is_section_marker_line(line: str, names: set[str]) -> bool:
    match = _SECTION_MARKER_LINE_RE.match(line.rstrip("\r\n"))
    return match is not None and match.group("name") in names


def _section_replace_end(source: str, cursor: int, names: Sequence[str]) -> int:
    end_pattern = _section_end_line_pattern(names)
    while cursor < len(source):
        whitespace = re.match(r"(?:[ \t]*(?:\r?\n))*", source[cursor:])
        marker_start = cursor + (0 if whitespace is None else whitespace.end())
        marker_match = end_pattern.match(source, marker_start)
        if marker_match is None:
            return cursor
        cursor = marker_match.end()
    return cursor


def _section_end_line_pattern(names: Sequence[str]) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(name) for name in names)
    return re.compile(rf"<!-- SECTION:(?:{alternatives}):END -->[ \t]*(?:\r?\n|$)")


def _insert_section(source: str, name: str, content: str, *, after: int | None = None) -> str:
    newline = _detect_newline(source)
    block = f"{_heading_for_section(name)}{newline * 2}{_render_section_markers(name, content, newline)}"
    if after is not None:
        return f"{source[:after]}{newline * 2}{block}{source[after:]}"
    if name == "FINAL_SUMMARY":
        return _insert_section_before_heading(source, "## Definition of Done", block)
    return source.rstrip() + f"{newline * 2}{block}{newline}"


def _insert_section_before_heading(source: str, heading: str, block: str) -> str:
    newline = _detect_newline(source)
    heading_start = source.find(f"\n{heading}")
    if heading_start != -1:
        heading_start += 1
    elif source.startswith(heading):
        heading_start = 0
    else:
        return source.rstrip() + f"{newline * 2}{block}{newline}"

    before = source[:heading_start].rstrip()
    after = source[heading_start:].lstrip()
    if before:
        return f"{before}{newline * 2}{block}{newline * 2}{after}"
    return f"{block}{newline * 2}{after}"


def _append_to_section(
    source: str,
    parsed: ParsedTaskMarkdown,
    name: str,
    items: Sequence[str],
) -> str:
    existing_content = _section_content_for_edit(parsed, name)
    appended = "\n".join(_normalize_block(item) for item in items if _normalize_block(item))
    content = appended if not existing_content else f"{existing_content}\n{appended}"
    return _replace_section(source, parsed, name, content)


def _append_checklist_items(
    source: str,
    parsed: ParsedTaskMarkdown,
    marker: str,
    items: Sequence[str],
) -> str:
    normalized_items = [_normalize_block(item) for item in items if _normalize_block(item)]
    if not normalized_items:
        return source
    start, end = _require_checklist_span(parsed, marker)
    raw = source[start:end]
    lines = raw.splitlines(keepends=True)
    newline = _detect_newline(raw)
    prefix = "".join(lines[:-1])
    if prefix and not prefix.endswith(("\n", "\r\n")):
        prefix = f"{prefix}{newline}"
    existing = parsed.checklists.get(marker, [])
    numbers = (int(item.item_id) for item in existing if item.item_id and item.item_id.isdecimal())
    start_index = max(len(existing), max(numbers, default=0)) + 1
    appended = "".join(
        f"- [ ] #{index} {item}{newline}"
        for index, item in enumerate(normalized_items, start=start_index)
    )
    return f"{source[:start]}{prefix}{appended}{lines[-1]}{source[end:]}"


def _replace_checklist_items(
    source: str,
    parsed: ParsedTaskMarkdown,
    marker: str,
    items: Sequence[str],
) -> str:
    normalized_items = [_normalize_block(item) for item in items if _normalize_block(item)]
    start, end = _require_checklist_span(parsed, marker)
    raw = source[start:end]
    lines = raw.splitlines(keepends=True)
    newline = _detect_newline(raw)
    rendered_items = _render_checklist(normalized_items)
    if newline == "\r\n":
        rendered_items = rendered_items.replace("\n", "\r\n")
    return f"{source[:start]}{lines[0]}{rendered_items}{lines[-1]}{source[end:]}"


def _remove_checklist_indexes(
    source: str,
    parsed: ParsedTaskMarkdown,
    marker: str,
    indexes: Sequence[int],
) -> str:
    _reject_checklist_indexes(marker, indexes, len(parsed.checklists.get(marker, [])))
    remove_indexes = set(indexes)
    start, end = _require_checklist_span(parsed, marker)
    lines = source[start:end].splitlines(keepends=True)
    item_number = 0
    rendered: list[str] = []
    for line in lines:
        raw_line = line.rstrip("\r\n")
        if _CHECKLIST_LINE_RE.match(raw_line):
            item_number += 1
            if item_number in remove_indexes:
                continue
        rendered.append(line)
    return source[:start] + "".join(rendered) + source[end:]


def _set_checklist_indexes(
    source: str,
    parsed: ParsedTaskMarkdown,
    marker: str,
    indexes: Sequence[int],
    *,
    checked: bool,
) -> str:
    items = parsed.checklists.get(marker, [])
    _reject_checklist_indexes(marker, indexes, len(items))
    start, end = _require_checklist_span(parsed, marker)
    lines = source[start:end].splitlines(keepends=True)
    item_number = 0
    rendered: list[str] = []
    for line in lines:
        raw_line = line.rstrip("\r\n")
        if _CHECKLIST_LINE_RE.match(raw_line):
            item_number += 1
            if item_number in indexes:
                line = _set_checklist_line(line, checked=checked)
        rendered.append(line)
    return source[:start] + "".join(rendered) + source[end:]


def _reject_checklist_indexes(marker: str, indexes: Sequence[int], item_count: int) -> None:
    for index in indexes:
        if index < 1 or index > item_count:
            raise TaskMutationError(f"{marker} checklist index {index} is out of range")


def _replace_frontmatter_values(
    source: str,
    parsed: ParsedTaskMarkdown,
    updates: dict[str, object],
) -> str:
    frontmatter = dict(parsed.frontmatter)
    for key, value in updates.items():
        if value is None:
            frontmatter.pop(key, None)
        else:
            frontmatter[key] = value
    newline = _detect_newline(source)
    yaml_text = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip()
    yaml_text = yaml_text.replace("\n", newline)
    body = parsed.body
    return f"---{newline}{yaml_text}{newline}---{newline}{body}"


def _require_checklist_span(parsed: ParsedTaskMarkdown, marker: str) -> tuple[int, int]:
    span = parsed.checklist_spans.get(marker)
    if span is None:
        raise TaskMutationError(f"Missing {marker} checklist section")
    return span


def _set_checklist_line(line: str, *, checked: bool) -> str:
    raw_line = line.rstrip("\r\n")
    newline = line[len(raw_line):]
    match = _CHECKLIST_LINE_RE.match(raw_line)
    if match is None:
        return line
    mark = "x" if checked else " "
    return f"{match.group('prefix')}{mark}{match.group('suffix')}{newline}"


def _render_checklist(items: Sequence[str]) -> str:
    for item in items:
        _reject_reserved_markers(item)
    return "".join(f"- [ ] #{index} {item}\n" for index, item in enumerate(items, start=1))


def _render_optional_section(name: str, content: str) -> str:
    normalized = _normalize_block(content)
    if not normalized:
        return ""
    return f"{_heading_for_section(name)}\n\n{_render_section_markers(name, normalized)}\n\n"


def _render_section_markers(name: str, content: str, newline: str = "\n") -> str:
    # Normalize in both directions. Passing LF-target content through untouched
    # let CRLF supplied by a caller land inside an LF file, and the frontmatter
    # writer then read that as "this file is CRLF" and convert the whole file.
    body = content.replace("\r\n", "\n").replace("\r", "\n")
    if newline != "\n":
        body = body.replace("\n", newline)
    return (
        f"<!-- SECTION:{name}:BEGIN -->{newline}"
        f"{body}{newline}"
        f"<!-- SECTION:{name}:END -->"
    )


def _definition_of_done_for_create(
    *,
    explicit: Sequence[str] | None,
    additions: Sequence[str] | None,
    defaults: Sequence[str] | None,
    disable_defaults: bool,
) -> list[str]:
    if explicit is not None:
        return list(explicit)
    inherited = [] if disable_defaults else list(defaults or ())
    inherited.extend(additions or ())
    return inherited


_RESERVED_MARKER_RE = re.compile(
    r"<!--\s*(?:SECTION:[A-Za-z0-9_ -]+|AC|DOD|RUN_HISTORY(?:_ENTRY)?):(?:BEGIN|END)\s*-->"
)


def _reject_reserved_markers(content: str) -> None:
    match = _RESERVED_MARKER_RE.search(content)
    if match is not None:
        raise TaskMutationError(
            f"Content may not contain reserved section markers: {match.group(0)!r}"
        )


def _normalize_block(content: str) -> str:
    normalized = content.strip()
    _reject_reserved_markers(normalized)
    return normalized


def _normalize_task_id(task_id: str, task_prefix: str = "task") -> str:
    candidate = task_id.strip()
    if re.fullmatch(r"\d+(?:\.\d+)*", candidate):
        candidate = f"{task_prefix.upper()}-{candidate}"
    normalized = candidate.upper()
    if _TASK_ID_RE.fullmatch(normalized) is None:
        raise TaskMutationError(f"Invalid task id: {task_id}")
    return normalized


def _current_task_timestamp(include_datetime: bool = True) -> str:
    timestamp_format = "%Y-%m-%d %H:%M" if include_datetime else "%Y-%m-%d"
    return datetime.now(timezone.utc).strftime(timestamp_format)


def _normalize_dependency_ids(dependencies: Sequence[str] | None, task_prefix: str = "task") -> list[str]:
    return [_normalize_dependency_id(item, task_prefix) for item in parse_dependency_ids(dependencies)]


def _normalize_metadata_list(values: Sequence[str] | None) -> list[str]:
    normalized: list[str] = []
    for raw_value in values or ():
        for value in str(raw_value).split(","):
            trimmed = value.strip()
            if trimmed:
                normalized.append(trimmed)
    return normalized


def _metadata_update(
    frontmatter: dict[str, object],
    key: str,
    *,
    replace: Sequence[str] | None,
    add: Sequence[str] | None,
    remove: Sequence[str] | None,
) -> list[str] | None:
    if replace is not None:
        return _normalize_metadata_list(replace)
    if add is None and remove is None:
        return None
    values = _frontmatter_string_list(frontmatter.get(key))
    remove_values = set(_normalize_metadata_list(remove))
    if remove_values:
        values = [value for value in values if value not in remove_values]
    for value in _normalize_metadata_list(add):
        if value not in values:
            values.append(value)
    return values


def _frontmatter_string_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def _normalize_optional_string(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def normalize_ordinal_value(value: int | float | str | None) -> int | float | None:
    """Return a YAML-safe non-negative ordinal value or reject invalid input."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise TaskMutationError(f"Invalid ordinal: {value}. Must be a non-negative number.")
    if isinstance(value, int):
        number: int | float = value
    elif isinstance(value, float):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise TaskMutationError(f"Invalid ordinal: {value}. Must be a non-negative number.")
        try:
            number = int(text) if re.fullmatch(r"\d+", text) else float(text)
        except ValueError as exc:
            raise TaskMutationError(f"Invalid ordinal: {value}. Must be a non-negative number.") from exc
    else:
        raise TaskMutationError(f"Invalid ordinal: {value}. Must be a non-negative number.")
    if (isinstance(number, float) and not isfinite(number)) or number < 0:
        raise TaskMutationError(f"Invalid ordinal: {value}. Must be a non-negative number.")
    return number


def _normalize_dependency_id(task_id: str, task_prefix: str = "task") -> str:
    candidate = task_id.strip()
    if re.fullmatch(r"\d+(?:\.\d+)*", candidate):
        candidate = f"{task_prefix.upper()}-{candidate}"
    return _normalize_task_id(candidate, task_prefix)


def _normalize_parent_task_id(
    parent_task_id: str | None,
    tasks: Sequence[TaskRecord],
    task_prefix: str = "task",
) -> str | None:
    if parent_task_id is None:
        return None
    normalized = _normalize_dependency_id(parent_task_id, task_prefix)
    for task in tasks:
        if task.id.strip().casefold() == normalized.casefold():
            return normalized
    for task in tasks:
        if _task_ids_equal(task.id, normalized, task_prefix):
            # Only the zero-padding differs. Record the id the parent file
            # actually carries so the generated child id and every later lookup
            # line up with it instead of with the caller's spelling.
            return task.id
    raise TaskMutationError(f"Parent task not found: {normalized}")


def _task_ids_equal(left: str, right: str, task_prefix: str = "task") -> bool:
    """True when two task ids denote the same task, ignoring case and zero-padding.

    ``get_task`` resolves ``TASK-7`` to an on-disk ``TASK-007``, so every other
    reference check has to agree — otherwise a dependency or parent that the
    repository can resolve is reported as missing.
    """
    try:
        return ids_equivalent(
            _normalize_dependency_id(left, task_prefix),
            _normalize_dependency_id(right, task_prefix),
        )
    except TaskMutationError:
        return ids_equivalent(left, right)


def _reject_circular_dependencies(
    task_id: str,
    dependencies: Sequence[str],
    tasks: Sequence[TaskRecord],
) -> None:
    graph: dict[str, list[str]] = {}
    for task in tasks:
        existing = parse_dependency_ids(task.parsed.frontmatter.get("dependencies"))
        graph[reference_key(task.id)] = [reference_key(dep) for dep in existing]
    root = reference_key(task_id)
    graph[root] = [reference_key(dependency) for dependency in dependencies]
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(current: str) -> bool:
        if current in visiting:
            return True
        if current in visited:
            return False
        visiting.add(current)
        for dependency in graph.get(current, []):
            if visit(dependency):
                return True
        visiting.remove(current)
        visited.add(current)
        return False

    if visit(root):
        raise TaskMutationError(f"Circular dependency detected for {task_id}")


def _reject_missing_dependencies(dependencies: Sequence[str], tasks: Sequence[TaskRecord]) -> None:
    existing_ids = {reference_key(task.id) for task in tasks}
    for dependency in dependencies:
        if reference_key(dependency) not in existing_ids:
            raise TaskMutationError(f"Dependency not found: {dependency}")


def _normalize_on_status_change_create(value: str | bool | None) -> str | None:
    normalized = _normalize_on_status_change_value(value)
    if normalized is _NO_STATUS_CALLBACK_UPDATE:
        return None
    return normalized


def _normalize_on_status_change_update(value: str | bool | None) -> str | None | object:
    if value is None:
        return _NO_STATUS_CALLBACK_UPDATE
    return _normalize_on_status_change_value(value)


def _normalize_on_status_change_value(value: str | bool | None) -> str | None | object:
    if value is None:
        return _NO_STATUS_CALLBACK_UPDATE
    if isinstance(value, bool):
        if value:
            raise TaskMutationError("onStatusChange must be a command string, not true")
        return None
    normalized = str(value).strip()
    if normalized.casefold() in {"", "false", "0", "no", "disabled", "(disabled)"}:
        return None
    return normalized


def _task_status_callback_command(task: TaskRecord, config: BacklogConfig) -> str | None:
    raw = task.parsed.frontmatter.get("onStatusChange")
    if raw is None:
        raw = task.parsed.frontmatter.get("on_status_change")
    if raw is not None:
        try:
            normalized = _normalize_on_status_change_value(raw if isinstance(raw, bool) else str(raw))
        except TaskMutationError as exc:
            # A malformed value — `onStatusChange: true` is the one that reaches
            # here — is a defect in the task file, not a reason to abort the
            # status transition that triggered this lookup. Normalization runs
            # ahead of the gate so a per-task `false` is honoured, so it must not
            # be able to raise past it: warn, name the task, and fall back to the
            # reviewed config command exactly as if the key were absent.
            logger.warning("Ignoring malformed onStatusChange in {} frontmatter: {}", task.id, exc)
            return config.on_status_change
        if normalized is _NO_STATUS_CALLBACK_UPDATE or normalized is None:
            # An explicit per-task opt-out carries no executable content, so it is
            # always honoured — gating it would run the config command the task
            # deliberately disabled.
            return None
        if not config.task_frontmatter_status_callbacks:
            # A command from the task file, which travels in from clones, branches,
            # and pull requests. Running it would let a status change (including a
            # board drag-and-drop) execute attacker-authored shell.
            logger.warning(
                "Ignoring onStatusChange in {} frontmatter: set taskFrontmatterStatusCallbacks "
                "to true in config to allow task files to run commands",
                task.id,
            )
            return config.on_status_change
        return normalized
    return config.on_status_change


def _run_status_change_callback(
    project: BacklogProject,
    task: TaskRecord,
    old_status: str,
    new_status: str,
    *,
    caller_supplied_callback: bool = False,
    caller_supplied_command: str | None = None,
) -> None:
    if caller_supplied_callback:
        # The caller's own value wins outright — including ``None``, which means
        # "disable". Re-reading frontmatter here is what let a planted alias key
        # execute on a call that was switching the hook off.
        command = caller_supplied_command
    else:
        command = _task_status_callback_command(task, load_config(project.config_path))
    if not command:
        return
    try:
        execute_status_callback(
            command=command,
            task_id=task.id,
            old_status=old_status,
            new_status=new_status,
            task_title=task.title,
            cwd=project.root,
        )
    except Exception:
        # Upstream treats status callbacks as best-effort automation.
        return


_DONE_STATUS_KEYS = {"done", "complete", "completed"}


def _is_done_status(status: str) -> bool:
    # Match the whole normalized status, not a substring: "Not Done", "Undone"
    # and "Incomplete" must not count as done.
    normalized_status = "".join(character for character in status.casefold() if character.isalnum())
    return normalized_status in _DONE_STATUS_KEYS


def _slug_title(title: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9.-]+", "-", title.strip()).strip("-")
    return slug or "Task"


def _heading_for_section(name: str) -> str:
    headings = {
        "DESCRIPTION": "## Description",
        "PLAN": "## Implementation Plan",
        "IMPLEMENTATION_NOTES": "## Implementation Notes",
        "FINAL_SUMMARY": "## Final Summary",
    }
    return headings.get(name, f"## {name.title().replace('_', ' ')}")


def _id_from_filename(path: Path) -> str:
    stem = path.stem
    if " - " in stem:
        return stem.split(" - ", 1)[0].upper()
    return stem.upper()


def _search_text(task: TaskRecord) -> SearchText:
    return task.search_text


def _statuses_from_tasks(tasks: Iterable[TaskRecord]) -> list[str]:
    statuses: list[str] = []
    for task in tasks:
        if task.status not in statuses:
            statuses.append(task.status)
    return statuses


def _priority_order_key(task: TaskRecord, priorities: Sequence[str]) -> tuple[int, tuple[object, ...]]:
    raw = task.parsed.frontmatter.get("priority")
    priority = str(raw).strip().casefold() if raw is not None else ""
    order = {value.strip().casefold(): index for index, value in enumerate(priorities)}
    return order.get(priority, len(order)), _task_sort_key(task.id)


def _created_datetime(task: TaskRecord) -> datetime | None:
    raw = task.parsed.frontmatter.get("created_date")
    if isinstance(raw, datetime):
        value = raw
    elif isinstance(raw, date):
        value = datetime.combine(raw, datetime.min.time())
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            value = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    try:
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def _task_sort_key(task_id: str) -> tuple[str, tuple[tuple[int, int | str], ...]]:
    prefix, _, suffix = task_id.partition("-")
    return prefix, tuple(_sort_segment(segment) for segment in suffix.replace(".", "-").split("-"))


def _task_record_sort_key(
    task: TaskRecord,
) -> tuple[int, int | float, tuple[str, tuple[tuple[int, int | str], ...]], str]:
    ordinal = _task_ordinal(task)
    if ordinal is None:
        return 1, 0.0, _task_sort_key(task.id), task.title
    return 0, ordinal, _task_sort_key(task.id), task.title


def _task_ordinal(task: TaskRecord) -> int | float | None:
    try:
        return normalize_ordinal_value(task.parsed.frontmatter.get("ordinal"))
    except TaskMutationError:
        return None


def _next_task_ordinal(ordinal: int | float) -> int | float:
    candidate = ordinal + 1000
    if candidate > ordinal and (isinstance(candidate, int) or isfinite(candidate)):
        return candidate
    return int(ordinal) + 1000


def _sort_segment(segment: str) -> tuple[int, int | str]:
    if segment.isdigit():
        return 0, int(segment)
    return 1, segment
