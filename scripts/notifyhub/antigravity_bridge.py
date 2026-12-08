"""Relay between the shared Feishu transport and Antigravity's managed sidecar."""
import json
import os
from pathlib import Path
from urllib.parse import unquote, urlparse
import hashlib
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime

from .bridge import is_allowed
from .state import state_lock
from .adapters.antigravity import session_metadata, session_summaries
from .transcripts import _read_events

WINDOWS = os.name == "nt"
SUBMISSION_TIMEOUT = 12
SUBMISSION_STATES = ('submitting', 'submitted', 'unknown')
LEGACY_ANSWER_LIMIT = 12000


def ledger_path():
    return Path.home() / ".local/state/notifyhub/antigravity-bridge.json"


def sidecar_heartbeat():
    try:
        return json.loads(ledger_path().read_text(encoding='utf-8')).get('heartbeat', 0)
    except (OSError, ValueError, AttributeError):
        return 0


def _transcript_path(session):
    return Path.home() / '.gemini/antigravity/brain' / session / '.system_generated/logs/transcript.jsonl'


def _system_text(row):
    return str(row.get('content') or '').rstrip().removesuffix('</SYSTEM_MESSAGE>').rstrip()


def _injected_text(text):
    header, separator, content = text.partition(' content=')
    line = header.splitlines()[-1] if header else ''
    if not separator or line.split(' ', 1)[0] != '[Message]':
        return None
    if ' sender=' in line and ' sender=system ' not in line:
        return None
    # The browser host inserts this notice inside a turn using the same
    # envelope as a sidecar message.
    if 'priority=MESSAGE_PRIORITY_LOW' in line.split() and content.startswith('[BROWSER_HOST_FACTS subagent='):
        return None
    return content


def _timestamp(value):
    try:
        iso = re.sub(r'\.(\d+)', lambda match: '.' + (match[1] + '000000')[:6], str(value or ''))
        return datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp()
    except ValueError:
        return 0


def _step_time(row):
    return _timestamp(row.get('created_at'))


def _status(meta):
    return str(meta.get('status') or '').removeprefix('CASCADE_RUN_STATUS_').lower()


def _settle(request, row, answer, ok):
    request.update(state='finished', input_step=row.get('step_index'),
                   answer=str(answer.get('content') or '本轮已结束，桌面没有记录文字回答。'),
                   completed_at=_step_time(answer) or time.time(),
                   answer_complete=bool(answer), ok=ok)
    request.pop('prompt', None)


def _is_turn_boundary(row):
    return row.get('type') == 'USER_INPUT' or (
        row.get('type') == 'SYSTEM_MESSAGE' and _injected_text(_system_text(row)) is not None)


def _reconcile_request(request, rows, meta):
    for index, row in enumerate(rows):
        if not _matches_request(row, request):
            continue
        request['input_step'] = row.get('step_index')
        answer = {}
        for step in rows[index + 1:]:
            if _is_turn_boundary(step):
                break
            if step.get('type') == 'PLANNER_RESPONSE' and step.get('status') == 'DONE' and step.get('content'):
                answer = step
        else:
            # A saved response can be an intermediate message. Wait for the
            # summary to confirm idle and include this response's recorded step.
            count = meta.get('step_count')
            timestamp = _step_time(answer)
            if (_status(meta) != 'idle' or meta.get('not_fully_idle') or meta.get('killed')
                    or not isinstance(count, int) or count <= answer.get('step_index', count)
                    or not timestamp or _timestamp(meta.get('last_modified_time')) < timestamp):
                return
        if answer:
            _settle(request, row, answer, True)
        return


def _stored_session(summary):
    workspaces = summary.get('workspace_uris')
    try:
        uris = json.loads(workspaces or '[]')
    except (TypeError, ValueError):
        uris = []
    cwd = ''
    if isinstance(uris, list) and uris and isinstance(uris[0], str):
        parsed = urlparse(uris[0])
        cwd = unquote(parsed.path) if parsed.scheme == 'file' else uris[0]
        if parsed.scheme == 'file' and parsed.netloc:
            cwd = '//' + parsed.netloc + cwd
        cwd = re.sub(r'^/([A-Za-z]:/)', r'\1', cwd)
    session = summary['conversation_id']
    return {'id': session, 'title': summary.get('title') or f'Antigravity 会话 {session[:8]}',
            'project': Path(cwd.replace(chr(92), '/').rstrip('/')).name, 'cwd': cwd,
            'updated': _timestamp(summary.get('last_modified_time')), 'status': 'historical'}


