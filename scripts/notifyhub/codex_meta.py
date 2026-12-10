import json
import os
import re
import sqlite3
from pathlib import Path

def clean_prompt(text):
    text = str(text or "").strip()
    if text.startswith(("# Files mentioned by the user:", "Files mentioned by the user:")):
        marker = re.search(r"(?m)^## My request:[ \t]*", text)
        return (text[marker.end():].strip() if marker else "") or "附件消息"
    if text.startswith(("<environment_context>", "<permissions instructions>", "<turn_aborted>")):
        return ""
    return text


def read_turn_prompt(path, turn_id):
    """Read only text attributable to the exact turn in the local rollout."""
    if not path or not turn_id:
        return ""
    turn_key = turn_id.encode("utf-8", "replace")
    relevant = (b'"turn_context"', b'"task_started"', b'"task_complete"', b'"user_message"', b'"user"')
    active = False
    user_prompt = ""
    response_prompt = ""
    try:
        with Path(path).expanduser().open("rb") as stream:
            for line in stream:
                # Scan a contiguous file without decoding unrelated tool output.
                if not (turn_key in line or (active and any(token in line for token in relevant))):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("payload"), dict):
                    continue
                payload = row["payload"]
                kind = row.get("type")
                event = payload.get("type") if kind == "event_msg" else None
                marker = payload.get("turn_id")
                if marker and (kind == "turn_context" or event == "task_started"):
                    if active and marker != turn_id:
                        break
                    active = marker == turn_id
                    continue
                if event == "task_complete" and active and marker == turn_id:
                    break
                if not (active and (not marker or marker == turn_id)):
                    continue

                if event == "user_message":
                    text = clean_prompt(payload.get("message", ""))
                    if text:
                        user_prompt = text
                elif kind == "response_item" and payload.get("role") == "user":
                    parts = [part["text"] for part in (payload.get("content") or [])
                             if isinstance(part, dict) and part.get("type") in ("text", "input_text")
                             and isinstance(part.get("text"), str)
                             and not part["text"].lstrip().startswith(("<image ", "</image>"))]
                    text = clean_prompt("\n".join(parts))
                    if text:
                        response_prompt = text
    except (OSError, TypeError, ValueError):
        return ""
    return user_prompt or response_prompt


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()


def _version(path: Path) -> int:
    match = re.search(r"_(\d+)\.sqlite$", path.name)
    return int(match.group(1)) if match else -1


def find_db(prefix: str):
    try:
        candidates = sorted(codex_home().glob(f"{prefix}_*.sqlite"), key=_version)
    except OSError:
        return None
    return candidates[-1] if candidates else None


def _connect(path: Path):
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
        connection.row_factory = sqlite3.Row
        return connection
    except sqlite3.Error:
        return None


def read_thread(session_id: str):
    path = find_db("state")
    if not session_id or path is None:
        return None
    connection = _connect(path)
    if connection is None:
        return None
    try:
        row = connection.execute("SELECT * FROM threads WHERE id = ?", (session_id,)).fetchone()
        return dict(row) if row else None
    except sqlite3.Error:
        return None
    finally:
        connection.close()


def read_recent_prompt(session_id: str):
    if not session_id:
        return ""
    path = codex_home() / "history.jsonl"
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 262144))
            data = handle.read().decode("utf-8", "replace")
    except OSError:
        return ""

    for line in reversed(data.splitlines()):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if item.get("session_id") == session_id:
            text = str(item.get("text", "")).strip()
            if text:
                return text
    return ""


def read_goal(session_id: str):
    path = find_db("goals")
    if not session_id or path is None:
        return None
    connection = _connect(path)
    if connection is None:
        return None
    try:
        row = connection.execute(
            "SELECT objective, status, token_budget, tokens_used, time_used_seconds, updated_at_ms "
            "FROM thread_goals WHERE thread_id = ?",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None
    except sqlite3.Error:
        return None
    finally:
        connection.close()
