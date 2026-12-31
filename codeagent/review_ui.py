"""代码审查模式的终端渲染：Markdown 着色、钩子输出与统计。

从 ``review_cli.py`` 拆出，避免会话/命令/渲染全部堆在一个文件里；
对外仍由 ``review_cli`` 重新导出，保持旧的导入路径兼容。
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from typing import Any

from .agent import AgentHooks, AgentResult, ToolInvocation
from .tools import ToolResult
from .ui import Palette

# --------------------------------------------------------------------------- #
# Markdown 的轻量着色
# --------------------------------------------------------------------------- #
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_HEADING_RE = re.compile(r"^(#{1,4})\s*(.*)$")

#: 严重度标记 → 颜色，让问题清单在终端里一眼能分级。
_SEVERITY_COLORS = (
    ("🔴", "red"),
    ("严重", "red"),
    ("🟠", "yellow"),
    ("中等", "yellow"),
    ("🟡", "grey"),
    ("轻微", "grey"),
)


class MarkdownLineFormatter:
    """按行把 Markdown 渲染成带颜色的终端输出。

    做成**行缓冲**而不是整段后处理，是为了在流式输出下也能立刻看到内容：
    增量文本先攒进缓冲区，遇到换行才格式化并吐出完整的一行。
    """

    def __init__(self, palette: Palette) -> None:
        self.palette = palette
        self._buffer = ""

    def feed(self, delta: str) -> str:
        """喂入增量文本，返回可以立刻打印的部分（可能为空）。"""
        self._buffer += delta
        if "\n" not in self._buffer:
            return ""
        *lines, self._buffer = self._buffer.split("\n")
        return "".join(self.format(line) + "\n" for line in lines)

    def flush(self) -> str:
        if not self._buffer:
            return ""
        text = self.format(self._buffer)
        self._buffer = ""
        return text

    def format(self, line: str) -> str:
        palette = self.palette
        match = _HEADING_RE.match(line)
        if match:
            level, title = len(match.group(1)), match.group(2).strip()
            if level <= 2:
                color = "cyan"
            else:
                color = _severity_color(title)
            return palette(f"{title}", color, "bold")
        return _BOLD_RE.sub(lambda m: palette(m.group(1), "bold"), line)


def _severity_color(text: str) -> str:
    for marker, color in _SEVERITY_COLORS:
        if marker in text:
            return color
    return "cyan"


# --------------------------------------------------------------------------- #
# 渲染器
# --------------------------------------------------------------------------- #
@dataclass
class ReviewStats:
    """跨多次审查累计的统计。"""

    reviews: int = 0
    steps: int = 0
    tool_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0


class ReviewRenderer:
    """把审查过程画到终端上。"""

    def __init__(self, palette: Palette, verbose: bool = False) -> None:
        self.p = palette
        self.verbose = verbose
        self._formatter: MarkdownLineFormatter | None = None
        self._streamed = False

    # -- 钩子 ---------------------------------------------------------- #
    def hooks(self) -> AgentHooks:
        return AgentHooks(
            on_step_start=self.on_step_start,
            on_assistant_text=self.on_assistant_text,
            on_tool_start=self.on_tool_start,
            on_tool_end=self.on_tool_end,
            on_notice=self.on_notice,
            on_retry=self.on_retry,
        )

    def on_step_start(self, step: int, total: int) -> None:
        self._close_stream()
        print(self.p(f"\n▸ 第 {step}/{total} 步", "cyan", "bold"))

    def on_assistant_text(self, delta: str) -> None:
        if self._formatter is None:
            self._formatter = MarkdownLineFormatter(self.p)
        text = self._formatter.feed(delta)
        if text:
            self._streamed = True
            sys.stdout.write(text)
            sys.stdout.flush()

    def on_tool_start(self, invocation: ToolInvocation) -> None:
        self._close_stream()
        print(
            "  "
            + self.p("▶", "yellow")
            + " "
            + self.p(invocation.name, "yellow", "bold")
            + self.p(invocation.preview(limit=90), "grey")
        )

    def on_tool_end(self, invocation: ToolInvocation, result: ToolResult, duration: float) -> None:
        mark = self.p("✔", "green") if result.ok else self.p("✖", "red")
        summary = _summarize_tool_result(invocation.name, result)
        print(f"    {mark} {summary} {self.p(f'({duration:.2f}s)', 'grey')}")
        if self.verbose and not result.ok:
            for line in result.content.splitlines()[:6]:
                print("      " + self.p(line, "grey"))

    def on_notice(self, text: str) -> None:
        self._close_stream()
        print("  " + self.p(f"ℹ {text}", "magenta"))

    def on_retry(self, event: Any) -> None:
        self._close_stream()
        print(
            "  "
            + self.p(
                f"↻ 第 {event.attempt}/{event.max_attempts} 次失败，"
                f"{event.delay:.1f}s 后重试：{event.reason}",
                "yellow",
            )
        )

    # -- 辅助 ---------------------------------------------------------- #
    def _close_stream(self) -> None:
        if self._formatter is not None:
            tail = self._formatter.flush()
            if tail:
                sys.stdout.write(tail)
            self._formatter = None
        if self._streamed:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self._streamed = False

    def finish(self) -> None:
        self._close_stream()

    def summary(self, result: AgentResult) -> None:
        self.finish()
        usage = result.usage
        bits = [
            f"{result.duration:.1f}s",
            f"{len(result.steps)} 步",
            f"{result.tool_calls} 次读取",
        ]
        if usage.total_tokens:
            bits.append(f"tokens {usage.prompt_tokens}↑/{usage.completion_tokens}↓")
        if result.stop_reason == "step_limit":
            bits.append("已达步数上限")
        print(self.p("\n  ⏱ " + " · ".join(bits), "grey"))


def _summarize_tool_result(name: str, result: ToolResult) -> str:
    """给工具结果生成一行摘要，避免刷屏。"""
    if not result.ok:
        first = next(
            (line for line in result.content.splitlines() if line.strip()), "失败"
        )
        return first.strip()[:120]
    meta = result.meta or {}
    if name == "list_dir":
        return f"{meta.get('count', '?')} 个条目"
    if name == "read_file":
        total = meta.get("total_lines")
        start, end = meta.get("start"), meta.get("end")
        if total is not None and start is not None:
            return f"{meta.get('path', '')} 第 {start}-{end} 行 / 共 {total} 行"
        return f"{total or '?'} 行"
    if name == "search_code":
        return f"{meta.get('matches', 0)} 处命中 / {meta.get('files', 0)} 个文件"
    return "成功"


__all__ = [
    "MarkdownLineFormatter",
    "ReviewRenderer",
    "ReviewStats",
    "_severity_color",
    "_summarize_tool_result",
]