def _matches_request(row, request):
    if row.get('type') != 'SYSTEM_MESSAGE':
        return False
    step = row.get('step_index', -1)
    if request.get('input_step') is not None and step != request['input_step']:
        return False
    text = _system_text(row)
    if request.get('input_hash'):
        content = _injected_text(text)
        return (step > request.get('baseline_step', -1) and content is not None
                and hashlib.sha256(content.encode()).hexdigest() == request['input_hash'])
    return bool(request.get('marker') and text and text.splitlines()[-1] == request['marker'])


def retire_previous_requests(data, session):
    """Release a stale wait while preserving the original submission outcome."""
    pending = [r for r in data['requests'].values() if r['session'] == session and r['state'] in SUBMISSION_STATES]
    if not pending:
        return
    rows = [row for row in _read_events(_transcript_path(session)) if isinstance(row, dict)]
    latest_desktop = next((row for row in reversed(rows)
                           if row.get('type') == 'USER_INPUT' and row.get('status') == 'DONE'), None)
    if latest_desktop is None:
        return
    desktop_step = latest_desktop.get('step_index', -1)
    desktop_time = _step_time(latest_desktop)
    for request in pending:
        matched = next((row for row in reversed(rows) if _matches_request(row, request)), None)
        if matched is not None:
            if matched.get('step_index', -1) < desktop_step:
                _reconcile_request(request, rows, {})
                if request['state'] in SUBMISSION_STATES:
                    request.update(state='ended_before_desktop_turn', input_step=matched['step_index'])
        elif ('baseline_step' in request and desktop_step > request['baseline_step']
              and desktop_time > request.get('submission_started_at', request['created']) + SUBMISSION_TIMEOUT):
            request.update(state='unconfirmed_after_desktop_turn')


@contextmanager
def ledger():
    path = ledger_path()
    with state_lock(path):
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        data = json.loads(old) if old else {"sessions": {}, "bindings": {}, "requests": {}}
        yield data
        new = json.dumps(data, ensure_ascii=False)
        if new != old:
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(new)
            os.replace(tmp, path)


def record_stop(payload, notification):
    """Match the exact sidecar input, even when lastUserInput is a desktop prompt."""
    path = payload.get("transcriptPath")
    rows = [row for row in _read_events(path) if isinstance(row, dict)] if path else []
    with ledger() as data:
        session = notification.session_id
        data["sessions"][session] = {
            "id": session, "title": session_metadata(session).get("title") or notification.title, "project": notification.project,
            "cwd": notification.cwd, "model": notification.model, "status": "idle",
            "updated": time.time(),
        }
        requests = [r for r in data['requests'].values() if r['session'] == session]
        for index in range(len(rows) - 1, -1, -1):
            row = rows[index]
            if row.get('type') == 'USER_INPUT':
                break
            if row.get('type') != 'SYSTEM_MESSAGE':
                continue
            for request in reversed(requests):
                state = request['state']
                if state not in (*SUBMISSION_STATES, 'finished', 'handed_off') or not _matches_request(row, request):
                    continue
                if state in SUBMISSION_STATES:
                    answer = next((step for step in reversed(rows[index + 1:])
                                   if step.get('type') == 'PLANNER_RESPONSE' and step.get('status') == 'DONE'
                                   and step.get('content')), {})
                    _settle(request, row, answer, notification.color == 'green')
                return True
            # A different external message starts its own turn. Internal system
            # instructions can appear after the phone input within the same turn.
            if _injected_text(_system_text(row)) is not None:
                break
    return False


@contextmanager
def _sidecar_parent():
    if os.name != 'nt':
        yield lambda: os.getppid() != 1
        return
    # Windows keeps the original parent PID even after the parent exits.
    # Keep a handle to the original process rather than polling a reused PID.
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    api.OpenProcess.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = api.OpenProcess(0x00100000, False, os.getppid())  # SYNCHRONIZE
    try:
        yield lambda: bool(handle and api.WaitForSingleObject(handle, 0) == 258)
    finally:
        if handle:
            api.CloseHandle(handle)


