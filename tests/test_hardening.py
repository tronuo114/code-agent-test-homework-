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


class TestMultiAgentRoles(TempWorkspaceTestCase):
    def _binding(self) -> "Binding":
        from codeagent.store import Binding

        b = Binding(
            api_key="sk-default-12345678",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-chat",
            verified=True,
            verified_note="ok",
        )
        b.set_role_field("planner", "api_key", "sk-planner-abcdef")
        b.set_role_field("planner", "base_url", "https://dashscope.aliyuncs.com/compatible-mode/v1")
        b.set_role_field("planner", "model", "qwen-plus")
        return b

    def test_role_overrides_fallback_and_persistence(self) -> None:
        from codeagent.store import Binding, ConfigStore

        b = self._binding()
        planner = b.for_role("planner")
        reviewer = b.for_role("reviewer")
        self.assertEqual(planner.api_key, "sk-planner-abcdef")
        self.assertIn("dashscope", planner.base_url)
        self.assertEqual(planner.model, "qwen-plus")
        # 角色覆盖了连接字段，不能沿用默认绑定的「已校验」结论
        self.assertFalse(planner.verified)
        # 未配置的角色继承默认绑定
        self.assertEqual(reviewer.model, "deepseek-chat")
        self.assertTrue(reviewer.verified)

        path = self.workspace / "config.json"
        store = ConfigStore(path)
        ok, _, err = store.save(b)
        self.assertTrue(ok, err)
        restored = store.load()
        self.assertEqual(restored.agents["planner"]["model"], "qwen-plus")
        self.assertEqual(restored.for_role("planner").api_key, "sk-planner-abcdef")

        # 只覆盖温度/步数等非连接字段时，可以继承默认绑定的校验结论
        b.set_role_field("reviewer", "temperature", 0.0)
        self.assertTrue(b.for_role("reviewer").verified)
        self.assertEqual(b.for_role("reviewer").temperature, 0.0)

    def test_role_unknown_fields_are_ignored_on_load(self) -> None:
        from codeagent.store import Binding

        restored = Binding.from_json({
            "api_key": "sk-top",
            "agents": {
                "planner": {"model": "m1", "bogus": "x"},
                "bad": "not-a-dict",
            },
        })
        self.assertEqual(restored.agents["planner"], {"model": "m1"})
        self.assertNotIn("bad", restored.agents)

    def test_agent_commands_persist_role_config_without_echoing_key(self) -> None:
        from unittest import mock

        from codeagent.review_cli import ReviewSession, SessionOptions
        from codeagent.store import Binding, ConfigStore
        from codeagent.verify import VerifyResult

        store = ConfigStore(self.workspace / "config.json")
        session = ReviewSession(store, Binding(api_key="sk-top-key-123456"), SessionOptions(color=False))
        fake = VerifyResult("ok", "校验通过，模型 qwen-plus 可正常调用", latency=0.01)
        with mock.patch("codeagent.review_cli.verify_binding", return_value=fake) as verify:
            out = self._quiet(session.handle, "agent planner api sk-planner-secret")
        self.assertNotIn("sk-planner-secret", out)
        verify.assert_called_once()
        args, _ = verify.call_args
        self.assertEqual(args[0], "sk-planner-secret")

        loaded = store.load()
        self.assertEqual(loaded.api_key, "sk-top-key-123456")
        self.assertEqual(loaded.agents["planner"]["api_key"], "sk-planner-secret")
        self.assertTrue(loaded.agents["planner"]["verified"])

        self._quiet(session.handle, "agent planner model qwen-plus")
        self._quiet(session.handle, "agent planner url https://dashscope.aliyuncs.com/compatible-mode/v1")
        self._quiet(session.handle, "agent planner temperature 1.0")
        out = self._quiet(session.handle, "agent planner temperature 9")
        self.assertIn("[0, 2]", out)
        loaded = store.load()
        self.assertEqual(loaded.agents["planner"]["model"], "qwen-plus")
        self.assertIn("dashscope", loaded.agents["planner"]["base_url"])
        self.assertEqual(loaded.agents["planner"]["temperature"], 1.0)
        self.assertFalse(loaded.agents["planner"]["verified"])

        out = self._quiet(session.handle, "agent list")
        self.assertIn("planner", out)
        self.assertIn("独立配置", out)
        out = self._quiet(session.handle, "agent planner show")
        self.assertIn("sk-p", out)  # 脱敏后只保留前后片段
        self.assertNotIn("sk-planner-secret", out)

        out = self._quiet(session.handle, "agent planner clear")
        self.assertIn("已清除", out)
        self.assertNotIn("planner", store.load().agents)
        out = self._quiet(session.handle, "agent unknown show")
        self.assertIn("未知角色", out)

    def test_planner_and_reviewer_run_with_their_own_role_settings(self) -> None:
        from codeagent.review_cli import ReviewSession, SessionOptions
        from codeagent.store import Binding, ConfigStore

        self.write("sample.py", "def f():\n    return 1\n")
        store = ConfigStore(self.workspace / "config.json")
        binding = Binding(api_key="sk-top", base_url="https://api.deepseek.com/v1",
                          model="top-model")
        binding.set_role_field("planner", "model", "planner-model")
        binding.set_role_field("planner", "base_url", "https://planner.example/v1")
        binding.set_role_field("reviewer", "model", "reviewer-model")
        binding.set_role_field("reviewer", "base_url", "https://reviewer.example/v1")
        session = ReviewSession(store, binding, SessionOptions(color=False, mock=True))

        out = self._quiet(session.handle, f"review {self.workspace / 'sample.py'}")

        self.assertIn("预处理 Agent（planner）", out)
        self.assertIsNotNone(session.planner_agent)
        self.assertIsNotNone(session.agent)
        self.assertEqual(session.planner_agent.settings.model, "planner-model")
        self.assertIn("planner.example", session.planner_agent.settings.base_url)
        self.assertEqual(session.agent.settings.model, "reviewer-model")
        self.assertIn("reviewer.example", session.agent.settings.base_url)
        # 预处理计划已注入主审查 Agent 的上下文
        first_user = [m for m in session.agent.memory.raw_messages() if m["role"] == "user"][0]
        self.assertIn("预处理 Agent（planner）的审查计划", first_user["content"])

    def test_planner_failure_falls_back_to_direct_review(self) -> None:
        from codeagent.errors import LLMError
        from codeagent.review_cli import ReviewSession, SessionOptions
        from codeagent.store import Binding, ConfigStore

        self.write("sample.py", "x = 1\n")
        store = ConfigStore(self.workspace / "config.json")
        binding = Binding(api_key="sk-top", model="top-model")
        binding.set_role_field("planner", "model", "planner-model")
        session = ReviewSession(store, binding, SessionOptions(color=False, mock=True))

        class BoomAgent:
            def run(self, task):
                raise LLMError("planner down")

        session._agents["planner"] = BoomAgent()  # type: ignore[assignment]
        session._agent_workspaces["planner"] = self.workspace.resolve()

        out = self._quiet(session.handle, f"review {self.workspace / 'sample.py'}")

        self.assertIn("跳过预处理", out)
        self.assertTrue(session.last_report, "planner 失败后主审查仍应完成")
        self.assertEqual(session.stats.reviews, 1)

    def test_attach_plan_truncates_long_plan(self) -> None:
        from codeagent.review_prompt import PLAN_INJECT_LIMIT, attach_plan

        task = "审查 a.py"
        self.assertEqual(attach_plan(task, ""), task)
        attached = attach_plan(task, "x" * (PLAN_INJECT_LIMIT + 100))
        self.assertIn("计划过长，已截断", attached)

    def test_two_roles_call_two_different_endpoints_end_to_end(self) -> None:
        """用两个本地假端点验证：planner / reviewer 真的各自走自己的 URL/Key/Model。"""
        import json as _json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from codeagent.review_cli import ReviewSession, SessionOptions
        from codeagent.store import Binding, ConfigStore

        self.write("target.py", "def f():\n    return 1\n")
        captured: dict[str, list[dict]] = {"planner": [], "reviewer": []}

        def make_handler(role: str, answer: str):
            class Handler(BaseHTTPRequestHandler):
                def do_POST(self):  # noqa: N802
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = _json.loads(self.rfile.read(length).decode("utf-8"))
                    captured[role].append({
                        "path": self.path,
                        "auth": self.headers.get("Authorization", ""),
                        "model": payload.get("model"),
                        "messages": payload.get("messages", []),
                    })
                    if payload.get("stream"):
                        chunk = _json.dumps({
                            "model": payload.get("model"),
                            "choices": [{"delta": {"content": answer}, "finish_reason": "stop"}],
                        }, ensure_ascii=False)
                        body = f"data: {chunk}\n\ndata: [DONE]\n\n".encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    body = _json.dumps({
                        "model": payload.get("model"),
                        "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                    }, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args):  # noqa: D401 - 静默测试日志
                    return

            return Handler

        servers = []
        threads = []
        for role, answer in (("planner", "## 审查范围\n计划：重点看 target.py 的返回值"),
                             ("reviewer", "## 审查结论\n未发现明显缺陷")):
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(role, answer))
            server.daemon_threads = True
            servers.append(server)
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            threads.append(t)

        try:
            planner_url = f"http://127.0.0.1:{servers[0].server_port}/v1"
            reviewer_url = f"http://127.0.0.1:{servers[1].server_port}/v1"
            binding = Binding(api_key="sk-top", model="top-model",
                              base_url="https://unused.invalid/v1")
            binding.set_role_field("planner", "api_key", "sk-planner-key")
            binding.set_role_field("planner", "base_url", planner_url)
            binding.set_role_field("planner", "model", "planner-model")
            binding.set_role_field("reviewer", "api_key", "sk-reviewer-key")
            binding.set_role_field("reviewer", "base_url", reviewer_url)
            binding.set_role_field("reviewer", "model", "reviewer-model")
            session = ReviewSession(
                ConfigStore(self.workspace / "config.json"), binding,
                SessionOptions(color=False, mock=False),
            )
            self._quiet(session.handle, f"review {self.workspace / 'target.py'}")

            self.assertEqual(len(captured["planner"]), 1)
            self.assertEqual(len(captured["reviewer"]), 1)
            p_req = captured["planner"][0]
            r_req = captured["reviewer"][0]
            self.assertEqual(p_req["auth"], "Bearer sk-planner-key")
            self.assertEqual(p_req["model"], "planner-model")
            self.assertEqual(r_req["auth"], "Bearer sk-reviewer-key")
            self.assertEqual(r_req["model"], "reviewer-model")
            self.assertEqual(p_req["path"], "/v1/chat/completions")
            self.assertEqual(r_req["path"], "/v1/chat/completions")
            self.assertIn("只读侦察", p_req["messages"][-1]["content"])
            self.assertIn("计划：重点看 target.py 的返回值", r_req["messages"][-1]["content"])
            self.assertTrue(session.last_report)
            self.assertIn("未发现明显缺陷", session.last_report)
        finally:
            for server in servers:
                server.shutdown()
                server.server_close()

    @staticmethod
    def _quiet(func, *args, **kwargs) -> str:
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            func(*args, **kwargs)
        return buf.getvalue()


if __name__ == "__main__":
    unittest.main()
