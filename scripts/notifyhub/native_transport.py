"""Feishu I/O sidecar. Agent execution stays inside the owning dsh process."""
import json
from hashlib import sha256
from pathlib import Path
import queue
import sqlite3
import sys
import threading
import time
import unicodedata

from .bridge_cli import _acquire_instance_lock
from .channels import feishu_app
from .config import DEFAULT_CONFIG, load_config
from .continuation_state import ContinuationState
from .feishu_listener import FeishuListener
from .installer import _write
from .log import get_logger
from .native_cards import build_full_answer_card, build_native_card
from .native_actions import CardActions
from .notification_answers import ACTION as NOTIFICATION_ANSWER, NotificationAnswers, answer_pages
from .sanitize import clean
from .codex_bridge import CodexBridge
from .antigravity_bridge import AntigravityBridge, sidecar_heartbeat
from .bridge import is_allowed
from .feishu_listener import SeenMessages
from .state import state_lock
from .session_workspace import COMMANDS as WORKSPACE_COMMANDS, NUMBERED_COMMANDS, SessionWorkspace


SESSION_QUERIES = {
    '状态': 'status',
    '最新回答': 'latest_answer', '最近回答': 'latest_answer', '/latest': 'latest_answer',
    '待回复': 'pending_input', '/pending': 'pending_input',
    '待回复总览': 'pending_overview', '/pending-all': 'pending_overview',
    '消息状态': 'request_status', '/requests': 'request_status',
    '查看已保存回答': 'saved_result', '/result': 'saved_result',
    '结束等待': 'release_wait', '/release-wait': 'release_wait',
}
ENGINE_COMMANDS = {'codex会话': 'codex', 'dsh会话': 'dsh', 'antigravity会话': 'antigravity'}


