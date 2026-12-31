"""本轮加固项的回归测试（unittest）。"""

from __future__ import annotations

import json
import unittest
from typing import Any

from tests.helpers import TempWorkspaceTestCase

from codeagent.agent import CodeAgent
from codeagent.config import Settings
from codeagent.errors import ConfigError, LLMHTTPError
from codeagent.llm import LLMClient, _parse_retry_after_header
from codeagent.mock_llm import MockLLM, ScriptedLLM, text_response, tool_response
from codeagent.policy import LoopGuard, LoopPolicy
from codeagent.providers import (
    available_providers,
    create_provider,
    register_provider,
)
from codeagent.store import Binding, ConfigStore
from codeagent.tools import ToolContext, build_default_registry, build_registry


class _RecordingTransport:
    """记录请求头并返回预设响应的假传输层。"""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def post(self, url, headers, payload, timeout, stream):
        self.calls.append(
            {"url": url, "headers": dict(headers), "payload": dict(payload), "stream": stream}
        )
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class TestLLMClientHardening(TempWorkspaceTestCase):
    def _json_response(self, text: str = "ok") -> str:
        return json.dumps(
            {
                "model": "test-model",
                "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
        )

    def test_accept_header_matches_actual_stream_flag(self) -> None:
        settings = self.make_settings(stream=True)
        sse = (
            'data: {"model":"m","choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        transport = _RecordingTransport([self._json_response(), sse])
        client = LLMClient(settings, transport=transport)

        client.chat([{"role": "user", "content": "hi"}], stream=False)
        self.assertEqual(transport.calls[0]["headers"]["Accept"], "application/json")
        self.assertFalse(transport.calls[0]["payload"]["stream"])

        client.chat([{"role": "user", "content": "hi"}], stream=True, on_text=lambda _: None)
        self.assertEqual(transport.calls[1]["headers"]["Accept"], "text/event-stream")
        self.assertTrue(transport.calls[1]["payload"]["stream"])

    def test_retry_after_header_takes_priority_over_body_and_backoff(self) -> None:
        error = LLMHTTPError(
            "HTTP 429",
            status_code=429,
            body=json.dumps({"error": {"retry_after": 3}}),
            retryable=True,
            retry_after=7.0,
        )
        delays: list[float] = []
        settings = self.make_settings(max_retries=2)
        transport = _RecordingTransport([error, self._json_response()])
        client = LLMClient(settings, transport=transport, sleep=delays.append)

        response = client.chat([{"role": "user", "content": "hi"}], stream=False)
        self.assertEqual(response.content, "ok")
        self.assertEqual(delays, [7.0])

    def test_parse_retry_after_header_formats(self) -> None:
        self.assertEqual(_parse_retry_after_header("5"), 5.0)
        self.assertEqual(_parse_retry_after_header(" 2.5 "), 2.5)
        self.assertIsNone(_parse_retry_after_header(""))
        self.assertIsNone(_parse_retry_after_header("not-a-date"))
        # HTTP-date 格式应能解析出非负秒数
        parsed = _parse_retry_after_header("Wed, 21 Oct 2015 07:28:00 GMT")
        self.assertIsNotNone(parsed)
        self.assertGreaterEqual(parsed or 0.0, 0.0)


class TestLoopGuard(TempWorkspaceTestCase):
    def test_policy_from_settings_clamps_steps(self) -> None:
        policy = LoopPolicy.from_settings(self.make_settings(max_steps=0))
        self.assertEqual(policy.max_steps, 1)
        self.assertTrue(policy.should_block_repeat(3))
        self.assertFalse(policy.should_block_repeat(2))

    def test_failure_nudge_resets_after_success(self) -> None:
        guard = LoopGuard(LoopPolicy())
        guard.record_outcome("read_file", False)
        guard.record_outcome("read_file", False)
        first = guard.drain_nudges()
        self.assertEqual([(n.kind, n.tool_name, n.count) for n in first], [("failure", "read_file", 2)])

        # 成功后同一工具再次连续失败，应再次得到提醒
        guard.record_outcome("read_file", True)
        guard.record_outcome("read_file", False)
        guard.record_outcome("read_file", False)
        second = guard.drain_nudges()
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0].kind, "failure")

    def test_repeat_nudge_and_block_threshold(self) -> None:
        guard = LoopGuard(LoopPolicy())
        self.assertEqual(guard.record_call("list_dir|{}"), 1)
        self.assertEqual(guard.record_call("list_dir|{}"), 2)
        self.assertEqual(guard.record_call("list_dir|{}"), 3)
        nudges = guard.drain_nudges()
        self.assertEqual([(n.kind, n.tool_name) for n in nudges], [("repeat", "list_dir")])
        self.assertTrue(guard.repeat_blocked("list_dir|{}", 3))
        self.assertFalse(guard.repeat_blocked("list_dir|{}", 2))

    def test_agent_retriggers_failure_nudge_after_success(self) -> None:
        self.write("real.py", "x = 1\n")
        responses = [
            tool_response("read_file", {"path": "ghost0.py"}),
            tool_response("read_file", {"path": "ghost1.py"}),
            tool_response("read_file", {"path": "real.py"}),
            tool_response("read_file", {"path": "ghost2.py"}),
            tool_response("read_file", {"path": "ghost3.py"}),
            text_response("完成。"),
        ]
        settings = self.make_settings(max_steps=10)
        context = ToolContext(workspace=self.workspace)
        agent = CodeAgent(
            ScriptedLLM(responses),
            build_default_registry(context),
            settings,
            tool_context=context,
        )
        agent.run("读取文件")

        user_texts = [
            str(m.get("content"))
            for m in agent.memory.raw_messages()
            if m.get("role") == "user"
        ]
        failure_notices = [t for t in user_texts if "连续失败" in t]
        self.assertEqual(len(failure_notices), 2, "成功后再连续失败应再次提醒")


