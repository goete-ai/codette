from __future__ import annotations

import json
import re
from typing import Any

from .common import CodetteError


def parse_codex_json_event(line: str) -> tuple[str | None, str | None]:
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None, None
    if not isinstance(event, dict):
        return None, None

    if event.get("type") == "thread.started":
        candidate = event.get("thread_id")
        return (str(candidate) if candidate else None), None

    if event.get("type") != "item.completed":
        return None, None
    item = event.get("item", {})
    if not isinstance(item, dict) or item.get("type") != "agent_message":
        return None, None
    return None, str(item.get("text", "")).strip()


def parse_session_id_from_text_output(stdout: str) -> str | None:
    match = re.search(r"^session id:\s*(\S+)\s*$", stdout, flags=re.IGNORECASE | re.MULTILINE)
    if match:
        return match.group(1).strip()
    return None


def parse_codex_json_output(stdout: str) -> str | None:
    thread_id: str | None = None
    for line in stdout.splitlines():
        candidate, _message = parse_codex_json_event(line)
        if candidate:
            thread_id = candidate

    return thread_id


def parse_final_message_from_json_output(stdout: str) -> str | None:
    final_message: str | None = None
    for line in stdout.splitlines():
        _thread_id, message = parse_codex_json_event(line)
        if message is not None:
            final_message = message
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


def answer_text(message: str) -> str:
    """The part of a reply that answers the prompt.

    Agents sometimes explain before answering, so in a reply of several lines whose last line is a single
    token, that line is the answer; otherwise the whole reply is.
    """
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    if len(lines) > 1 and len(lines[-1].split()) == 1:
        return lines[-1].strip("`")
    return message.strip()


def answer_token(message: str) -> str:
    """The normalized token of a reply's answer (see answer_text).

    A rejected final token such as "blocked" thus reaches the caller instead of an incidental first word
    like "No".
    """
    return normalize_single_token(answer_text(message))