def _agentapi_from_bat(bat_path):
    """Unwrap Antigravity's agentapi.bat so prompts bypass cmd.exe escaping."""
    try:
        text = Path(bat_path).read_text(encoding='utf-8', errors='ignore')
    except OSError:
        return None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.lower().startswith('@echo') or line.lower().startswith('rem '):
            continue
        if 'language_server.exe' in line.lower() and 'agentapi' in line.lower():
            start = line.find('"')
            end = line.find('"', start + 1) if start != -1 else -1
            exe = line[start + 1:end] if end > start else line.split()[0]
            prefix = '%~dp0'
            if exe.lower().startswith(prefix):
                candidate = Path(bat_path).parent / exe[len(prefix):].lstrip('/\\')
            else:
                candidate = Path(os.path.expandvars(exe))
                if not candidate.is_absolute():
                    candidate = Path(bat_path).parent / candidate
            if candidate.is_file() and candidate.name.lower() == 'language_server.exe':
                return [str(candidate), 'agentapi']
    return None


def resolve_agentapi_command():
    if not WINDOWS:
        return ['agentapi']
    override = os.environ.get('NOTIFYHUB_AGENTAPI_BIN')
    if override:
        candidate = Path(os.path.expandvars(override)).expanduser()
        if candidate.is_file():
            return _agentapi_from_bat(candidate) if candidate.suffix.lower() in ('.bat', '.cmd') else [str(candidate)]
        found = shutil.which(override)
        if found:
            return _agentapi_from_bat(found) if Path(found).suffix.lower() in ('.bat', '.cmd') else [found]
    exe = shutil.which('agentapi.exe')
    if exe:
        return [exe]
    found = shutil.which('agentapi')
    if found:
        if not found.lower().endswith(('.bat', '.cmd')):
            return [found]
        command = _agentapi_from_bat(found)
        if command:
            return command
    default_bat = Path.home() / '.gemini' / 'antigravity' / 'bin' / 'agentapi.bat'
    if default_bat.is_file():
        command = _agentapi_from_bat(default_bat)
        if command:
            return command
    local_app_data = os.environ.get('LOCALAPPDATA')
    if local_app_data:
        ls = Path(local_app_data) / 'Programs' / 'antigravity' / 'resources' / 'bin' / 'language_server.exe'
        if ls.is_file():
            return [str(ls), 'agentapi']
    return None


def run_sidecar(config_file):
    agentapi = resolve_agentapi_command()
    if not agentapi:
        print('Antigravity 托管 Sidecar 未找到 agentapi。', file=sys.stderr)
        return 1
    if WINDOWS:
        from .gateway_install import ensure_gateway_running
        ensure_gateway_running(config_file)
    with _sidecar_parent() as parent_running:
        return _serve_sidecar(config_file, agentapi, parent_running)


def _serve_sidecar(config_file, agentapi, parent_running):
    from .config import load_config

    command = [str(agentapi)] if isinstance(agentapi, (str, os.PathLike)) else list(agentapi)
    while parent_running():
        # The app owns this process and its injected connection credentials.
        # An orphan from an old app instance must never claim new requests.
        cfg = load_config(config_file).get("bridge", {})
        if not cfg.get("enabled") or not cfg.get("antigravity_enabled"):
            time.sleep(2)
            continue
        with ledger() as data:
            data["heartbeat"] = int(time.time())
            queued = next((r for r in data["requests"].values() if r["state"] == "queued"), None)
            if queued:
                # Claim durably before submitting. A crash or timeout never replays a prompt.
                queued["state"] = "submitting"
                queued['submission_started_at'] = time.time()
                prompt = queued.pop("prompt")
                rows = _read_events(_transcript_path(queued["session"]))
                queued["baseline_step"] = max((row.get("step_index", -1) for row in rows if isinstance(row, dict)), default=-1)
        if queued:
            try:
                result = subprocess.run([*command, "send-message", "--title=飞书消息", queued["session"], prompt],
                                        encoding='utf-8', errors='replace', capture_output=True, timeout=SUBMISSION_TIMEOUT)
                values = json.loads(result.stdout)
                if not isinstance(values, dict):
                    raise ValueError('invalid agentapi response')
                status = "submitted" if result.returncode == 0 and values.get("response") else "unknown"
                error_type = 'agentapi_error' if values.get('error') else ''
            except (OSError, ValueError, subprocess.TimeoutExpired):
                status = "unknown"
                error_type = 'submission_timeout_or_transport_error'
            with ledger() as data:
                persisted = data["requests"][queued["id"]]
                if persisted["state"] == "submitting":
                    persisted["state"] = status
                    persisted['submission_error'] = error_type
                    persisted['submitted_by_pid'] = os.getpid()
        time.sleep(2)
    return 0


