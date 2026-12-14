from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Sequence

from backlog_py.core.ids import parse_dependency_ids, reference_key
from backlog_py.core.repository import ReadOnlyRepository, TaskRecord
from backlog_py.orchestration.history import parse_run_history
from backlog_py.orchestration.models import (
    OrchestrationPolicy,
    OrchestrationQueueItem,
    OrchestrationQueueReport,
    OrchestrationSummary,
    ValidationIssue,
    parse_orchestration,
    validate_orchestration,
)


def list_eligible_tasks(
    repository: ReadOnlyRepository,
    policy: OrchestrationPolicy | None = None,
    now: datetime | None = None,
) -> list[TaskRecord]:
    active_policy = policy or OrchestrationPolicy.default()
    current_time = _coerce_now(now)
    tasks = repository.list_tasks()
    complete_keys = _complete_task_keys(tasks, repository.list_completed_tasks(), active_policy)
    return [
        task
        for task in tasks
        if active_policy.is_claimable(status_key := effective_status_key(task))
        and not is_terminal_status(task, status_key, active_policy)
        and not validate_orchestration(task, active_policy)
        and not _has_active_lease(task, current_time)
        and not _incomplete_dependency_ids(
            parse_dependency_ids(task.parsed.frontmatter.get("dependencies")), complete_keys
        )
    ]


def list_active_claims(
    repository: ReadOnlyRepository,
    now: datetime | None = None,
) -> list[TaskRecord]:
    current_time = _coerce_now(now)
    return [task for task in repository.list_tasks() if _has_active_lease(task, current_time)]


def list_stale_leases(
    repository: ReadOnlyRepository,
    now: datetime | None = None,
) -> list[TaskRecord]:
    current_time = _coerce_now(now)
    return [task for task in repository.list_tasks() if _has_stale_lease(task, current_time)]


def summarize_orchestration(
    repository: ReadOnlyRepository,
    policy: OrchestrationPolicy | None = None,
    now: datetime | None = None,
) -> OrchestrationSummary:
    active_policy = policy or OrchestrationPolicy.default()
    current_time = _coerce_now(now)
    tasks = repository.list_tasks()
    by_status = Counter(effective_status_key(task) for task in tasks)
    validation_issue_count = sum(len(validate_orchestration(task, active_policy)) for task in tasks)
    return OrchestrationSummary(
        by_status=dict(sorted(by_status.items())),
        eligible_count=len(list_eligible_tasks(repository, active_policy, current_time)),
        active_claim_count=len(list_active_claims(repository, current_time)),
        stale_lease_count=len(list_stale_leases(repository, current_time)),
        validation_issue_count=validation_issue_count,
    )


def queue_report(
    repository: ReadOnlyRepository,
    policy: OrchestrationPolicy | None = None,
    now: datetime | None = None,
    *,
    include_completed: bool = False,
) -> OrchestrationQueueReport:
    active_policy = policy or OrchestrationPolicy.default()
    current_time = _coerce_now(now)
    tasks = repository.list_tasks()
    completed_tasks = repository.list_completed_tasks()
    complete_keys = _complete_task_keys(tasks, completed_tasks, active_policy)
    completed_paths = set()
    if include_completed:
        tasks.extend(completed_tasks)
        completed_paths = {task.path for task in completed_tasks}
    items = [
        _categorize_task(
            task,
            policy=active_policy,
            complete_keys=complete_keys,
            now=current_time,
            run_history_issues=_run_history_validation_issues(task),
            project_root=repository.project.root,
            in_completed_bucket=task.path in completed_paths,
        )
        for task in tasks
    ]
    items.sort(key=lambda item: (_natural_task_key(item.task_id), item.path))
    counts = Counter(item.category for item in items)
    return OrchestrationQueueReport(items=items, by_category=dict(sorted(counts.items())))


def categorize_task(
    task: TaskRecord,
    *,
    policy: OrchestrationPolicy,
    complete_task_ids: set[str],
    now: datetime,
    run_history_issues: Sequence[ValidationIssue],
    project_root: object | None = None,
) -> OrchestrationQueueItem:
    return _categorize_task(
        task,
        policy=policy,
        complete_keys={reference_key(task_id) for task_id in complete_task_ids},
        now=now,
        run_history_issues=run_history_issues,
        project_root=project_root,
        in_completed_bucket=task.path.parent.name == "completed",
    )