class NativeTransport:
    def __init__(self, config, logger, emit, questions=None):
        self.config, self.logger, self.emit = config, logger, emit
        self.questions = questions
        app_id = config.get('channels', {}).get('feishu_app', {}).get('app_id', '')
        self.requests = ContinuationState(app_id) if app_id else None
        self.workspace = SessionWorkspace(self.requests) if self.requests else None
        self.targets = {}
        self.chat_types = {}
        self.dsh_connected = lambda: False
        self.last_callback = 0
        self.next_health = 0
        self.next_antigravity_check = 0
        self.card_replies = {}
        self.help_image_key = None
        self.help_image_retry_at = 0.0
        self.actions = CardActions()
        self.card_seen = SeenMessages()
        bridge = config.get('bridge', {})
        self.prompt_limit = int(bridge.get('max_prompt_chars', DEFAULT_CONFIG['bridge']['max_prompt_chars']))
        self.answer_limit = int(bridge.get('max_message_chars', DEFAULT_CONFIG['bridge']['max_message_chars']))
        self.buttons_enabled = bool(bridge.get('card_actions', DEFAULT_CONFIG['bridge']['card_actions']))
        self.notification_answers = NotificationAnswers(config.get('channels', {}).get('feishu_app', {}).get('app_id', ''))
        self.listener = FeishuListener(config, self.inbound, logger, reply=self.refusal, card_action=self.handle_card_action)
        self.outbound = queue.Queue(maxsize=256)
        self.codex = CodexBridge(config, self.enqueue, logger, state_path=bridge.get('codex_ledger_path'), questions=questions, recover_results=bool(self.requests))
        self.antigravity = AntigravityBridge(config, self.enqueue, logger, questions=questions)
        if questions is not None:
            questions.send = self.enqueue
            if self.requests:
                questions.progress = self.requests.progress
        self.routes_path = (Path.home() / '.local/state/notifyhub' / f'feishu-routes-{sha256(app_id.encode()).hexdigest()}.json'
                            if app_id else None)
        try:
            routes = json.loads(self.routes_path.read_text(encoding='utf-8')) if self.routes_path else {}
        except (OSError, ValueError):
            routes = {}
        self.routes = ({chat: engine for chat, engine in routes.items() if engine in ENGINE_COMMANDS.values()}
                       if isinstance(routes, dict) else {})
        self.worker = threading.Thread(target=self._send_loop, daemon=True)

    def _select_engine(self, chat, engine):
        if self.routes.get(chat) == engine:
            return
        self.routes[chat] = engine
        if self.routes_path:
            try:
                with state_lock(self.routes_path):
                    _write(self.routes_path, self.routes)
            except OSError as error:
                self.logger.warning('Cannot save Feishu agent selection: %s', error)

    def inbound(self, **message):
        # Only messages that passed the listener's allowlist reach this point.
        if message.get('kind') == 'agent':
            message['kind'] = 'task'
        message_id, chat = message['message_id'], message['chat_id']
        self.targets[message_id] = chat
        if message.get('chat_type'):
            self.chat_types[chat] = message['chat_type']
        if message.get('kind') == 'help':
            view = {
                'type': 'help', 'dsh': self.codex.dsh_enabled,
                'codex': self.codex.enabled and message.get('chat_type') == 'p2p',
                'antigravity': self.antigravity.enabled and message.get('chat_type') == 'p2p',
            }
            if self.workspace and message.get('chat_type') == 'p2p':
                view['workspace'] = True
            if self.questions and (view['codex'] or view['antigravity']):
                view['text_questions'] = True
            self.enqueue({'type': 'reply', 'message_id': message_id, 'key': 'help', 'view': view})
            return
        engine = message.get('engine')
        agent, prompt = message['payload'] if message.get('kind') == 'task' else ('', '')
        prompt = str(prompt).strip()
        alias = prompt.lower().replace(' ', '')
        if message['kind'] == 'task':
            if alias in ENGINE_COMMANDS:
                engine = ENGINE_COMMANDS[alias]
                message.update(kind='attach_list', payload='')
            elif prompt.lower() in SESSION_QUERIES:
                message.update(kind=SESSION_QUERIES[prompt.lower()], payload=None)
            elif prompt.lower() in WORKSPACE_COMMANDS:
                message.update(kind=WORKSPACE_COMMANDS[prompt.lower()], payload=None)
            else:
                parts = prompt.split(maxsplit=1)
                command = parts[0].lower() if parts else ''
                number = unicodedata.normalize('NFKC', parts[1]) if len(parts) == 2 else ''
                has_index = number.isascii() and number.isdigit()
                if command in NUMBERED_COMMANDS and (has_index or command.startswith('/')):
                    if not has_index:
                        return self.refusal(message_id, '请先发「工作台」，再使用命令和卡片里的序号。')
                    message.update(kind=NUMBERED_COMMANDS[command], payload=number)
                elif command in ('回复', '/reply', '回答', '/answer', '文字问答', '/ask', '搜索会话', '/find'):
                    if len(parts) < 2:
                        self.refusal(message_id, '请在命令后填写内容。发送「帮助」查看用法。')
                        return
                    prompt = parts[1]
                    if command in ('搜索会话', '/find'):
                        message.update(kind='attach_list', payload={'search': prompt[:100], 'page': 0})
                    elif command in ('回复', '/reply'):
                        message.update(kind='reply_text', payload=[agent, prompt])
                    elif command in ('文字问答', '/ask'):
                        message.update(kind='reply_text', payload=[agent, prompt], ask_in_feishu=True)
                    else:
                        message.update(kind='answer_input', payload=prompt)
        if message['kind'] in ('task', 'reply_text', 'answer_input') and len(prompt) > self.prompt_limit:
            self.refusal(message_id, f'这条提问有 {len(prompt)} 个字符，超过 {self.prompt_limit} 字符上限。请分段发送。')
            return
        if message['kind'] in ('latest_answer', 'pending_input', 'answer_input', 'request_status', 'release_wait', 'pending_overview', 'saved_result') and message.get('chat_type') != 'p2p':
            self.refusal(message_id, '请与机器人私聊，查看会话回答或处理待回复问题。')
            return
        if self.workspace and message['kind'] in ('task', 'reply_text', 'attach', 'attach_list'):
            if self.workspace.is_opening(chat, message.get('sender_id')):
                return self.refusal(message_id, '工作台正在切换会话。收到切换确认后再发送新消息。')
        if engine is None and agent == 'codex' and self.config.get('bridge', {}).get('default_agent') != 'codex':
            engine = 'codex'
        if message.get('chat_type') == 'p2p' and engine in ENGINE_COMMANDS.values() and message['kind'] in (
                'attach', 'attach_list', 'task', 'reply_text'):
            self._select_engine(chat, engine)
        engine = engine or self.routes.get(chat)
        if not engine and self.antigravity.enabled and not self.codex.enabled and not self.codex.dsh_enabled:
            engine = 'antigravity'
        if not engine:
            engine = 'codex' if self.codex.wants(message) else 'dsh'
        if message['kind'].startswith('workspace'):
            return self.workspace_command(message, engine)
        if message['kind'] == 'request_status':
            return self.request_status(message)
        if message['kind'] == 'pending_overview':
            return self.pending_overview(message)
        if message['kind'] == 'saved_result':
            return self.saved_result(message_id, chat, message.get('sender_id'), message.get('parent_id'))
        if message.get('ask_in_feishu') and (not self.questions or engine == 'dsh' or message.get('chat_type') != 'p2p'):
            self.refusal(message_id, '文字问答需要独立网关。请在机器人私聊选中 Codex 或 Antigravity 会话。')
            return
        if self.questions and message.get('chat_type') == 'p2p':
            kind = message['kind']
            letter = unicodedata.normalize('NFKC', prompt).upper()
            choice = letter if kind in ('task', 'answer_input') and len(letter) == 1 and 'A' <= letter <= 'Z' else None
            if choice or kind == 'pending_input':
                result = self.questions.respond(chat, message.get('sender_id'), choice=choice)
                if result:
                    self.enqueue({'type': 'reply', 'message_id': message_id,
                                  'key': 'question-choice' if choice else 'question-reminder', 'text': result})
                    return
        if self.requests and message['kind'] in ('task', 'reply_text'):
            self.requests.register(message, engine)
        if self.workspace and message['kind'] in ('attach', 'task'):
            self.workspace.remember(message, engine)
        self._dispatch(message, engine)

    def _dispatch(self, message, engine):
        if engine == 'antigravity':
            self.antigravity.enqueue(message)
            return
        if engine == 'codex':
            self.codex.enqueue({'type': 'message', **message})
        elif self.codex.dsh_enabled:
            if message['kind'] in ('task', 'reply_text'):
                message['payload'] = ['dsh', message['payload'][1]]
            self.emit({'type': 'message', **message})
        else:
            self.enqueue({'type': 'reply', 'message_id': message['message_id'],
                          'text': 'dsh 续聊未启用。发送“Codex会话”选择 Codex 对话。',
                          'key': 'dsh-disabled'})

    def handle_card_action(self, data):
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse
        def toast(text, kind='info'):
            return P2CardActionTriggerResponse({'toast': {'type': kind, 'content': text}})
        event = getattr(data, 'event', None)
        sender = getattr(getattr(event, 'operator', None), 'open_id', '')
        context = getattr(event, 'context', None)
        chat = getattr(context, 'open_chat_id', '')
        parent = getattr(context, 'open_message_id', '')
        value = getattr(getattr(event, 'action', None), 'value', None)
        if parent and is_allowed(sender, self.config):
            self.last_callback = time.time()
        if isinstance(value, dict) and value.get('kind') == NOTIFICATION_ANSWER:
            card = self.notification_answers.card(value, chat, parent) if self.buttons_enabled and sender else None
            if card is None:
                return toast('这张卡片的完整回答已不可用，请在桌面原会话查看。', 'warning')
            return P2CardActionTriggerResponse({'card': {'type': 'raw', 'data': card}})
        if not is_allowed(sender, self.config):
            return toast('你没有此机器人的操作权限。', 'error')
        if not self.buttons_enabled or not parent or not self.actions.verify(value, chat):
            return toast('按钮已失效，请发送「帮助」获取新菜单。', 'warning')
        request_id = 'card:' + value['nonce']
        if not self.card_seen.check_and_add(request_id):
            return toast('已收到这次操作，请查看回复。')
        if value['kind'] in ('request_status', 'saved_result'):
            self.targets[request_id] = chat
            self.card_replies[request_id] = parent
            if value['kind'] == 'saved_result':
                self.saved_result(request_id, chat, sender, value['payload'])
            else:
                self.request_status({'message_id': request_id, 'chat_id': chat, 'sender_id': sender,
                                     'payload': value['payload']})
            return toast('已收到，正在查询。')
        if value['kind'] == 'view_answer':
            card = self._answer_card(chat, value['payload'])
            if card is None:
                return toast('完整回答的查看入口已过期，请在桌面原会话查看。', 'warning')
            return P2CardActionTriggerResponse({'card': {'type': 'raw', 'data': card}})
        self.card_replies[request_id] = parent
        engine = value.get('engine', 'dsh')
        self.inbound(kind=value['kind'], payload=value['payload'], message_id=request_id,
                     chat_id=chat, sender_id=sender,
                     chat_type=self.chat_types.get(chat, 'p2p' if engine in ('codex', 'antigravity', 'current') else ''),
                     engine=None if engine == 'current' else engine)
        return toast('已收到，正在处理。')

    def refusal(self, message_id, text):
        # Network calls never run on the SDK receive loop.
        self.enqueue({'type': 'reply', 'message_id': message_id, 'text': text, 'key': 'refusal'})

    def _workspace_card(self, identity, scope, detail=''):
        view = self.workspace.snapshot(scope, self.routes.get(scope[0]))
        view['detail'] = detail
        return self.enqueue({'type': 'reply', 'message_id': identity, 'key': 'workspace', 'view': view})

    def workspace_command(self, message, engine):
        identity, kind = message['message_id'], message['kind']
        scope = message['chat_id'], message.get('sender_id')
        if not self.workspace or message.get('chat_type') != 'p2p' or not all(scope):
            return self.refusal(identity, '请与机器人私聊使用个人会话工作台。')
        if kind == 'workspace':
            return self._workspace_card(identity, scope)
        if kind == 'workspace_pin_current':
            self.workspace.remember(message, engine, operation='pin')
            return self._dispatch({**message, 'kind': 'status', 'payload': None}, engine)
        shortcut = self.workspace.shortcut(scope, message.get('payload'))
        if not shortcut:
            return self.refusal(identity, '找不到工作台里的这个会话。请发「工作台」刷新后再试。')
        if kind in ('workspace_pin', 'workspace_unpin'):
            detail = self.workspace.pin(scope, shortcut['id'], enabled=kind == 'workspace_pin')
            return self._workspace_card(identity, scope, detail)
        selected = shortcut['engine']
        enabled = {'dsh': self.codex.dsh_enabled, 'codex': self.codex.enabled,
                   'antigravity': self.antigravity.enabled}
        if not enabled.get(selected):
            return self.refusal(identity, '该会话的续聊接入尚未启用。请在 NotifyHub GUI 检查对应 Agent。')
        if self.workspace.is_opening(*scope):
            return self.refusal(identity, '工作台正在切换会话，请等待当前操作完成。')
        self.workspace.remember(message, selected, operation='open')
        self._dispatch({**message, 'kind': 'attach', 'payload': shortcut['session_id']}, selected)

    def _capture_workspace_reply(self, response):
        context = self.workspace.receive(response.get('message_id')) if self.workspace else None
        if not context:
            return response
        scope, engine, operation = context
        view = response.get('view') or {}
        session = view.get('session') or {}
        try:
            if operation == 'open' and not self.workspace.is_current_open(scope, response['message_id']):
                return {**response, 'view': None, 'text': '这次切换已过期。请发「工作台」重新打开会话。'}
            if not session.get('id'):
                if operation == 'open':
                    text = response.get('text') or '暂时无法打开这个原会话。'
                    return {**response, 'view': None, 'text': f'{text} 当前入口未切换。'}
                return response
            if view.get('type') == 'bound':
                self._select_engine(scope[0], engine)
                identity = self.workspace.touch(scope, engine, session)
                return {**response, 'view': {**view, 'workspace_shortcut': identity}}
            if operation == 'pin':
                identity = self.workspace.touch(scope, engine, session)
                detail = self.workspace.pin(scope, identity, enabled=True)
                return {**response, 'key': 'workspace', 'view': {
                    **self.workspace.snapshot(scope, engine), 'detail': detail}}
            return response
        finally:
            if operation == 'open':
                self.workspace.finish_open(scope, response['message_id'])

    def pending_overview(self, message):
        chat, sender = message['chat_id'], message.get('sender_id')
        identity = message['message_id']
        target = self.card_replies.get(identity, identity)
        waiting = self.questions.pending_for(chat, sender) if self.questions else None
        engines = [('codex', self.codex.enabled, self.codex.enqueue),
                   ('dsh', self.codex.dsh_enabled, self.emit),
                   ('antigravity', self.antigravity.enabled, self.antigravity.enqueue)]
        if not any(enabled for _, enabled, _ in engines):
            return self.refusal(identity, '当前没有启用的续聊 Agent。')
        for engine, enabled, send in engines:
            if not enabled:
                continue
            query_id = f'{identity}:pending:{engine}'
            self.targets[query_id] = chat
            self.card_replies[query_id] = target
            if waiting and waiting.turn.engine == engine:
                self.enqueue({'type': 'reply', 'message_id': query_id, 'key': 'question-reminder', 'text': waiting.text()})
            else:
                send({**message, 'type': 'message', 'message_id': query_id, 'kind': 'pending_input', 'payload': None})

    def request_status(self, message):
        identity = message.get('payload') or message.get('parent_id')
        rows = self.requests.lookup(message['chat_id'], message.get('sender_id'), identity) if self.requests else []
        if not rows:
            self.refusal(message['message_id'], '没有查到这条续聊记录。可直接发送「消息状态」查看近期请求。')
            return
        self.enqueue({'type': 'reply', 'message_id': message['message_id'], 'key': 'request-status',
                      'view': {'type': 'request_status', 'requests': [
                          {**row, 'result': bool(row['result']),
                           'session': json.loads(row['session']) if row['session'] else {}}
                          for row in rows]}})

    def saved_result(self, message_id, chat, sender, identity):
        rows = self.requests.lookup(chat, sender, identity) if self.requests else []
        row = next((row for row in rows if row['result']), None)
        if row is None:
            self.refusal(message_id, '没有可读取的已保存结果。可发「消息状态」查看进度。')
            return
        result = json.loads(row['result'])
        view = result.get('view')
        self.enqueue({'type': 'reply', 'message_id': message_id, 'key': 'saved-result',
                      'text': result.get('text', ''), 'view': view})

    def receive_dsh(self, response):
        if response.get('type') == 'progress' and self.requests:
            self.requests.progress(response['request_id'], response['phase'], response.get('session'))
        elif response.get('type') == 'reply':
            if self.requests and response.get('key', '').startswith('dsh-question:'):
                identity = response['message_id']
                route = self.requests.target(identity, 'dsh')
                if not route or route['chat_type'] != 'p2p' or not is_allowed(route['sender'], self.config):
                    return
                self.targets[identity] = route['chat']
                self.requests.progress(identity, 'waiting_input', (response.get('view') or {}).get('session'))
            if (self.requests and response.get('key') == 'result'
                    and self.requests.store_result(response, 'dsh')):
                self.emit({'type': 'delivery', 'request_id': response['message_id'], 'key': 'result', 'status': 'stored'})
                return
            self.enqueue(response, engine='dsh')

    def enqueue(self, response, engine=None):
        if response.get('type') == 'progress' and self.requests:
            identity, phase = response['request_id'], response['phase']
            if phase != 'running' or not self.questions or not self.questions.is_waiting(identity):
                self.requests.progress(identity, phase, response.get('session'))
            return True
        if response.get('type') != 'reply':
            return False
        try:
            response = self._capture_workspace_reply(response)
        except sqlite3.Error as error:
            self.logger.warning('Cannot save Feishu workspace shortcut: %s', error)
        identity, key = response.get('message_id'), response.get('key', '')
        view = response.get('view') or {}
        if self.requests and key == 'result':
            if self.requests.store_result(response, engine):
                return True
            return False
        if self.requests and key in ('accepted', 'uncertain', 'rejected', 'error', 'busy', 'offline', 'blocked', 'reply'):
            phase = {'accepted': 'queued', 'uncertain': 'unknown', 'reply': 'not_submitted'}.get(key, key)
            self.requests.progress(identity, phase, view.get('session'))
        if self.questions and view.get('type') == 'bound' and identity in self.targets:
            selected = view.get('engine', 'dsh').lower()
            self.questions.forget(chat=self.targets[identity], other_than=selected)
        if key != 'refusal' and identity not in self.targets:
            self.logger.warning('native transport rejected reply to an unknown message')
            return False
        try:
            self.outbound.put_nowait(response)
            return True
        except queue.Full:
            self.logger.error('native transport outbound queue full; response not sent')
            self.receipt(response, 'not_sent')
            return False

    def receipt(self, response, status):
        if response.get('key', '').startswith('question'):
            if status != 'delivered' and response['key'].startswith('question:') and self.questions:
                self.questions.forget(message_id=response['message_id'], status='unavailable')
            return
        if response.get('_durable'):
            self.requests.finish_delivery(response['message_id'], status)
        receipt = {'type': 'delivery', 'request_id': response.get('request_id'), 'key': response.get('key'), 'status': status}
        if (response.get('view') or {}).get('engine') == 'Antigravity' and response.get('key') == 'result':
            self.antigravity.receipt(response['message_id'], status)
        elif response.get('request_id') in self.codex.data['requests']:
            self.codex.enqueue(receipt)
        else:
            self.emit(receipt)

    def _help_logo(self, app):
        if self.help_image_key is None and time.monotonic() >= self.help_image_retry_at:
            try:
                self.help_image_key = feishu_app.help_logo_key(app)
            except (OSError, ValueError, feishu_app.FeishuAppError):
                self.help_image_retry_at = time.monotonic() + 60
                self.logger.info('NotifyHub help card logo is unavailable')
        return self.help_image_key

    def _action_value(self, chat_id, view):
        engine = view.get('engine', 'dsh').lower()
        return lambda kind, payload, selected=engine: self.actions.sign(chat_id, kind, payload, engine=selected)

    def _answer_card(self, chat_id, payload):
        if not isinstance(payload, str):
            return None
        answer_id, _, page_number = payload.rpartition(':')
        try:
            page = int(page_number)
        except ValueError:
            return None
        answer = self.actions.get_answer(chat_id, answer_id)
        if answer is None:
            return None
        view, pages = answer
        action_value = self._action_value(chat_id, view)
        if page == -1:
            return build_native_card(view, self.answer_limit, action_value, answer_id=answer_id)
        if 0 <= page < len(pages):
            return build_full_answer_card(view, pages, page, answer_id, action_value)
        return None

    def _persist_antigravity(self, response, request):
        if request.get('app_id') == self.antigravity.app_id:
            self.requests.register({'message_id': response['message_id'], 'chat_id': response['chat_id'],
                                    'sender_id': request.get('sender_id'), 'chat_type': 'p2p'}, 'antigravity')
        return self.requests.store_result(response, 'antigravity')

    def _health(self):
        if not self.requests or time.monotonic() < self.next_health:
            return
        self.next_health = time.monotonic() + 5
        self.requests.health({
            'gateway': time.time(), 'feishu': self.listener.last_frame_wall,
            'callback': self.last_callback, 'dsh_connected': self.dsh_connected(),
            'antigravity': sidecar_heartbeat() if self.antigravity.enabled else 0,
            'codex_ok': self.codex.rpc_ok, 'codex_checked': self.codex.rpc_checked,
            'questions': self.questions is not None,
        })

    def _ready_result(self):
        if not self.requests:
            return None
        if self.antigravity.enabled and self.next_antigravity_check <= time.monotonic():
            self.next_antigravity_check = time.monotonic() + 2
            try:
                self.antigravity.reconcile()
                self.antigravity.take_result(self.targets, persist=self._persist_antigravity)
            except (OSError, ValueError, KeyError, sqlite3.Error) as error:
                self.logger.warning('Antigravity result check failed: %s', error)
        claimed = self.requests.claim_result()
        if not claimed:
            return None
        row, response = claimed
        if not is_allowed(row['sender'], self.config) or not row['id'].startswith('om_'):
            self.requests.finish_delivery(row['id'], 'not_sent')
            return None
        return {**response, 'chat_id': row['chat'], '_durable': True}

    def _send_loop(self):
        while True:
            if self.buttons_enabled and (not self.requests or
                                         self.listener.last_frame_wall and time.monotonic() - self.listener.last_frame_at < 300):
                self.notification_answers.heartbeat()
            try:
                self._health()
                response = self._ready_result()
                if response is None:
                    response = self.outbound.get(timeout=2)
            except queue.Empty:
                self.actions.prune_answers()
                if self.requests:
                    continue
                try:
                    response = self.antigravity.take_result(self.targets)
                except (OSError, ValueError) as error:
                    self.logger.warning('Antigravity result check failed: %s', error)
                    continue
                if response is None:
                    continue
            except (OSError, ValueError, sqlite3.Error) as error:
                self.logger.warning('Cannot recover continuation results: %s', error)
                time.sleep(2)
                continue
            status = 'unknown'
            try:
                app = self.config['channels']['feishu_app']
                text = str(response.get('text', ''))
                limit = self.answer_limit
                if len(text) > limit and not response.get('key', '').startswith('question'):
                    text = text[:limit] + '\n（内容截断，完整结果见桌面原会话）'
                message_id = response['message_id']
                target = self.card_replies.get(message_id, message_id)
                key = response.get('key', 'reply')
                if message_id in self.card_replies:
                    key += ':' + message_id
                if response.get('view'):
                    view = response['view']
                    if response.get('_durable'):
                        view = {**view, 'request_id': message_id}
                    action_value = None
                    answer_id = None
                    if self.buttons_enabled:
                        chat_id = response.get('chat_id') or self.targets[message_id]
                        action_value = self._action_value(chat_id, view)
                        if view.get('type') in ('result', 'latest_answer') and view.get('answer_complete', True):
                            answer = str(view.get('text') or '')
                            if answer.strip():
                                answer_id = message_id
                                self.actions.remember_answer(chat_id, answer_id, {**view, 'text': answer}, answer_pages(answer))
                    logo_key = self._help_logo(app) if view.get('type') == 'help' else None
                    card = build_native_card(view, max_chars=limit, action_value=action_value,
                                             logo_key=logo_key, answer_id=answer_id)
                    feishu_app.reply_card(target, card, app, dedupe_key=key)
                else:
                    feishu_app.reply_text(target, text, app, dedupe_key=key)
            except Exception as error:
                # No blind retries or legacy outbox: a timeout may mean delivered.
                self.logger.warning('native reply outcome unconfirmed: %s', error)
            else:
                self.logger.info('native reply delivered message_id=%s key=%s', response['message_id'], response.get('key', 'reply'))
                status = 'delivered'
            try:
                self.receipt(response, status)
            except (OSError, ValueError, sqlite3.Error) as error:
                self.logger.warning('cannot record native delivery outcome: %s', error)