class AntigravityBridge:
    def __init__(self, config, reply, logger=None, questions=None):
        self.enabled = bool((config.get("bridge") or {}).get("antigravity_enabled"))
        self.config = config
        self.app_id = config.get('channels', {}).get('feishu_app', {}).get('app_id', '')
        self.reply = reply
        self.logger = logger
        self.questions = questions
        self.choices = {}
        self.inbox = queue.Queue(maxsize=256)
        self.worker = None
        self.next_reconcile = 0

    def enqueue(self, message):
        if self.worker is None:
            self.worker = threading.Thread(target=self._loop, daemon=True, name='antigravity-feishu')
            self.worker.start()
        try:
            self.inbox.put_nowait(dict(message))
        except queue.Full:
            self.reply({"type": "reply", "message_id": message["message_id"], "key": "busy",
                        "text": "Antigravity 查询较多，请稍后再试。"})

    def _loop(self):
        while True:
            message = self.inbox.get()
            try:
                self.handle(message)
            except Exception as error:
                if self.logger:
                    self.logger.warning('Antigravity bridge request failed: %s', error)
                self.reply({"type": "reply", "message_id": message["message_id"], "key": "error",
                            "text": "Antigravity 暂时不可用，请在桌面查看会话状态。"})

    def session_view(self, chat, kind):
        with ledger() as data:
            bound = data['bindings'].get(chat)
            if bound not in data['sessions']:
                return None
            session = dict(data['sessions'][bound])
            recent = [dict(request) for request in data['requests'].values() if request['session'] == bound]
            connected = time.time() - data.get('heartbeat', 0) <= 15
        meta = session_metadata(bound, include_status=True)
        if meta.get('title'):
            session['title'] = meta['title']
        status = _status(meta)
        detail = ''
        if not connected:
            status, detail = 'unavailable', '桌面 Sidecar 当前离线，可以读取已保存的记录。'
        elif meta.get('killed'):
            status = 'interrupted'
        elif status in ('waiting_for_user', 'waiting_for_user_input', 'waiting_on_user_input'):
            status, detail = 'waiting_input', 'Antigravity 正在等待用户操作。请在原桌面会话处理。'
        elif status == 'running' or meta.get('not_fully_idle'):
            status = 'running'
        elif any(request['state'] == 'queued' for request in recent):
            status = 'queued'
        elif any(request['state'] in SUBMISSION_STATES for request in recent):
            status, detail = 'submitted', '有一条手机消息还在等待桌面确认结果。'
        elif status != 'idle':
            status = 'historical' if not status else 'unknown'
        if kind in ('pending_input', 'answer_input') and not detail:
            detail = '普通问题可以用「回复 原文」发给当前会话。桌面的选择或确认请在 Antigravity 处理。'
        actual_kind = 'pending_input' if kind == 'answer_input' else kind
        view = {'type': actual_kind, 'engine': 'Antigravity', 'session': {**session, 'status': status}, 'detail': detail}
        if kind == 'latest_answer':
            rows = _read_events(_transcript_path(bound))
            answer = next((row for row in reversed(rows) if isinstance(row, dict)
                           and row.get('type') == 'PLANNER_RESPONSE' and row.get('status') == 'DONE'
                           and isinstance(row.get('content'), str) and row['content'].strip()), None)
            if answer:
                view.update(text=answer['content'], activity_at=_step_time(answer))
            else:
                saved = max((request for request in recent if request.get('answer')),
                            key=lambda request: request.get('completed_at', request['created']), default=None)
                if saved:
                    view.update(text=saved['answer'], activity_at=saved.get('completed_at'),
                                answer_complete=saved.get('answer_complete', len(saved['answer']) != LEGACY_ANSWER_LIMIT))
        return view

    def handle(self, msg):
        def reply(text, key="reply", view=None):
            self.reply({"type": "reply", "message_id": msg["message_id"], "key": key, "text": text, "view": view})

        if not self.enabled or msg.get("chat_type") != "p2p":
            return reply("Antigravity 续聊需要在配置中启用，并与机器人私聊。")
        chat, kind, arg = msg["chat_id"], msg["kind"], msg.get("payload")
        text = str(arg[1]).strip() if kind in ("task", "reply_text") else ""
        if kind == "task":
            if text in ("会话", "切换会话", "会话列表"):
                kind, arg = "attach_list", ""
            elif text in ("上一页", "下一页"):
                page, _, _, search = self.choices.get(chat, (0, [], 0, ''))
                kind, arg = "attach_list", {'search': search, 'page': max(0, page + (1 if text == "下一页" else -1))}
            elif text == "状态":
                kind = "status"
            elif text.isdigit() and chat in self.choices:
                kind, arg = "attach", text

        def card(view, **fields):
            return {"type": view, "engine": "Antigravity", **fields}

        if kind in ('status', 'latest_answer', 'pending_input', 'answer_input'):
            view = self.session_view(chat, kind)
            if view is None:
                return reply('请先发「Antigravity会话」并选择会话。')
            return reply(view.get('text') or view['detail'] or '当前 Antigravity 会话。', view=view)

        candidates = {}
        if kind == "attach_list":
            search = arg.get('search', '') if isinstance(arg, dict) else ''
            page = max(0, int((arg.get('page') if isinstance(arg, dict) else arg) or 0))
            if page > 100:
                return reply('请用「搜索会话 关键词」缩小范围。')
            candidates = {row['conversation_id']: _stored_session(row)
                          for row in session_summaries(search, 10 * (page + 1) + 1, 0)}
        with ledger() as data:
            bound = data["bindings"].get(chat)
            sessions = data["sessions"]
            if kind == "attach_list":
                saved = [row for row in sessions.values() if not search or any(
                    search.casefold() in str(row.get(field, '')).casefold()
                    for field in ('title', 'project', 'id'))]
                rows = dict(candidates)
                for row in saved:
                    summary = rows.get(row['id'], {})
                    rows[row['id']] = {**row, **{key: summary[key] for key in ('title',) if key in summary},
                                       'updated': max(row['updated'], summary.get('updated', 0))}
                rows = sorted(rows.values(), key=lambda row: (row['updated'], row['id']), reverse=True)
                pages = max(1, (len(rows) + 9) // 10)
                page = min(pages - 1, page)
                visible = rows[page * 10:(page + 1) * 10]
                self.choices[chat] = (page, {r['id']: r for r in visible}, time.monotonic() + 300, search)
                return reply("选择 Antigravity 会话。", view=card("sessions", page=page, pages=pages, search=search,
                             total=None, sessions=[{**row, "current": row["id"] == bound} for row in visible]))
            if kind == "attach":
                target = str(arg or "")
                _, visible, expiry, _ = self.choices.get(chat, (0, {}, 0, ''))
                if target.isdigit():
                    index = int(target) - 1
                    target = list(visible)[index] if 0 <= index < len(visible) and expiry > time.monotonic() else ""
                if target not in sessions:
                    if target not in visible or expiry <= time.monotonic():
                        return reply("会话未找到。请发「Antigravity会话」刷新列表。")
                    sessions[target] = visible[target]
                if self.questions and target != bound:
                    self.questions.forget(chat=chat)
                data["bindings"][chat] = target
                self.choices.pop(chat, None)
                return reply("已绑定 Antigravity 会话。", view=card("bound", session=sessions[target]))
            if bound not in sessions:
                return reply("请先发「Antigravity会话」并选择会话。")
            if kind == 'release_wait':
                request = next((r for r in data['requests'].values()
                                if r['session'] == bound and r['state'] in SUBMISSION_STATES
                                and time.time() - r['created'] > 60), None)
                if not request:
                    return reply('当前没有可以结束等待的 Antigravity 消息，请稍后检查。')
                request['state'] = 'abandoned'
                request.pop('prompt', None)
                self.reply({'type': 'progress', 'request_id': request['id'], 'phase': 'abandoned'})
                if self.questions:
                    self.questions.forget(message_id=request['id'])
                return reply('已结束等待并保留原记录。请在桌面核对原任务的执行情况。')
            if kind not in ("task", "reply_text"):
                return reply("发「帮助」查看使用方式。")
            if time.time() - data.get("heartbeat", 0) > 15:
                return reply("Antigravity 续聊未连接，请确认桌面 App 与 NotifyHub Sidecar 正在运行。", "offline")
            identity = msg["message_id"]
            if identity in data["requests"]:
                return reply("这条消息已登记。", "duplicate")
            retire_previous_requests(data, bound)
            if any(r["session"] == bound and r["state"] in ("queued", *SUBMISSION_STATES)
                   for r in data["requests"].values()):
                return reply("该会话有一条待确认的请求。发「消息状态」查看进度。", "blocked")
            if self.questions:
                try:
                    text = self.questions.prepare(msg, 'antigravity', sessions[bound].get('title'), text)
                except ValueError as error:
                    return reply(str(error))
            data["requests"][identity] = {"id": identity, "session": bound, "state": "queued",
                                          "created": time.time(), "prompt": text,
                                          "input_hash": hashlib.sha256(text.encode()).hexdigest(), "chat_id": chat,
                                          "sender_id": msg.get("sender_id"), "app_id": self.app_id}
        reply("已加入发送队列，请保持 Antigravity 桌面 App 运行。", "accepted",
              card('accepted', session=sessions[bound], request_id=identity))

    def receipt(self, identity, status):
        with ledger() as data:
            request = data["requests"].get(identity)
            if request:
                request["delivery"] = status

    def reconcile(self):
        if not self.enabled or self.next_reconcile > time.monotonic():
            return
        self.next_reconcile = time.monotonic() + 5
        with ledger() as data:
            pending = [dict(r) for r in data['requests'].values() if r['state'] in SUBMISSION_STATES]
        for request in pending:
            session = request['session']
            rows = [row for row in _read_events(_transcript_path(session)) if isinstance(row, dict)]
            meta = session_metadata(session, include_status=True)
            _reconcile_request(request, rows, meta)
            if request.get('input_step') is None:
                if request['state'] == 'unknown':
                    self.reply({'type': 'progress', 'request_id': request['id'], 'phase': 'unknown'})
                continue
            with ledger() as data:
                current = data['requests'].get(request['id'], {})
                if current.get('state') not in SUBMISSION_STATES:
                    continue
                if request['state'] == 'finished':
                    current.update(request)
                    current.pop('prompt', None)
                else:
                    current['input_step'] = request['input_step']
            if request['state'] != 'finished':
                status = _status(meta)
                phase = 'waiting_input' if status in (
                    'waiting_for_user', 'waiting_for_user_input', 'waiting_on_user_input') else 'running'
                self.reply({'type': 'progress', 'request_id': request['id'], 'phase': phase})

    def take_result(self, known, persist=None):
        if not self.enabled:
            return
        with ledger() as data:
            for identity, req in data["requests"].items():
                if req["state"] != "finished":
                    continue
                chat = known.get(identity)
                if req.get('app_id'):
                    # Recover only for the same bot and a still-authorized sender.
                    if req['app_id'] != self.app_id or not is_allowed(req.get('sender_id'), self.config):
                        continue
                    if chat is None and identity.startswith('om_'):
                        chat = req.get('chat_id')
                if not chat or (req.get('chat_id') and req['chat_id'] != chat):
                    continue
                response = {"type": "reply", "message_id": identity, "request_id": identity,
                            "chat_id": chat, "key": "result", "text": req["answer"],
                            "view": {"type": "result", "engine": "Antigravity", "ok": req["ok"],
                                     "session": {**data["sessions"][req["session"]],
                                                 "status": "completed" if req["ok"] else "failed"},
                                     "text": req["answer"],
                                     "answer_complete": req.get("answer_complete", len(req["answer"]) != LEGACY_ANSWER_LIMIT),
                                     "duration": max(0, round(req.get("completed_at", time.time()) - req["created"]))}}
                if persist is not None and not persist(response, req):
                    continue
                if self.questions:
                    self.questions.forget(message_id=identity)
                req.update(state="handed_off", delivery="stored" if persist is not None else "attempting")
                return response
