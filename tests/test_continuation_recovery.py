from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from notifyhub import antigravity_bridge as agy
from notifyhub.antigravity_install import disable_completion_notification
from notifyhub.adapters.antigravity import session_summaries
from notifyhub.channels import feishu_app
from notifyhub.codex_bridge import owns_hook_turn
from notifyhub.codex_rpc import CodexRpcError, CodexRpcRejected
from notifyhub.config import load_config, save_config
from notifyhub.continuation_state import read_health
from notifyhub.gateway_install import _task_xml
from notifyhub.native_cards import build_native_card
from notifyhub.native_transport import NativeTransport


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        home = patch.object(Path, 'home', return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        self.config = {
            'bridge': {'allow_open_ids': ['owner'], 'codex_enabled': True,
                       'codex_ledger_path': str(self.home / 'codex.json')},
            'channels': {'feishu_app': {'app_id': 'bot', 'app_secret': 'fixture'}},
        }
        self.chat = {'chat_id': 'chat', 'sender_id': 'owner', 'chat_type': 'p2p'}
        self.emit = Mock()

    def transport(self):
        return NativeTransport(self.config, logging.getLogger(__name__), self.emit)

    def drain(self, transport, network_error=None):
        with patch.object(transport.outbound, 'get', side_effect=StopIteration), \
                patch.object(feishu_app, 'reply_card', side_effect=network_error) as sent:
            with self.assertRaises(StopIteration):
                transport._send_loop()
        return sent

    def test_codex_restart_finds_exact_turn_and_sends_without_replaying_input(self):
        original = self.transport()
        rpc = Mock()
        meta = {'id': 'thread', 'name': 'Test chat'}
        rpc.call.side_effect = [
            {'thread': meta}, {'queuedSubmission': {'id': 'queue'}},
        ]
        original.codex.rpc = rpc
        original.codex.data['bindings']['chat'] = 'thread'
        message = {'type': 'message', 'kind': 'task', 'payload': ['codex', 'test'],
                   'message_id': 'om_codex', **self.chat}
        original.requests.register(message, 'codex')
        original.targets['om_codex'] = 'chat'
        original.codex.handle(message)
        request = original.codex.data['requests']['om_codex']
        self.assertEqual(request['state'], 'queued')
        self.assertEqual(rpc.call.call_count, 2)

        restarted = self.transport()
        restarted.codex.rpc = Mock()
        restarted.codex.rpc.call.return_value = {'data': [
            {'id': 'wrong', 'completedAt': 2, 'status': 'completed', 'items': [
                {'type': 'userMessage', 'clientId': 'desktop'}, {'type': 'agentMessage', 'text': 'wrong answer'}]},
            {'id': 'remote', 'completedAt': 1, 'status': 'completed', 'items': [
                {'type': 'userMessage', 'clientId': request['client_id']}, {'type': 'agentMessage', 'text': 'correct answer'}]},
        ]}
        restarted.codex.poll()
        restarted.codex.poll()
        self.assertFalse(restarted.targets)
        self.assertEqual(restarted.codex.rpc.call.call_args.args[0], 'thread/turns/list')
        # Both the adapter and send worker may restart before their first send.
        third = self.transport()
        sent = self.drain(third)
        sent.assert_called_once()
        self.assertEqual(sent.call_args.args[0], 'om_codex')
        self.assertIn('correct answer', json.dumps(sent.call_args.args[1]))
        self.assertEqual(read_health('bot')['last_result']['delivery'], 'delivered')
        self.drain(self.transport()).assert_not_called()

        hook = {'hook_event_name': 'Stop', 'session_id': 'thread', 'turn_id': 'remote'}
        self.assertTrue(owns_hook_turn(hook, self.config, None))
        self.assertFalse(owns_hook_turn({**hook, 'turn_id': 'wrong'}, self.config, None))

    def test_dsh_can_offer_saved_result_to_empty_gateway_and_uncertain_send_is_not_repeated(self):
        first = self.transport()
        first.requests.register({'message_id': 'om_dsh', **self.chat}, 'dsh')
        restarted = self.transport()
        response = {'type': 'reply', 'message_id': 'om_dsh', 'request_id': 'om_dsh', 'key': 'result',
                    'view': {'type': 'result', 'text': 'saved reply'}}
        restarted.receive_dsh(response)
        restarted.receive_dsh(response)
        self.assertEqual(self.emit.call_args.args[0]['status'], 'stored')
        self.drain(restarted, feishu_app.AmbiguousSendError('fixture timeout')).assert_called_once()
        self.assertEqual(restarted.requests.lookup('chat', 'owner')[0]['delivery'], 'unknown')
        self.drain(self.transport()).assert_not_called()

        restarted.targets['status'] = 'chat'
        restarted.request_status({'message_id': 'status', **self.chat})
        # Inspect the same user-facing card built by the worker.
        view = restarted.outbound.get_nowait()['view']
        card = build_native_card(view, action_value=lambda kind, payload, engine: {'kind': kind, 'id': payload})
        self.assertIn('送达待确认', json.dumps(card, ensure_ascii=False))
        self.assertIn('查看已保存回答', json.dumps(card, ensure_ascii=False))
        restarted.saved_result('status', 'chat', 'other', 'om_dsh')
        self.assertEqual(restarted.outbound.get_nowait()['key'], 'refusal')
        restarted.saved_result('status', 'chat', 'owner', 'om_dsh')
        self.assertEqual(restarted.outbound.get_nowait()['view']['text'], 'saved reply')

    def test_attempt_interrupted_after_claim_stays_visible_without_retry(self):
        first = self.transport()
        first.requests.register({'message_id': 'om_dsh', **self.chat}, 'dsh')
        first.requests.store_result({'message_id': 'om_dsh', 'text': 'answer'}, 'dsh')
        self.assertIsNotNone(first.requests.claim_result())
        restarted = self.transport()
        self.assertEqual(restarted.requests.lookup('chat', 'owner')[0]['delivery'], 'unknown')
        self.assertIsNone(restarted.requests.claim_result())

    def test_codex_failed_read_reconnects_and_does_not_block_another_request(self):
        transport = self.transport()
        bridge = transport.codex
        transport.requests.register({'message_id': 'om_ok', **self.chat}, 'codex')
        for suffix in ('broken', 'ok'):
            bridge.data['requests'][f'om_{suffix}'] = {
                'message_id': f'om_{suffix}', 'thread': suffix, 'client_id': suffix, 'state': 'queued',
                'created_at': time.time(), 'session': {'id': suffix},
            }
        lost = Mock()
        lost.call.side_effect = CodexRpcError('lost')
        healthy = Mock()
        healthy.call.return_value = {'data': [{'id': 'correct', 'completedAt': 1, 'status': 'completed',
                                               'items': [{'type': 'userMessage', 'clientId': 'ok'}]}]}
        bridge.rpc, bridge.rpc_factory = lost, Mock(return_value=healthy)
        bridge.poll()
        lost.close.assert_called_once()
        self.assertEqual(healthy.call.call_args.args[1]['threadId'], 'ok')
        self.assertEqual(bridge.data['requests']['om_ok']['state'], 'finished')
        self.assertEqual(bridge.data['requests']['om_broken']['state'], 'queued')

    def test_stop_before_next_poll_uses_exact_correlation(self):
        data = {'bindings': {}, 'requests': {'om_1': {'thread': 'thread', 'state': 'queued', 'client_id': 'phone'}}}
        Path(self.config['bridge']['codex_ledger_path']).write_text(json.dumps(data), encoding='utf-8')
        with patch('notifyhub.codex_bridge.CodexRpc') as factory:
            factory.return_value.call.return_value = {'data': [
                {'id': 'phone-turn', 'items': [{'type': 'userMessage', 'clientId': 'phone'}]},
                {'id': 'desktop-turn', 'items': [{'type': 'userMessage', 'clientId': 'desktop'}]},
            ]}
            hook = {'hook_event_name': 'Stop', 'session_id': 'thread'}
            self.assertTrue(owns_hook_turn({**hook, 'turn_id': 'phone-turn'}, self.config, None))
            self.assertFalse(owns_hook_turn({**hook, 'turn_id': 'desktop-turn'}, self.config, None))
            factory.return_value.call.side_effect = CodexRpcRejected('not available')
            self.assertFalse(owns_hook_turn({**hook, 'turn_id': 'phone-turn'}, self.config, None))

    def test_antigravity_recovers_only_after_host_confirms_end(self):
        self.config['bridge']['antigravity_enabled'] = True
        transport = self.transport()
        stamp = datetime.now(timezone.utc).isoformat()
        rows = [
            {'type': 'SYSTEM_MESSAGE', 'content': '[Message] content=你好', 'step_index': 1},
            {'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '这一轮的回答', 'step_index': 2, 'created_at': stamp},
        ]
        with agy.ledger() as data:
            data['sessions']['original'] = {'id': 'original', 'title': 'Original'}
            data['requests']['om_agy'] = {
                'id': 'om_agy', 'session': 'original', 'state': 'submitted', 'created': time.time(),
                'baseline_step': 0, 'input_hash': hashlib.sha256('你好'.encode()).hexdigest(),
                'chat_id': 'chat', 'sender_id': 'owner', 'app_id': 'bot',
            }
        with patch.object(agy, '_read_events', return_value=rows), patch.object(agy, 'session_metadata') as metadata:
            metadata.return_value = {'status': 'CASCADE_RUN_STATUS_RUNNING', 'step_count': 3, 'last_modified_time': stamp}
            transport.antigravity.reconcile()
            self.assertIsNone(transport.antigravity.take_result({}))
            transport.antigravity.next_reconcile = 0
            metadata.return_value['status'] = 'CASCADE_RUN_STATUS_IDLE'
            sent = self.drain(transport)
        sent.assert_called_once()
        self.assertIn('这一轮的回答', json.dumps(sent.call_args.args[1], ensure_ascii=False))
        self.drain(self.transport()).assert_not_called()

    def test_antigravity_history_indexes_sessions_without_a_stop_hook_and_skips_children(self):
        path = self.home / '.gemini/antigravity/conversation_summaries.db'
        path.parent.mkdir(parents=True)
        db = sqlite3.connect(path)
        try:
            db.execute('CREATE TABLE conversation_summaries (conversation_id, title, last_modified_time, parent_conversation_id)')
            db.executemany('INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)', [
                ('older', 'History one', '2026-11-01', None),
                ('newer', 'History two', '2026-11-02', None),
                ('child', 'History child', '2026-11-03', 'newer'),
            ])
            db.commit()
        finally:
            db.close()
        self.assertEqual([row['conversation_id'] for row in session_summaries('history', 10, 0)], ['newer', 'older'])
        self.assertEqual([row['conversation_id'] for row in session_summaries('two', 10, 0)], ['newer'])

    def test_pending_overview_reads_each_enabled_engine_without_changing_binding(self):
        self.config['bridge']['antigravity_enabled'] = True
        transport = self.transport()
        transport.routes['chat'] = 'codex'
        with patch.object(transport.codex, 'enqueue') as codex, patch.object(transport.antigravity, 'enqueue') as antigravity:
            transport.inbound(kind='agent', payload=['dsh', '待回复总览'], message_id='om_overview', **self.chat)
            frames = [codex.call_args.args[0], self.emit.call_args.args[0], antigravity.call_args.args[0]]
        self.assertEqual({frame['kind'] for frame in frames}, {'pending_input'})
        self.assertEqual({frame['sender_id'] for frame in frames}, {'owner'})
        self.assertEqual([transport.card_replies[frame['message_id']] for frame in frames], ['om_overview'] * 3)
        self.assertEqual(transport.routes['chat'], 'codex')

    def test_removing_antigravity_notifications_keeps_continuation_configuration(self):
        local = self.home / 'config.json'
        gateway = self.home / 'gateway.json'
        save_config({'antigravity': {'enabled': True, 'track_sessions': True}}, local)
        save_config({'bridge': {'enabled': True, 'antigravity_enabled': True}}, gateway)
        self.assertTrue(disable_completion_notification(local))
        self.assertFalse(load_config(local)['antigravity']['enabled'])
        self.assertTrue(load_config(local)['antigravity']['track_sessions'])
        self.assertTrue(load_config(gateway)['bridge']['antigravity_enabled'])

    def test_windows_logon_task_is_per_user_and_restarts_after_failure(self):
        root = ET.fromstring(ET.tostring(_task_xml('S-1-5-21-10', r'C:\Local Tools\pythonw.exe',
                                                 r'C:\Local Tools\gateway.json').getroot()))
        ns = {'t': 'http://schemas.microsoft.com/windows/2004/02/mit/task'}
        self.assertEqual(root.findtext('.//t:LogonTrigger/t:UserId', namespaces=ns), 'S-1-5-21-10')
        self.assertEqual(root.findtext('.//t:Principal/t:LogonType', namespaces=ns), 'InteractiveToken')
        self.assertEqual(root.findtext('.//t:RestartOnFailure/t:Count', namespaces=ns), '3')
        self.assertIn(r'"C:\Local Tools\gateway.json"', root.findtext('.//t:Arguments', namespaces=ns))
