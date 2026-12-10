"""Notifications from the Antigravity Stop lifecycle hook."""

from contextlib import closing
import hashlib
import re
import sqlite3
from pathlib import Path

from ..events import Notification
from ..render import shorten, shorten_markdown
from ..transcripts import _read_events


def clean_user_input(text):
    match = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.S)
    return match.group(1).strip() if match else text.strip()


def _query_summaries(read):
    path = Path.home() / ".gemini/antigravity/conversation_summaries.db"
    sidecars = [path.with_name(path.name + suffix) for suffix in ("-wal", "-journal")]
    for extra in ("", "&immutable=1"):
        if extra and any(sidecar.exists() for sidecar in sidecars):
            break
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro" + extra, uri=True, timeout=1)) as db:
                db.row_factory = sqlite3.Row
                columns = {row["name"] for row in db.execute("PRAGMA table_info(conversation_summaries)")}
                result = read(db, columns)
                if extra and any(sidecar.exists() for sidecar in sidecars):
                    break
                return result
        except sqlite3.Error:
            continue
    return None


def session_metadata(conversation, *, include_status=False):
    def read(db, available):
        columns = ["title"]
        columns.extend(name for name in ("parent_conversation_id", "nesting_depth") if name in available)
        if include_status:
            columns.extend(name for name in ("status", "not_fully_idle", "killed", "step_count", "last_modified_time")
                           if name in available)
        row = db.execute(f"SELECT {', '.join(columns)} FROM conversation_summaries WHERE conversation_id = ?",
                         (conversation,)).fetchone()
        return dict(row) if row else {}
    return _query_summaries(read) or {}


def session_summaries(query, limit, offset):
    def read(db, available):
        columns = [name for name in ("conversation_id", "title", "last_modified_time", "workspace_uris",
                                     "status", "not_fully_idle", "killed") if name in available]
        clauses, params = [], []
        for name, value in (("parent_conversation_id", ""), ("nesting_depth", 0)):
            if name in available:
                clauses.append(f"COALESCE({name}, ?) = ?")
                params.extend((value, value))
        if query:
            fields = ("title", "conversation_id", "workspace_uris")
            matches = [f"INSTR(LOWER({name}), LOWER(?)) > 0" for name in fields if name in available]
            clauses.append("(" + " OR ".join(matches) + ")")
            params.extend(query for _ in matches)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        order = "last_modified_time DESC, " if "last_modified_time" in available else ""
        return [dict(row) for row in db.execute(
            f"SELECT {', '.join(columns)} FROM conversation_summaries{where} ORDER BY {order}conversation_id LIMIT ? OFFSET ?",
            [*params, limit, offset])]
    return _query_summaries(read) or []


def turn_text(path):
    first, prompt, answer = "", "", ""
    turn = ""
    if not path:
        return first, prompt, answer, turn
    for item in _read_events(path):
        if not isinstance(item, dict) or item.get("status") != "DONE":
            continue
        content = item.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        kind = item.get("type")
        if kind == "USER_INPUT":
            first = first or clean_user_input(content)
            prompt, answer = clean_user_input(content), ""
            turn = str(item.get("created_at") or item.get("step_index") or "")
        elif kind == "PLANNER_RESPONSE" and prompt:
            answer = content
    return first, prompt, answer, turn


def parse(payload, config):
    notification, _ = parse_stop(payload, config)
    return notification


def parse_stop(payload, config, *, track_session=False):
    """Separate desktop continuation bookkeeping from ordinary completion sends."""
    settings = config.get("antigravity", {})
    conversation = str(payload.get("conversationId") or "")
    execution = payload.get("executionNum")
    reason = str(payload.get("terminationReason") or "")
    enabled = settings.get("enabled", True)
    if (not (enabled or track_session) or payload.get("fullyIdle") is not True
            or not conversation or execution is None or not reason):
        return None, False

    metadata = session_metadata(conversation)
    depth = metadata.get("nesting_depth")
    if metadata.get("parent_conversation_id") or (isinstance(depth, (int, float)) and depth > 0):
        return None, False

    first, recorded_prompt, answer, turn = turn_text(payload.get("transcriptPath"))
    last_input = payload.get("lastUserInput")
    prompt = (clean_user_input(last_input) if isinstance(last_input, str) else "") or recorded_prompt
    send_completion = enabled and bool(prompt)
    if not (send_completion or track_session):
        return None, False
    include_last_message = settings.get("include_last_message", True)
    if not include_last_message or prompt.strip() != recorded_prompt.strip():
        answer = ""
    workspaces = payload.get("workspacePaths") or []
    cwd = workspaces[0] if isinstance(workspaces, list) and workspaces and isinstance(workspaces[0], str) else ""
    cwd = cwd or str(payload.get("cwd") or "")
    project = Path(cwd).name if cwd else ""
    done = reason.lower() in ("model_stop", "no_tool_call") and not payload.get("error")
    status = "✅ Antigravity 本轮完成" if done else "⚠️ Antigravity 本轮结束"
    digest = hashlib.sha256(prompt.encode()).hexdigest()[:16]
    return Notification(
        source="antigravity", event="Stop", status_text=status, color="green" if done else "orange",
        title=shorten(metadata.get("title") or first or project or "Antigravity", 60), project=project, cwd=cwd,
        session_id=conversation, turn_id=turn or str(execution), model=str(payload.get("modelName") or ""),
        recent_prompt=shorten(prompt, int(settings.get("max_prompt_chars", 160))) if settings.get("include_recent_prompt", True) else "",
        last_message=shorten_markdown(answer, int(settings.get("max_message_chars", 600))),
        include_last_message=include_last_message,
        include_session_id=settings.get("include_session_id", False),
        dedupe_key=f"antigravity:{conversation}:{turn or execution}:{digest}",
        extra_lines=["[在 Antigravity 继续会话](https://antigravity.google.com/)"] if settings.get("remote_control_link", False) else [],
        full_answer=answer.strip(),
    ), send_completion
