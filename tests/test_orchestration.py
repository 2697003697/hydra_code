"""Offline regression tests for automatic routing and parallel tool execution."""

import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import create_autospec

from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.config import Config
from hydra_code.orchestration.coordinator import DynamicCoordinator, ModelAgent
from hydra_code.orchestration.roles import ModelRole


def reply(text):
    return Message(role=Role.ASSISTANT, content=text)


def write_file(name):
    # A streamed tool call may have no accompanying text.
    return Message(
        role=Role.ASSISTANT,
        tool_calls=[ToolCall(f"write-{name}", "write_file", {"file_path": name, "content": name})],
    )


class OrchestrationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        workdir = TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)
        self.coordinator = DynamicCoordinator(Config(auto_approve=True), workdir.name)

    def add_agent(self, role, *responses):
        client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
        client.chat_stream.side_effect = responses
        self.coordinator.agents[role] = ModelAgent(role, role.value, client)
        return client.chat_stream

    def assert_file_result(self, stream, name):
        self.assertEqual((self.root / name).read_text(encoding="utf-8"), name)
        messages = stream.await_args.kwargs["messages"]
        results = [message for message in messages if message.role == Role.TOOL]
        self.assertEqual([message.tool_call_id for message in results], [f"write-{name}"])

    async def test_auto_simple_uses_streaming_tool_callback(self):
        fast = self.add_agent(
            ModelRole.FAST,
            reply('{"complexity":"simple","domain":"coding","intent":"new"}'),
            write_file("simple.txt"),
            reply("done"),
        )
        with redirect_stdout(StringIO()):
            result = await self.coordinator.collaborate("Write a file")

        self.assertEqual(result, "done")
        self.assertEqual(fast.await_count, 3)
        self.assertTrue(callable(fast.await_args_list[1].kwargs["on_tool_update"]))
        self.assert_file_result(fast, "simple.txt")

    async def test_parallel_workers_execute_tool_only_responses(self):
        plan = {
            "modules": [{"name": "a", "role": "fast"}, {"name": "b", "role": "sonnet"}],
            "execution_order": [["a", "b"]],
        }
        planner = self.add_agent(ModelRole.PRO, reply(json.dumps(plan)))
        fast = self.add_agent(ModelRole.FAST, write_file("a.txt"), reply("a done"))
        sonnet = self.add_agent(ModelRole.SONNET, write_file("b.txt"), reply("b done"))
        integrator = self.add_agent(ModelRole.OPUS, reply("integrated"), reply("summary"))

        with redirect_stdout(StringIO()):
            result = await self.coordinator.collaborate("Write two files", parallel=True)

        self.assertEqual(result, "summary")
        planner.assert_awaited_once()
        self.assertEqual(integrator.await_count, 2)
        for stream, name in [(fast, "a.txt"), (sonnet, "b.txt")]:
            self.assertEqual(stream.await_count, 2)
            self.assert_file_result(stream, name)
