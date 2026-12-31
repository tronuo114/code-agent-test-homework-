"""确定性循环护栏（对应 Olympus「确定性控制面 vs. 概率模型面」原则）。

把「重复调用拦截 / 连续失败提醒 / 步数上限」从 Agent 循环里拆出来，
变成可独立单测的策略与计数器；Agent 只负责按事件拼提示词。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .config import Settings

#: 同一 (工具, 参数) 组合重复第几次后开始拦截。
REPEAT_BLOCK_THRESHOLD = 3

#: 同一工具连续失败多少次后提醒模型换策略。
FAILURE_STREAK_THRESHOLD = 2


@dataclass(frozen=True)
class LoopPolicy:
    """一次 Agent 运行的确定性边界。"""

    max_steps: int = 12
    repeat_block_threshold: int = REPEAT_BLOCK_THRESHOLD
    failure_streak_threshold: int = FAILURE_STREAK_THRESHOLD

    @classmethod
    def from_settings(cls, settings: Settings) -> "LoopPolicy":
        return cls(max_steps=max(1, int(settings.max_steps)))

    def should_block_repeat(self, count: int) -> bool:
        return count >= self.repeat_block_threshold


@dataclass(frozen=True)
class Nudge:
    """一条待注入的纠偏提示（由 Agent 翻译成具体文案）。"""

    kind: str  # "failure" | "repeat"
    tool_name: str
    count: int


class LoopGuard:
    """跨步骤维护重复计数与连续失败计数。"""

    def __init__(self, policy: LoopPolicy) -> None:
        self.policy = policy
        self._repeat_counts: dict[str, int] = {}
        self._failure_streak: dict[str, int] = {}
        self._warned: set[str] = set()
        self._repeat_warned: set[str] = set()
        self._pending: list[Nudge] = []

    # -- 重复调用 ------------------------------------------------------- #
    def record_call(self, signature: str) -> int:
        """记录一次调用并返回该签名累计出现次数；第 2 次排队一条提醒。"""
        count = self._repeat_counts.get(signature, 0) + 1
        self._repeat_counts[signature] = count
        if count == 2 and signature not in self._repeat_warned:
            self._repeat_warned.add(signature)
            self._pending.append(
                Nudge(kind="repeat", tool_name=signature.split("|", 1)[0], count=count)
            )
        return count

    def repeat_blocked(self, signature: str, count: int) -> bool:
        return self.policy.should_block_repeat(count)

    # -- 连续失败 ------------------------------------------------------- #
    def record_outcome(self, tool_name: str, ok: bool) -> None:
        """记录一次工具结果；达到阈值时排队一条提醒（每段连续失败只提醒一次）。"""
        if ok:
            self._failure_streak.pop(tool_name, None)
            # 成功之后重置提醒标记：之后再连续失败仍应得到一次纠偏提示。
            self._warned.discard(tool_name)
            return

        count = self._failure_streak.get(tool_name, 0) + 1
        self._failure_streak[tool_name] = count
        if count >= self.policy.failure_streak_threshold and tool_name not in self._warned:
            self._warned.add(tool_name)
            self._pending.append(
                Nudge(kind="failure", tool_name=tool_name, count=count)
            )

    # -- 取出待注入提示 ------------------------------------------------- #
    def drain_nudges(self) -> list[Nudge]:
        pending, self._pending = self._pending, []
        return pending

    # -- 调试/测试辅助 -------------------------------------------------- #
    def snapshot(self) -> dict[str, Any]:
        return {
            "repeat_counts": dict(self._repeat_counts),
            "failure_streak": dict(self._failure_streak),
            "warned": sorted(self._warned),
        }


__all__ = [
    "FAILURE_STREAK_THRESHOLD",
    "REPEAT_BLOCK_THRESHOLD",
    "LoopGuard",
    "LoopPolicy",
    "Nudge",
]
