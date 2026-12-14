from __future__ import annotations

import json
import unicodedata
from collections.abc import Callable, Mapping, Sequence

from backlog_py.core.models import BacklogConfig
from backlog_py.core.repository import TaskRecord


class StatusSettingsConflict(ValueError):
    """A settings change would remove a default or an in-use status."""


def status_key(status: str) -> str:
    return unicodedata.normalize("NFC", status).casefold()


def validate_status_settings(
    current: BacklogConfig,
    updates: Mapping[str, str],
    local_tasks: Callable[[], Sequence[TaskRecord]],
) -> dict[str, str]:
    """Validate a settings edit against the current config and local active tasks."""
    if "statuses" not in updates and "defaultStatus" not in updates:
        return dict(updates)

    validated = dict(updates)
    default = updates.get("defaultStatus", current.default_status)
    if "statuses" in updates:
        statuses = json.loads(updates["statuses"])
        if not isinstance(statuses, list) or not all(isinstance(status, str) for status in statuses):
            raise ValueError("Statuses must be a list of strings")
        status_by_key: dict[str, str] = {}
        for status in statuses:
            key = status_key(status)
            if key in status_by_key:
                raise ValueError("Statuses must be case-insensitively unique")
            status_by_key[key] = status

        canonical_default = status_by_key.get(status_key(default))
        if canonical_default is None:
            raise StatusSettingsConflict(f'Default status "{default}" must be included in statuses')
        if "defaultStatus" in updates or canonical_default != current.default_status:
            validated["defaultStatus"] = canonical_default

        tasks = local_tasks()
        prior_statuses = current.statuses or [*(task.status for task in tasks), current.default_status]
        prior_status_keys = {status_key(status) for status in prior_statuses}
        for task in tasks:
            task_status_key = status_key(task.status)
            if task_status_key in prior_status_keys and task_status_key not in status_by_key:
                raise StatusSettingsConflict(f'Status "{task.status}" is still used by active task {task.id}')
        return validated

    configured_by_key: dict[str, str] = {}
    for status in current.statuses or []:
        configured_by_key.setdefault(status_key(status), status)
    if configured_by_key:
        canonical_default = configured_by_key.get(status_key(default))
        if canonical_default is None:
            raise StatusSettingsConflict(f'Default status "{default}" must be included in statuses')
        validated["defaultStatus"] = canonical_default
    return validated
