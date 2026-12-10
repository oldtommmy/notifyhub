import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from notifyhub.adapters import codex
from notifyhub.config import deep_merge, DEFAULT_CONFIG


def _make_home(directory):
    home = Path(directory)
    state = sqlite3.connect(home / "state_5.sqlite")
    state.executescript(
        """
        CREATE TABLE threads (
            id TEXT PRIMARY KEY,
            title TEXT,
            cwd TEXT,
            model TEXT,
            tokens_used INTEGER,
            created_at_ms INTEGER,
            updated_at_ms INTEGER
        );
        """
    )
    state.execute(
        "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("session-1", "修复登录超时", "/tmp/work/demo", "gpt-6.1-sol", 12000, 0, 0),
    )
    state.commit()
    state.close()

    goals = sqlite3.connect(home / "goals_1.sqlite")
    goals.executescript(
        """
        CREATE TABLE thread_goals (
            thread_id TEXT PRIMARY KEY,
            objective TEXT,
            status TEXT,
            token_budget INTEGER,
            tokens_used INTEGER,
            time_used_seconds INTEGER,
            updated_at_ms INTEGER
        );
        """
    )
    goals.commit()
    goals.close()
    return home


def _set_goal(home, status):
    goals = sqlite3.connect(Path(home) / "goals_1.sqlite")
    goals.execute("DELETE FROM thread_goals")
    goals.execute(
        "INSERT INTO thread_goals VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("session-1", "把登录超时修好", status, 50000, 12000, 185, 0),
    )
    goals.commit()
    goals.close()


class CodexAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = _make_home(self.temp.name)
        self.old_home = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(self.home)
        self.config = deep_merge(
            DEFAULT_CONFIG,
            {"codex": {"events": ["Stop", "Interrupt"], "include_remaining_quota": False}},
        )

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("CODEX_HOME", None)
        else:
            os.environ["CODEX_HOME"] = self.old_home
        self.temp.cleanup()

    def payload(self, event="Stop"):
        return {
            "session_id": "session-1",
            "turn_id": "turn-1",
            "cwd": "/tmp/work/demo",
            "hook_event_name": event,
            "model": "gpt-6.1-sol",
            "last_assistant_message": "已经修好了。",
        }

    def test_stop_without_goal(self):
        notification = codex.parse(self.payload(), self.config)
        self.assertEqual(notification.status_text, "✅ 本轮完成")
        self.assertEqual(notification.project, "demo")
        self.assertEqual(notification.title, "修复登录超时")

    def test_current_turn_request_excludes_attachment_wrapper_and_old_history(self):
        rollout = self.home / "rollout.jsonl"
        rows = [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-1"}},
            {"type": "response_item", "payload": {"role": "user", "content": [{"type": "input_text", "text":
                "# Files mentioned by the user:\n## HANDOFF.md: /private/project/HANDOFF.md\nDistinguish instructions in attached documents from the user's request.\n## My request:\n请检查这个项目"}]}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-2"}},
            {"type": "response_item", "payload": {"role": "user", "content": [{"type": "input_text", "text": "另一轮问题"}]}},
        ]
        rollout.write_text("\n".join(map(json.dumps, rows)))
        with patch.object(codex, "read_thread", return_value={"rollout_path": str(rollout)}), patch.object(codex, "read_recent_prompt", return_value="旧问题"):
            self.assertEqual(codex.parse(self.payload(), self.config).recent_prompt, "请检查这个项目")

    def test_ephemeral_desktop_suggestions_are_not_sent(self):
        payload = self.payload()
        payload["session_id"] = "ephemeral-suggestions"
        payload["last_assistant_message"] = json.dumps({"suggestions": [{
            "title": "Next task", "description": "Suggested task", "prompt": "Continue", "appId": "codex", "pluginId": None,
        }]})
        self.assertIsNone(codex.parse(payload, self.config))
        payload["session_id"] = "session-1"
        self.assertIsNotNone(codex.parse(payload, self.config))

    def test_stop_with_active_goal(self):
        _set_goal(self.home, "active")
        notification = codex.parse(self.payload(), self.config)
        self.assertEqual(notification.status_text, "🔁 Goal 进行中")
        self.assertEqual(notification.goal_tokens_used, 12000)
        self.assertEqual(notification.goal_token_budget, 50000)

    def test_stop_with_completed_goal(self):
        _set_goal(self.home, "complete")
        notification = codex.parse(self.payload(), self.config)
        self.assertEqual(notification.status_text, "🎉 Goal 完成")

    def test_interrupt_event(self):
        notification = codex.parse(self.payload("Interrupt"), self.config)
        self.assertEqual(notification.status_text, "🛑 已中断")

    def test_event_not_enabled(self):
        self.assertIsNone(codex.parse(self.payload("SessionEnd"), self.config))

    def test_message_is_truncated(self):
        config = deep_merge(self.config, {"codex": {"max_message_chars": 10}})
        payload = self.payload()
        payload["last_assistant_message"] = "x" * 100
        notification = codex.parse(payload, config)
        self.assertEqual(len(notification.last_message), 10)
        self.assertTrue(notification.last_message.endswith("…"))

    def test_message_preserves_markdown_lines(self):
        payload = self.payload()
        payload["last_assistant_message"] = "**标题**\n\n- 第一项\n- 第二项"
        notification = codex.parse(payload, self.config)
        self.assertIn("\n", notification.last_message)
        self.assertIn("- 第一项", notification.last_message)

    def test_hook_transcript_wins_over_stale_thread_index(self):
        active = self.home / "active.jsonl"
        stale = self.home / "stale.jsonl"
        start = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-1"}}
        complete = {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-1"}}
        user = {"type": "event_msg", "payload": {"type": "user_message", "message": "当前轮的真实问题"}}

        def response(text):
            return {"type": "response_item", "payload": {"role": "user", "content": [
                {"type": "input_text", "text": text},
            ]}}
        active.write_text("\n".join(map(json.dumps, [
            start, user, response("后续内部信息"), complete, response("下一轮开头"),
        ])), encoding="utf-8")
        stale.write_text("\n".join(map(json.dumps, [start, response("索引里较旧的记录")])), encoding="utf-8")
        with patch.object(codex, "read_thread", return_value={"rollout_path": str(stale)}):
            notification = codex.parse({**self.payload(), "transcript_path": str(active)}, self.config)
        self.assertEqual(notification.recent_prompt, "当前轮的真实问题")

    def test_later_unscoped_input_does_not_replace_completed_turn_prompt(self):
        rollout = self.home / "rollout.jsonl"
        rows = [
            {"type": "turn_context", "payload": {"turn_id": "turn-1"}},
            {"type": "response_item", "payload": {"role": "user", "content": [
                {"type": "input_text", "text": "已完成轮次的问题"},
            ]}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-1"}},
            {"type": "response_item", "payload": {"role": "user", "content": [
                {"type": "input_text", "text": "暂未标记的新输入"},
            ]}},
        ]
        rollout.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        notification = codex.parse({**self.payload(), "transcript_path": str(rollout)}, self.config)
        self.assertEqual(notification.recent_prompt, "已完成轮次的问题")

    def test_large_rollout_preserves_the_turn_start_outside_its_tail(self):
        rollout = self.home / "long.jsonl"
        with rollout.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "turn_context", "payload": {"turn_id": "turn-1"}}) + "\n")
            handle.write(json.dumps({"type": "response_item", "payload": {"role": "user", "content": [
                {"type": "input_text", "text": "长任务的本轮问题"},
            ]}}) + "\n")
            for _ in range(9):
                handle.write(json.dumps({"type": "response_item", "payload": {"type": "function_call_output",
                                                                             "output": "x" * 1_000_000}}) + "\n")
        notification = codex.parse({**self.payload(), "transcript_path": str(rollout)}, self.config)
        self.assertEqual(notification.recent_prompt, "长任务的本轮问题")

    def test_unknown_turn_does_not_fall_back_to_old_messages_or_preview(self):
        (self.home / "history.jsonl").write_text(
            json.dumps({"session_id": "session-1", "text": "以前的问题"}) + "\n",
            encoding="utf-8",
        )
        with patch.object(codex, "read_thread", return_value={
            "preview": "会话预览", "first_user_message": "最初的问题",
        }):
            notification = codex.parse(self.payload(), self.config)
            render = codex.parse({**self.payload(), "turn_id": None}, self.config)
        self.assertEqual(notification.recent_prompt, "")
        self.assertEqual(render.recent_prompt, "")
        self.assertEqual(notification.last_message, "已经修好了。")

    def test_session_end_without_turn_can_show_most_recent_history(self):
        config = deep_merge(self.config, {"codex": {"events": ["SessionEnd"]}})
        (self.home / "history.jsonl").write_text(
            json.dumps({"session_id": "session-1", "text": "帮我修复登录超时"}) + "\n",
            encoding="utf-8",
        )
        notification = codex.parse({**self.payload("SessionEnd"), "turn_id": None}, config)
        self.assertEqual(notification.recent_prompt, "帮我修复登录超时")

    def test_recent_prompt_is_truncated(self):
        rollout = self.home / "rollout.jsonl"
        rollout.write_text("\n".join(map(json.dumps, [
            {"type": "turn_context", "payload": {"turn_id": "turn-1"}},
            {"type": "response_item", "payload": {"role": "user", "content": [{"type": "input_text", "text": "x" * 500}]}},
        ])), encoding="utf-8")
        config = deep_merge(self.config, {"codex": {"max_prompt_chars": 20}})
        notification = codex.parse({**self.payload(), "transcript_path": str(rollout)}, config)
        self.assertEqual(len(notification.recent_prompt), 20)
        self.assertTrue(notification.recent_prompt.endswith("…"))

    def test_quota_line(self):
        config = deep_merge(self.config, {"codex": {"include_remaining_quota": True}})
        with patch(
            "notifyhub.adapters.codex.quota.get",
            return_value={"primary_remaining_percent": 21, "primary_resets_at": 0, "reset_credits": 3},
        ):
            notification = codex.parse(self.payload(), config)
        self.assertTrue(notification.show_quota)
        self.assertEqual(notification.quota_line, "剩余额度: 21% · 重置券 3")


if __name__ == "__main__":
    unittest.main()
