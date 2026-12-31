"""架构不变量测试（借鉴 Olympus 的 CI 机械守护思路）。

这些约束不是功能测试，而是防止后续改动悄悄破坏分层与安全边界：
1. 审查模式只能拿到只读工具，写/执行工具根本没注册；
2. 内核模块（Agent/LLM/策略/工具）不得反向依赖 CLI/UI 表现层；
3. 整个 codeagent 包保持纯标准库，不引入第三方依赖。
"""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

from tests.helpers import PROJECT_ROOT, TempWorkspaceTestCase

from codeagent.tools import (
    DEFAULT_TOOL_CLASSES,
    REVIEW_TOOL_CLASSES,
    build_default_registry,
    build_review_registry,
)

PACKAGE_DIR = PROJECT_ROOT / "codeagent"

#: 内核模块：不得 import 表现层（CLI / UI）。
KERNEL_MODULES = {
    "agent.py",
    "llm.py",
    "memory.py",
    "policy.py",
    "providers.py",
    "prompts.py",
    "config.py",
    "errors.py",
    "store.py",
    "verify.py",
    "mock_llm.py",
}

#: 表现层模块名：内核不能依赖它们。
PRESENTATION = {"cli", "review_cli", "ui"}


def _imported_modules(path: Path) -> list[tuple[str, int]]:
    """返回文件里所有 import 的模块名（相对导入转成 codeagent.xxx 形式）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[str, int]] = []
    package_parts = ["codeagent"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 0:
                found.append((module, node.lineno))
                continue
            base = package_parts[: max(1, len(package_parts) - node.level + 1)]
            if module:
                base.append(module)
            full = ".".join(base)
            found.append((full, node.lineno))
            for alias in node.names:
                if alias.name != "*":
                    found.append((f"{full}.{alias.name}", node.lineno))
    return found


class TestToolBoundary(TempWorkspaceTestCase):
    def test_review_registry_is_read_only(self) -> None:
        context = self.make_context(allow_write=False)
        registry = build_review_registry(context)

        self.assertEqual(
            set(registry.names()), {"list_dir", "read_file", "search_code"}
        )
        for tool in registry:
            self.assertFalse(tool.requires_write, f"{tool.name} 不应需要写权限")
            self.assertFalse(tool.mutating, f"{tool.name} 不应修改状态")

    def test_review_tool_classes_exclude_write_and_exec(self) -> None:
        review_names = {cls.name for cls in REVIEW_TOOL_CLASSES}
        default_names = {cls.name for cls in DEFAULT_TOOL_CLASSES}
        forbidden = {"write_file", "edit_file", "run_command", "run_python"}

        self.assertEqual(review_names & forbidden, set())
        self.assertTrue(forbidden.issubset(default_names))

    def test_review_registry_cannot_dispatch_write_tool(self) -> None:
        context = self.make_context(allow_write=False)
        registry = build_review_registry(context)
        result = registry.execute("write_file", {"path": "x.py", "content": "x"})
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "tool.not_found")

    def test_default_registry_contains_all_tools(self) -> None:
        registry = build_default_registry(self.make_context())
        self.assertEqual(
            set(registry.names()),
            {cls.name for cls in DEFAULT_TOOL_CLASSES},
        )


class TestImportBoundaries(unittest.TestCase):
    def test_kernel_does_not_import_presentation_layer(self) -> None:
        for name in sorted(KERNEL_MODULES):
            path = PACKAGE_DIR / name
            self.assertTrue(path.is_file(), f"缺少内核模块 {name}")
            for module, lineno in _imported_modules(path):
                tail = module.rsplit(".", 1)[-1]
                self.assertNotIn(
                    tail,
                    PRESENTATION,
                    f"{name}:{lineno} 不得依赖表现层模块 {module}",
                )

    def test_tools_do_not_import_presentation_layer(self) -> None:
        for path in sorted((PACKAGE_DIR / "tools").glob("*.py")):
            for module, lineno in _imported_modules(path):
                tail = module.rsplit(".", 1)[-1]
                self.assertNotIn(
                    tail,
                    PRESENTATION,
                    f"tools/{path.name}:{lineno} 不得依赖表现层模块 {module}",
                )

    def test_package_uses_stdlib_only(self) -> None:
        stdlib = set(getattr(sys, "stdlib_module_names", ()))
        if not stdlib:  # pragma: no cover - Python < 3.10
            self.skipTest("当前解释器不提供 sys.stdlib_module_names")
        for path in sorted(PACKAGE_DIR.rglob("*.py")):
            for module, lineno in _imported_modules(path):
                top = module.split(".", 1)[0]
                if top == "codeagent":
                    continue
                self.assertIn(
                    top,
                    stdlib,
                    f"{path.relative_to(PROJECT_ROOT)}:{lineno} 引入了非标准库依赖 {module}",
                )


if __name__ == "__main__":
    unittest.main()
