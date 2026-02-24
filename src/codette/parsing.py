from __future__ import annotations

import json
import re
from typing import Any

from .common import CodetteError


def parse_session_id_from_text_output(stdout: str) -> str | None:
    match = re.search(r"^session id:\s*(\S+)\s*$", stdout, flags=re.IGNORECASE | re.MULTILINE)
    if match:
        return match.group(1).strip()
    return None


def parse_codex_json_output(stdout: str) -> str | None:
    thread_id: str | None = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        if event.get("type") == "thread.started":
            candidate = event.get("thread_id")
            if candidate:
                thread_id = str(candidate)
            continue

    return thread_id


def parse_final_message_from_json_output(stdout: str) -> str | None:
    final_message: str | None = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "item.completed":
            continue
        item = event.get("item", {})
        if item.get("type") == "agent_message":
            final_message = str(item.get("text", "")).strip()
    return final_message


def parse_final_message_from_text_output(stdout: str) -> str | None:
    matches = list(re.finditer(r"(?ms)^codex\s*\n(.*?)(?=^tokens used\s*$|\Z)", stdout))
    if not matches:
        return None
    return matches[-1].group(1).strip()


def format_prompt(template: str, **values: Any) -> str:
    try:
        return template.format(**values)
    except KeyError as exc:
        missing = exc.args[0]
        raise CodetteError(f"Prompt template references unknown placeholder: {{{missing}}}") from exc


def normalize_single_token(message: str) -> str:
    cleaned = message.strip().strip("`")
    token = cleaned.split()[0] if cleaned else ""
    return token.strip().strip(".,;:!?()[]{}<>\"'").lower()