class TestRegistryAndConfig(TempWorkspaceTestCase):
    def test_build_registry_rejects_unknown_names(self) -> None:
        context = self.make_context()
        with self.assertRaises(ValueError) as ctx:
            build_registry(context, only=["read_file", "read_flie"])
        self.assertIn("read_flie", str(ctx.exception))
        with self.assertRaises(ValueError):
            build_registry(context, exclude=["no_such_tool"])
        registry = build_registry(context, only=["read_file"])
        self.assertEqual(registry.names(), ["read_file"])

    def test_store_save_is_atomic_and_leaves_no_temp_file(self) -> None:
        path = self.workspace / "config.json"
        store = ConfigStore(path)
        ok, saved_path, reason = store.save(Binding(api_key="sk-secret-123456"))
        self.assertTrue(ok, reason)
        self.assertEqual(saved_path, path)
        self.assertEqual(store.load().api_key, "sk-secret-123456")
        leftovers = list(self.workspace.glob("*.tmp"))
        self.assertEqual(leftovers, [])

    def test_settings_validate_rejects_non_positive_limits(self) -> None:
        cases = [
            {"timeout": 0},
            {"max_retries": 0},
            {"max_tool_output": 0},
            {"context_token_budget": 0},
            {"command_timeout": 0},
        ]
        for overrides in cases:
            settings = self.make_settings(**overrides)
            with self.assertRaises(ConfigError, msg=f"{overrides} 应校验失败"):
                settings.validate()
        self.make_settings().validate()


class TestProviders(TempWorkspaceTestCase):
    def test_builtin_providers(self) -> None:
        self.assertIn("openai", available_providers())
        self.assertIn("mock", available_providers())
        self.assertIsInstance(create_provider(self.make_settings()), LLMClient)
        self.assertIsInstance(create_provider(self.make_settings(mock=True)), MockLLM)

    def test_custom_provider_can_be_registered(self) -> None:
        class DummyProvider:
            name = "dummy"

            def __init__(self, settings, *, on_retry=None) -> None:
                self.settings = settings

            def chat(self, messages, tools=None, **kwargs):  # pragma: no cover
                return text_response("dummy")

        register_provider("dummy", DummyProvider)
        try:
            self.assertIn("dummy", available_providers())
        finally:
            from codeagent import providers as providers_module

            providers_module._PROVIDERS.pop("dummy", None)


class TestMemoryAndEncoding(TempWorkspaceTestCase):
    def test_stale_tool_call_id_does_not_attach_to_later_message(self) -> None:
        from codeagent.memory import ConversationMemory

        memory = ConversationMemory("sys")
        memory.add_assistant(
            "",
            [{"id": "call_1", "type": "function",
              "function": {"name": "read_file", "arguments": "{}"}}],
        )
        # 缺失 tool 结果的情况下又来了普通 user 消息
        memory.add_user("继续")
        # 迟到的旧 tool 结果不应被并进 user 消息所在的块
        memory.add_tool_result("call_1", "read_file", "late result")

        blocks = memory._atomic_blocks()
        self.assertEqual([len(block) for block in blocks], [1, 1, 1])
        self.assertEqual([block[0]["role"] for block in blocks], ["assistant", "user", "tool"])

    def test_edit_file_preserves_gbk_encoding(self) -> None:
        from codeagent.tools.filesystem import EditFileTool

        path = self.workspace / "gbk_file.py"
        path.write_bytes("name = '旧值'\n".encode("gbk"))
        tool = EditFileTool(self.make_context())
        result = tool.execute({"path": "gbk_file.py", "old_string": "旧值", "new_string": "新值"})
        self.assertTrue(result.ok, result.content)
        raw = path.read_bytes()
        self.assertEqual(raw.decode("gbk"), "name = '新值'\n")
        # 没有被悄悄转成 UTF-8（旧值/新值在 GBK 下不是合法 UTF-8 的常见组合）
        with self.assertRaises(UnicodeDecodeError):
            raw.decode("utf-8")

    def test_write_file_preserves_existing_encoding(self) -> None:
        from codeagent.tools.filesystem import WriteFileTool

        path = self.workspace / "legacy.txt"
        path.write_bytes("第一行\n".encode("gbk"))
        tool = WriteFileTool(self.make_context())
        result = tool.execute({"path": "legacy.txt", "content": "第一行\n第二行\n"})
        self.assertTrue(result.ok, result.content)
        self.assertEqual(path.read_bytes().decode("gbk"), "第一行\n第二行\n")


if __name__ == "__main__":
    unittest.main()