def cmd_native_transport(args):
    config = load_config(args.config)
    if config.get('bridge', {}).get('gateway_enabled'):
        from .gateway import run_dsh_client
        return run_dsh_client(config, config_file=args.config)
    settings = config.get('bridge') or {}
    if not settings.get('enabled') or not settings.get('allow_open_ids'):
        raise SystemExit('native bridge requires bridge.enabled=true and a nonempty allow_open_ids')
    logger = get_logger(config.get('log_path', ''), getattr(args, 'verbose', False))
    lock = _acquire_instance_lock(settings)
    stdout = sys.stdout
    write_lock = threading.Lock()
    def emit(value):
        with write_lock:
            stdout.write('NHBRIDGE:' + json.dumps(clean(value), ensure_ascii=False) + '\n')
            stdout.flush()
    transport = NativeTransport(config, logger, emit)
    emit({'type': 'ready'})
    # Do not subscribe until the host has loaded its durable ledger.
    handshake = sys.stdin.readline()
    if not handshake or json.loads(handshake).get('type') != 'ready':
        return 1
    transport.dsh_connected = lambda: True
    emit({'type': 'sync_results'})
    transport.worker.start()
    transport.codex.start()
    transport.listener.start()
    try:
        for line in sys.stdin:
            try:
                transport.receive_dsh(json.loads(line))
            except (ValueError, TypeError) as error:
                logger.warning('invalid native bridge frame: %s', error)
    finally:
        transport.codex.close()
        lock.close()
    return 0
