"""One Todoist task per scan, in the owner's project, due the day of the scan.

The token is read from OUTSIDE the repository: ``~/.aristos/todoist_token.txt`` (or the file
named by ``ARISTOS_TODOIST_TOKEN_FILE``), else the ``TODOIST_API_TOKEN`` environment variable.
The repo's ``.env`` is deliberately not read here. A delivery failure never fails the scan: the
report file is the record.
"""
from __future__ import annotations

import os
import uuid
from datetime import date
from pathlib import Path
from typing import Optional

from ..todoist_client import RestTodoist, TodoistUnavailable

TOKEN_FILE_ENV = "ARISTOS_TODOIST_TOKEN_FILE"
TITLE = "Weekly bargain scan – {day}"


def token_file() -> Path:
    override = os.environ.get(TOKEN_FILE_ENV, "").strip()
    return Path(override) if override else Path.home() / ".aristos" / "todoist_token.txt"


def read_token() -> str:
    path = token_file()
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    return os.environ.get("TODOIST_API_TOKEN", "").strip()


def task_title(day: date, *, state: str = "") -> str:
    """``state`` is "", "STOPPED" or "FAILED"; a problem is the first word the owner reads."""
    base = TITLE.format(day=day.isoformat())
    return f"{state} – {base}" if state else base


def task_description(*, headline: str, counts: str, report_path: str, problem: str = "") -> str:
    parts = []
    if problem:
        parts.append(problem)
    if headline:
        parts.append(f"**{headline}**")
    if counts:
        parts.append(counts)
    if report_path:
        parts.append(f"Report: {report_path}")
    return "\n\n".join(parts)


def deliver(*, day: date, project: str, title: str, description: str,
            client: Optional[RestTodoist] = None) -> str:
    """Create the day's task, or update it if a task for this day already exists (a rerun must
    not post twice). Returns a sentence saying what happened; never raises."""
    try:
        token = read_token()
        if client is None:
            if not token:
                return (f"Todoist: NOT sent – no token found in {token_file()} "
                        f"(or the TODOIST_API_TOKEN environment variable)")
            client = RestTodoist(token)
        project_id = client.find_project(project)
        if project_id is None:
            return f"Todoist: NOT sent – no project called '{project}' was found"
        marker = TITLE.format(day=day.isoformat())
        for task in client._tasks(project_id):
            if isinstance(task, dict) and marker in str(task.get("content", "")):
                client._call(f"tasks/{task['id']}", payload={
                    "content": title, "description": description, "due_date": day.isoformat()})
                return f"Todoist: task updated in '{project}'"
        request_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"bargain-scan|{project_id}|{title}"))
        client._call("tasks", payload={"content": title, "description": description,
                                       "project_id": project_id, "due_date": day.isoformat()},
                     request_id=request_id)
        return f"Todoist: task created in '{project}'"
    except TodoistUnavailable as error:
        return f"Todoist: NOT sent – {error}"
    except Exception as error:                  # noqa: BLE001 - delivery is a convenience
        return f"Todoist: NOT sent – {type(error).__name__}: {str(error)[:150]}"
