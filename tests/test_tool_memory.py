"""Offline regression tests for single-model tool turns."""

from unittest import TestCase
from unittest.mock import patch

from hydra_code.clients.base import ToolCall
from hydra_code.memory import ConversationMemory, MessageType


class ToolMemoryTests(TestCase):
    def setUp(self):
        encoder = patch("hydra_code.memory._get_encoder")
        encoder.start().return_value.encode.side_effect = list  # One token per character.
        self.addCleanup(encoder.stop)

    def test_long_context_keeps_latest_batch_and_rejection_over_budget(self):
        memory = ConversationMemory()
        memory.add_message(MessageType.ASSISTANT, "important", importance=9)
        for i in range(10):
            memory.add_message(MessageType.ASSISTANT, f"history {i}")
        memory.add_message(MessageType.USER, "创建文件 a.py", importance=1)
        calls = [ToolCall("a", "write_file", {}), ToolCall("b", "unknown", {})]
        memory.add_message(MessageType.ASSISTANT, "我将修改文件 b.py", tool_calls=calls)
        memory.add_message(MessageType.TOOL, "拒绝 write_file a.py", tool_call_id="a")
        memory.add_message(MessageType.TOOL, "Unknown tool", tool_call_id="b")

        self.assertEqual(memory.get_context_for_model(max_tokens=1), [
            {"role": "assistant", "content": "important"},
            {"role": "user", "content": "创建文件 a.py"},
            {"role": "assistant", "content": "我将修改文件 b.py", "tool_calls": calls},
            {"role": "tool", "content": "拒绝 write_file a.py", "tool_call_id": "a"},
            {"role": "tool", "content": "Unknown tool", "tool_call_id": "b"},
        ])
        self.assertEqual(memory.files_created, [])
        self.assertEqual(memory.files_modified, [])
        memory.files_created.append("confirmed.py")
        self.assertIn("已创建: confirmed.py", memory.get_context_for_model()[0]["content"])

    def test_compression_waits_for_every_result_even_beyond_recent_window(self):
        memory = ConversationMemory(max_messages=3, max_tokens=1)
        memory.add_message(MessageType.USER, "request")
        calls = [ToolCall(str(i), "read_file", {}) for i in range(7)]
        memory.add_message(MessageType.ASSISTANT, "", tool_calls=calls)
        for call in calls[:-1]:
            memory.add_message(MessageType.TOOL, "ok", tool_call_id=call.id)
        self.assertEqual(memory.get_context_for_model(), [{"role": "user", "content": "request"}])

        memory.add_message(MessageType.TOOL, "denied", tool_call_id=calls[-1].id)
        context = memory.get_context_for_model(max_tokens=1)
        self.assertEqual(context[1], {"role": "assistant", "content": "", "tool_calls": calls})
        self.assertEqual([m["tool_call_id"] for m in context[2:]], [c.id for c in calls])
        self.assertEqual(context[-1]["content"], "denied")

    def test_repeated_compression_keeps_only_recent_whole_groups_in_order(self):
        memory = ConversationMemory(max_messages=3, max_tokens=1)
        memory.add_message(MessageType.USER, "request")
        for i in range(10):
            calls = [{"id": f"{i}-a"}, {"id": f"{i}-b"}]
            memory.add_message(MessageType.ASSISTANT, f"turn {i}", tool_calls=calls)
            for call in calls:
                memory.add_message(MessageType.TOOL, "ok", tool_call_id=call["id"])

        self.assertTrue(memory.summaries)
        self.assertEqual([m.tool_call_id or m.content for m in memory.messages], [
            "request", "turn 8", "8-a", "8-b", "turn 9", "9-a", "9-b",
        ])
        context = memory.get_context_for_model(max_tokens=1)
        self.assertEqual([m.get("tool_call_id", m["content"]) for m in context[1:]], [
            "request", "turn 9", "9-a", "9-b",
        ])

    def test_orphan_mismatched_and_duplicate_results_are_not_sent(self):
        memory = ConversationMemory()
        memory.add_message(MessageType.ASSISTANT, "plain text")
        memory.add_message(MessageType.TOOL, "orphan", tool_call_id="a")
        memory.add_message(MessageType.ASSISTANT, "incomplete", tool_calls=[{"id": "b"}])
        memory.add_message(MessageType.TOOL, "wrong id", tool_call_id="a")
        memory.add_message(MessageType.ASSISTANT, "current", tool_calls=[{"id": "a"}])
        memory.add_message(MessageType.TOOL, "denied", tool_call_id="a")
        memory.add_message(MessageType.TOOL, "duplicate", tool_call_id="a")
        self.assertEqual([m["content"] for m in memory.get_context_for_model()], [
            "plain text", "current", "denied",
        ])
