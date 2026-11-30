"""The optional "why it fell" line: one sentence of prose per company, from a web search.

Written by Claude Code on the owner's machine under the SUBSCRIPTION login, never through the
paid API. Three locks, each sufficient on its own:

* the step refuses to start if an Anthropic API key or auth token is in the environment;
* the child process is started with those variables removed anyway;
* a probe call must report ``apiKeySource: none`` (Claude Code's own statement that it is
  running on the login, not a key) before any company is asked about, and every later call is
  checked for the same.

If any lock fails, or Claude Code is missing, signed out or slow, the lines are left out and the
report says so. The model can only write a sentence and a link about a company it was handed: it
selects nothing and computes nothing.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

BLOCKING_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
                "CLAUDE_CODE_USE_VERTEX")
STRIPPED_ENV = BLOCKING_ENV + ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")


class WhyUnavailable(RuntimeError):
    pass


def _claude_exe() -> Optional[str]:
    found = shutil.which("claude")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "claude.exe"
    return str(local) if local.exists() else None


def _run(exe: str, prompt: str, *, model: str, cwd: Path, timeout: int, tools: bool) -> dict:
    """One headless call. Returns {"key_source": ..., "text": ...}."""
    env = {k: v for k, v in os.environ.items() if k not in STRIPPED_ENV}
    command = [exe, "-p", prompt, "--model", model, "--output-format", "stream-json", "--verbose"]
    if tools:
        command += ["--allowedTools", "WebSearch", "--max-turns", "8"]
    done = subprocess.run(command, cwd=str(cwd), env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          stdin=subprocess.DEVNULL)
    key_source, text, failed = None, "", False
    for line in done.stdout.splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if message.get("type") == "system" and message.get("subtype") == "init":
            key_source = message.get("apiKeySource")
        elif message.get("type") == "result":
            text, failed = str(message.get("result") or ""), bool(message.get("is_error"))
    if key_source is None:
        raise WhyUnavailable("Claude Code did not start (not installed, or not signed in)")
    if key_source != "none":
        raise WhyUnavailable(f"Claude Code reported a key-based login ({key_source}); refused")
    if failed:
        raise WhyUnavailable(f"Claude Code returned an error: {text[:120]}")
    return {"key_source": key_source, "text": text}


def parse_answer(text: str) -> Optional[dict]:
    """The model was asked for one JSON object. Anything else is dropped, not repaired."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        answer = json.loads(match.group(0))
    except ValueError:
        return None
    line = " ".join(str(answer.get("line") or "").split())[:320]
    url = str(answer.get("url") or "").strip()
    if not line:
        return None
    return {"line": line, "url": url if url.startswith(("http://", "https://")) else ""}


def prompt_for(*, name: str, ticker: str, country: str, below_high: float,
               week_change: Optional[float]) -> str:
    move = (f"fell {-week_change:.0f}% in the past week and are" if week_change is not None
            and week_change <= -10 else "are")
    return (f"The shares of {name} (ticker {ticker}, {country}) {move} about {below_high:.0f}% below "
            f"their one-year high. Search the web for the main reason for the fall. Reply with "
            f"ONLY a JSON object: {{\"line\": \"<one plain-English sentence, at most 35 words; "
            f"write 'No clear reason found.' if the search does not show one>\", "
            f"\"url\": \"<the single best source link, or empty>\"}}. Do not give advice.")


def write_lines(targets: list[dict], *, model: str, timeout: int, work_dir: Path,
                log=print) -> tuple[dict, str]:
    """``({ticker: {"line", "url"}}, note)``. ``note`` says, in plain English, anything the
    reader should know about lines that are missing. Never raises."""
    if not targets:
        return {}, ""
    blocked = [name for name in BLOCKING_ENV if os.environ.get(name)]
    if blocked:
        return {}, (f"Reasons were left out: {blocked[0]} is set on this machine, and this step "
                    f"only runs under the subscription login.")
    exe = _claude_exe()
    if exe is None:
        return {}, "Reasons were left out: Claude Code was not found on this machine."
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        _run(exe, "Reply with the single word ok", model="haiku", cwd=work_dir, timeout=90, tools=False)
    except (WhyUnavailable, subprocess.TimeoutExpired, OSError) as error:
        return {}, f"Reasons were left out: {error}."
    lines: dict = {}
    failures = 0
    for target in targets:
        try:
            reply = _run(exe, prompt_for(**{k: target[k] for k in
                                            ("name", "ticker", "country", "below_high", "week_change")}),
                         model=model, cwd=work_dir, timeout=timeout, tools=True)
        except WhyUnavailable as error:
            return lines, f"Reasons stopped after {len(lines)} of {len(targets)}: {error}."
        except (subprocess.TimeoutExpired, OSError):
            failures += 1
            if failures >= 3:
                return lines, f"Reasons stopped after {len(lines)} of {len(targets)}: the search kept timing out."
            continue
        answer = parse_answer(reply["text"])
        if answer:
            lines[target["key"]] = answer
            log(f"  reason found for {target['name']}")
    missing = len(targets) - len(lines)
    return lines, (f"No reason line for {missing} of {len(targets)} companies asked about." if missing else "")