def _categorize_task(
    task: TaskRecord,
    *,
    policy: OrchestrationPolicy,
    complete_keys: set[str],
    now: datetime,
    run_history_issues: Sequence[ValidationIssue],
    project_root: object | None,
    in_completed_bucket: bool,
) -> OrchestrationQueueItem:
    status_key = effective_status_key(task)
    orchestration = parse_orchestration(task)
    version = orchestration.version if orchestration is not None and orchestration.version is not None else 0
    validation_issues = [
        *validate_orchestration(task, policy),
        *run_history_issues,
    ]
    dependency_ids = parse_dependency_ids(task.parsed.frontmatter.get("dependencies"))
    lease_owner = orchestration.lease_owner if orchestration is not None else None
    lease_expires_at = orchestration.lease_expires_at if orchestration is not None else None

    if validation_issues:
        category = "invalid"
    elif in_completed_bucket or is_terminal_status(task, status_key, policy):
        category = "terminal"
    elif _has_active_lease(task, now):
        category = "claimed"
    elif _has_stale_lease(task, now):
        category = "stale_claim"
    elif policy.is_claimable(status_key) and _incomplete_dependency_ids(dependency_ids, complete_keys):
        category = "blocked_by_dependencies"
    elif policy.is_claimable(status_key):
        category = "eligible"
    else:
        category = "in_workflow"

    return OrchestrationQueueItem(
        task_id=task.id,
        path=_display_path(task, project_root),
        title=task.title,
        version=version,
        effective_status=status_key,
        category=category,
        validation_issues=validation_issues,
        dependency_ids=dependency_ids,
        lease_owner=lease_owner,
        lease_expires_at=lease_expires_at,
        run_history_issues=list(run_history_issues),
    )


def effective_status_key(task: TaskRecord) -> str:
    orchestration = parse_orchestration(task)
    if orchestration is not None and orchestration.status_key:
        return _normalize_key(orchestration.status_key)
    return _normalize_key(task.status)


def _display_path(task: TaskRecord, project_root: object | None) -> str:
    if project_root is not None:
        try:
            return task.path.relative_to(project_root).as_posix()
        except ValueError:
            pass
    return task.path.as_posix()


def _complete_task_keys(
    tasks: Sequence[TaskRecord],
    completed_tasks: Sequence[TaskRecord],
    policy: OrchestrationPolicy,
) -> set[str]:
    keys = {reference_key(task.id) for task in completed_tasks}
    keys.update(
        reference_key(task.id)
        for task in tasks
        if is_terminal_status(task, effective_status_key(task), policy)
    )
    return keys


def _run_history_validation_issues(task: TaskRecord) -> list[ValidationIssue]:
    result = parse_run_history(task.raw_source)
    return [
        ValidationIssue(
            code=issue.code,
            message=issue.message,
            path=issue.location or "run_history",
        )
        for issue in result.issues
    ]


def incomplete_dependencies(
    task: TaskRecord, repository: ReadOnlyRepository, policy: OrchestrationPolicy
) -> list[str]:
    """Resolve prerequisites for a single claim using the queue's completion rules."""
    dependencies = parse_dependency_ids(task.parsed.frontmatter.get("dependencies"))
    if not dependencies:
        return []
    complete_keys = _complete_task_keys(repository.list_tasks(), repository.list_completed_tasks(), policy)
    return _incomplete_dependency_ids(dependencies, complete_keys)


def _incomplete_dependency_ids(dependencies: Sequence[str], complete_keys: set[str]) -> list[str]:
    return [dependency for dependency in dependencies if reference_key(dependency) not in complete_keys]


def _has_active_lease(task: TaskRecord, now: datetime) -> bool:
    orchestration = parse_orchestration(task)
    if orchestration is None or not orchestration.lease_owner:
        return False
    expires_at = _parse_datetime(orchestration.lease_expires_at)
    return expires_at is not None and expires_at > now


def _has_stale_lease(task: TaskRecord, now: datetime) -> bool:
    orchestration = parse_orchestration(task)
    if orchestration is None or not orchestration.lease_owner:
        return False
    expires_at = _parse_datetime(orchestration.lease_expires_at)
    return expires_at is not None and expires_at <= now


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _coerce_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


_COMPLETE_STATUS_KEYS = {"done", "complete", "completed"}


def is_terminal_status(task: TaskRecord, status_key: str, policy: OrchestrationPolicy) -> bool:
    return policy.is_terminal(status_key) or _is_complete_status(task.status)


def _is_complete_status(status: str) -> bool:
    # Match the whole normalized status, not a substring: "Incomplete" and
    # "Abandoned" must not be read as complete.
    return _normalize_key(status) in _COMPLETE_STATUS_KEYS


def _normalize_key(value: str) -> str:
    return "".join(character for character in value.strip().casefold() if character.isalnum())


def _natural_task_key(task_id: str) -> tuple[str, tuple[int | str, ...]]:
    prefix, _, suffix = task_id.partition("-")
    if suffix and all(part.isdigit() for part in suffix.split(".")):
        return (prefix.casefold(), tuple(int(part) for part in suffix.split(".")))
    return (task_id.casefold(), (task_id,))
