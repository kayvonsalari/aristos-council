"""One Todoist task per scan, in the owner's project, due the day of the scan, with the PDF
report attached.

The token is read from OUTSIDE the repository: ``~/.aristos/todoist_token.txt`` (or the file
named by ``ARISTOS_TODOIST_TOKEN_FILE``), else the ``TODOIST_API_TOKEN`` environment variable.
The repo's ``.env`` is deliberately not read here. A delivery failure never fails the scan: the
report file is the record.

The task's description holds only the one bold sentence and the counts. Everything else is in
the PDF, which is uploaded and attached as a comment (Todoist attaches files to comments, one per
comment; 5 MB a file on the Free plan, checked against the owner's account on 2026-11-30). A
rerun on the same day updates the task and replaces the PDF instead of adding a second one.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date
from pathlib import Path
from typing import Optional

from ..todoist_client import BASE_URL, RestTodoist, TodoistUnavailable

TOKEN_FILE_ENV = "ARISTOS_TODOIST_TOKEN_FILE"
TITLE = "Weekly bargain scan – {day}"
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
PDF_COMMENT = "Full report (PDF)"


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


def task_description(*, headline: str, counts: str, problem: str = "") -> str:
    """The reason for a FAILED or STOPPED run in one line, the one bold sentence, the counts."""
    parts = []
    if problem:
        parts.append(" ".join(problem.split()))
    if headline:
        parts.append(f"**{headline}**")
    if counts:
        parts.append(counts)
    return "\n\n".join(parts)


class TodoistFiles:
    """The three calls an attachment needs that ``RestTodoist`` (JSON GET/POST only) lacks."""

    def __init__(self, token: str, *, timeout: float = 60.0) -> None:
        self._token, self.timeout = token, timeout

    def _send(self, method: str, path: str, *, data: Optional[bytes] = None, content_type: str = "",
              params: Optional[dict] = None):
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        headers = {"Authorization": f"Bearer {self._token}"}
        if content_type:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(f"{BASE_URL}/{path}{query}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as reply:
                text = reply.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            raise TodoistUnavailable(f"Todoist refused {method} /{path}: HTTP {error.code}") from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise TodoistUnavailable(f"Todoist unreachable: {error}") from error
        return json.loads(text) if text.strip() else {}

    def upload(self, path: Path) -> dict:
        boundary = uuid.uuid4().hex
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file_name\"\r\n\r\n{path.name}\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{path.name}\"\r\n"
                f"Content-Type: application/pdf\r\n\r\n").encode("utf-8") + path.read_bytes() + (
                f"\r\n--{boundary}--\r\n").encode("utf-8")
        return self._send("POST", "uploads", data=body,
                          content_type=f"multipart/form-data; boundary={boundary}")

    def comments(self, task_id: str) -> list:
        page = self._send("GET", "comments", params={"task_id": task_id, "limit": 200})
        rows = page.get("results") if isinstance(page, dict) else page
        return rows if isinstance(rows, list) else []

    def add_comment(self, task_id: str, content: str, attachment: dict) -> dict:
        payload = {"task_id": task_id, "content": content, "attachment": attachment}
        return self._send("POST", "comments", data=json.dumps(payload).encode("utf-8"),
                          content_type="application/json")

    def delete_comment(self, comment_id: str) -> None:
        self._send("DELETE", f"comments/{comment_id}")


def attach(files, task_id: str, pdf: Path) -> None:
    """Attach ``pdf`` to the task, first removing the PDF comment of an earlier run that day."""
    if pdf.stat().st_size > MAX_ATTACHMENT_BYTES:
        raise TodoistUnavailable(f"the PDF is {pdf.stat().st_size / 1e6:.1f} MB, above Todoist's 5 MB limit")
    for comment in files.comments(task_id):
        held = (comment.get("file_attachment") or comment.get("attachment") or {}) if isinstance(comment, dict) else {}
        if str(comment.get("content", "")).startswith(PDF_COMMENT) or held.get("file_name") == pdf.name:
            files.delete_comment(str(comment["id"]))
    uploaded = files.upload(pdf)
    if not uploaded.get("file_url"):
        raise TodoistUnavailable("Todoist accepted the upload but returned no file link")
    files.add_comment(task_id, PDF_COMMENT, {
        "file_url": uploaded["file_url"], "file_name": uploaded.get("file_name") or pdf.name,
        "file_type": uploaded.get("file_type") or "application/pdf",
        "resource_type": uploaded.get("resource_type") or "file"})


def deliver(*, day: date, project: str, title: str, description: str, pdf: Optional[Path] = None,
            client: Optional[RestTodoist] = None, files=None) -> str:
    """Create the day's task, or update it if a task for this day already exists (a rerun must
    not post twice), and attach ``pdf`` when one is given. Returns a sentence saying what
    happened; never raises."""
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
        payload = {"content": title, "description": description, "due_date": day.isoformat()}
        task_id, said = None, ""
        for task in client._tasks(project_id):
            if isinstance(task, dict) and marker in str(task.get("content", "")):
                task_id = str(task["id"])
                client._call(f"tasks/{task_id}", payload=payload)
                said = f"Todoist: task updated in '{project}'"
                break
        if task_id is None:
            request_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"bargain-scan|{project_id}|{title}"))
            created = client._call("tasks", payload={**payload, "project_id": project_id},
                                   request_id=request_id)
            task_id = str((created or {}).get("id") or "")
            said = f"Todoist: task created in '{project}'"
        if pdf is None:
            return said
        try:
            if not task_id:
                raise TodoistUnavailable("Todoist returned no task id")
            attach(files if files is not None else TodoistFiles(token), task_id, pdf)
            return f"{said}, PDF attached"
        except Exception as error:              # noqa: BLE001 - the task must still say where the PDF is
            reason = str(error)[:150]
            note = f"The PDF could not be attached ({reason}). It is saved at {pdf}."
            client._call(f"tasks/{task_id}", payload={**payload, "description": f"{description}\n\n{note}"})
            return f"{said}, PDF NOT attached – {reason}"
    except TodoistUnavailable as error:
        return f"Todoist: NOT sent – {error}"
    except Exception as error:                  # noqa: BLE001 - delivery is a convenience
        return f"Todoist: NOT sent – {type(error).__name__}: {str(error)[:150]}"
