import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from notifyhub.native_cards import build_native_card
from notifyhub.native_transport import NativeTransport
from notifyhub.session_workspace import FAVORITE_LIMIT


class SessionWorkspaceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        mock_home = patch.object(Path, 'home', return_value=folder)
        mock_home.start()
        self.addCleanup(mock_home.stop)
        self.config = {'channels': {'feishu_app': {'app_id': 'test-app'}},
                       'bridge': {'codex_enabled': True, 'antigravity_enabled': True,
                                  'allow_open_ids': ['owner', 'another']}}
        self.emit = Mock()
        self.chat = {'chat_id': 'chat', 'sender_id': 'owner', 'chat_type': 'p2p'}
        self.scope = 'chat', 'owner'
        self.transport = self.gateway()

    def gateway(self):
        return NativeTransport(self.config, logging.getLogger(__name__), self.emit)

    def task(self, text, identity, transport=None, **overrides):
        (transport or self.transport).inbound(kind='task', payload=['dsh', text],
                                               message_id=identity, **{**self.chat, **overrides})

    def bound(self, identity, engine, session='desktop', title='论文推进'):
        message = {'type': 'reply', 'message_id': identity, 'key': 'reply',
                   'view': {'type': 'bound', 'engine': engine, 'session': {
                       'id': session, 'title': title, 'project': 'research'}}}
        self.transport.enqueue(message)
        return self.transport.outbound.get_nowait()['view']

    def card(self, view):
        return build_native_card(view, action_value=lambda kind, payload, engine='dsh': (
            self.transport.actions.sign('chat', kind, payload, engine)))

    def click(self, action, sender='owner'):
        return self.transport.handle_card_action(NS(event=NS(
            operator=NS(open_id=sender), context=NS(open_chat_id='chat', open_message_id='card'),
            action=NS(value=action),
        )))

    def test_pins_and_recents_survive_gateway_restart(self):
        with patch.object(self.transport.codex, 'enqueue') as backend:
            self.transport.inbound(kind='attach', payload='desktop', engine='codex',
                                   message_id='bind', **self.chat)
        backend.assert_called_once()
        bound = self.bound('bind', 'Codex')
        actions = [button for row in self.card(bound)['elements'] for button in row.get('actions', [])]
        pin = next(button['value'] for button in actions if button['text']['content'] == '收藏此会话')
        self.assertEqual(self.click(pin).toast.type, 'info')
        after_pin = self.transport.outbound.get_nowait()['view']
        self.assertEqual(after_pin['favorites'][0]['title'], '论文推进')
        self.assertFalse(after_pin['recent'])
        restarted = self.gateway()
        self.task('工作台', 'desk', transport=restarted)
        view = restarted.outbound.get_nowait()['view']
        self.assertEqual(view['favorites'][0]['engine'], 'codex')
        self.assertEqual(view['current'], view['favorites'][0]['id'])
        serialized = json.dumps(self.card(view), ensure_ascii=False)
        self.assertIn('Codex · research', serialized)
        self.assertIn('取消收藏', serialized)
        self.assertNotIn('desktop', serialized)

    def test_failed_open_leaves_previous_engine_and_blocks_prompt_until_ack(self):
        starred = self.transport.workspace.touch(self.scope, 'antigravity', {'id': 'stored', 'title': 'AGY'})
        self.transport.routes['chat'] = 'codex'
        self.task('工作台', 'desk')
        self.transport.outbound.get_nowait()
        with patch.object(self.transport.antigravity, 'enqueue') as agy, \
                patch.object(self.transport.codex, 'enqueue') as codex:
            self.task('打开 1', 'choose')
            self.assertEqual(agy.call_args.args[0]['kind'], 'attach')
            self.assertEqual(agy.call_args.args[0]['payload'], 'stored')
            self.assertEqual(self.transport.routes['chat'], 'codex')
            self.task('应当等待切换确认', 'blocked')
            self.assertIn('正在切换', self.transport.outbound.get_nowait()['text'])
            codex.assert_not_called()

            self.transport.enqueue({'type': 'reply', 'message_id': 'choose', 'key': 'reply', 'text': '找不到会话。'})
            self.assertIn('当前入口未切换', self.transport.outbound.get_nowait()['text'])
            self.assertEqual(self.transport.routes['chat'], 'codex')
            self.task('重新测试原会话', 'after-error')
            self.assertEqual(codex.call_args.args[0]['kind'], 'task')

            action = self.transport.actions.sign('chat', 'workspace_open', starred, 'current')
            self.click(action)
            request = agy.call_args.args[0]
            self.assertEqual(request['kind'], 'attach')
            bound = self.bound(request['message_id'], 'Antigravity', session='stored')
            self.assertEqual(bound['workspace_shortcut'], starred)
            self.assertEqual(self.transport.routes['chat'], 'antigravity')
            self.task('切换成功后的消息', 'after-success')
            self.assertEqual(agy.call_args.args[0]['kind'], 'task')

    def test_workspace_is_private_and_a_card_does_not_grant_another_users_shortcut(self):
        shortcut = self.transport.workspace.touch(self.scope, 'dsh', {'id': 'secret-session', 'title': '个人标题'})
        self.task('工作台', 'group', chat_type='group')
        self.assertIn('私聊', self.transport.outbound.get_nowait()['text'])
        self.task('工作台', 'owner-desk')
        self.transport.outbound.get_nowait()
        action = self.transport.actions.sign('chat', 'workspace_open', shortcut, 'current')
        self.click(action, sender='another')
        self.assertIn('找不到', self.transport.outbound.get_nowait()['text'])
        self.emit.assert_not_called()

    def test_numbered_selection_expires_and_cannot_act_on_another_listing(self):
        self.transport.workspace.touch(self.scope, 'dsh', {'id': 'one', 'title': '较早'})
        self.task('工作台', 'desk')
        self.transport.outbound.get_nowait()
        self.transport.workspace.touch(self.scope, 'dsh', {'id': 'two', 'title': '刚打开'})
        self.task('打开 1', 'select')
        self.assertEqual(self.emit.call_args.args[0]['payload'], 'one')
        self.bound('select', 'DeepSeek Harness', session='one')
        self.transport.workspace.selections[self.scope] = ([], 0)
        self.task('打开 1', 'expired')
        self.assertIn('刷新', self.transport.outbound.get_nowait()['text'])
        self.assertEqual(self.emit.call_count, 1)

    def test_a_normal_open_request_still_reaches_the_active_agent(self):
        self.transport.routes['chat'] = 'dsh'
        self.task('打开 论文文件检查一遍', 'normal-message')
        self.assertEqual(self.emit.call_args.args[0]['kind'], 'task')
        self.assertEqual(self.emit.call_args.args[0]['payload'], ['dsh', '打开 论文文件检查一遍'])

    def test_pin_current_without_buttons_uses_live_binding_and_does_not_evict_favorites(self):
        self.transport.buttons_enabled = False
        for index in range(FAVORITE_LIMIT - 1):
            identity = self.transport.workspace.touch(self.scope, 'codex', {'id': str(index), 'title': str(index)})
            self.transport.workspace.pin(self.scope, identity, enabled=True)
        self.transport.routes['chat'] = 'dsh'
        self.task('收藏当前', 'pin')
        self.assertEqual(self.emit.call_args.args[0]['kind'], 'status')
        self.transport.receive_dsh({'type': 'reply', 'message_id': 'pin', 'key': 'reply',
                                    'view': {'type': 'status', 'session': {'id': 'old', 'title': '早已绑定'}}})
        view = self.transport.outbound.get_nowait()['view']
        self.assertEqual(len(view['favorites']), FAVORITE_LIMIT)
        self.assertEqual(view['favorites'][0]['title'], '早已绑定')
        self.assertNotIn('button', json.dumps(build_native_card(view), ensure_ascii=False))

        identity = self.transport.workspace.touch(self.scope, 'dsh', {'id': 'extra'})
        self.assertIn('请先取消', self.transport.workspace.pin(self.scope, identity, enabled=True))
        self.task('取消收藏 1', 'unpin')
        view = self.transport.outbound.get_nowait()['view']
        self.assertEqual(len(view['favorites']), FAVORITE_LIMIT - 1)
        self.assertTrue(any(item['title'] == '早已绑定' for item in view['recent']))
