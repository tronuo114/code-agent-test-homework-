"""模型 Provider 抽象与工厂。

借鉴 Olympus 的 providers 隔离思路：Agent 循环只依赖一个很窄的 ``chat()``
协议，OpenAI 兼容端点与离线 Mock 各自实现，CLI 不再到处写
``if settings.mock: ... else ...`` 的分支。

新增一个模型服务商只需 :func:`register_provider` 注册工厂，无需改 Agent 循环。
"""

from __future__ import annotations

from typing import Any, Callable, Protocol, Sequence

from .config import Settings
from .llm import LLMClient, LLMResponse, RetryEvent
from .mock_llm import MockLLM

Message = dict[str, Any]


class ChatProvider(Protocol):
    """Agent 循环依赖的最小模型接口。"""

    name: str

    def chat(
        self,
        messages: Sequence[Message],
        tools: Sequence[dict[str, Any]] | None = None,
        *,
        stream: bool | None = None,
        on_text: Callable[[str], None] | None = None,
        tool_choice: str | None = None,
    ) -> LLMResponse:  # pragma: no cover - 协议声明
        ...


ProviderFactory = Callable[..., ChatProvider]

#: 已注册的 provider 工厂；键是 provider 名。
_PROVIDERS: dict[str, ProviderFactory] = {}


def register_provider(name: str, factory: ProviderFactory) -> None:
    """注册（或覆盖）一个 provider 工厂。"""
    if not name:
        raise ValueError("provider 名不能为空")
    _PROVIDERS[name] = factory


def available_providers() -> list[str]:
    return sorted(_PROVIDERS)


def provider_name(settings: Settings) -> str:
    """根据配置决定本次会话使用的 provider 名。"""
    return "mock" if settings.mock else "openai"


def create_provider(
    settings: Settings,
    *,
    on_retry: Callable[[RetryEvent], None] | None = None,
) -> ChatProvider:
    """按配置构造 provider；未知名字直接报错，避免静默回退。"""
    name = provider_name(settings)
    try:
        factory = _PROVIDERS[name]
    except KeyError as exc:
        raise ValueError(
            f"未知的模型 provider {name!r}；可用：{available_providers()}"
        ) from exc
    return factory(settings, on_retry=on_retry)


def _build_openai(
    settings: Settings, *, on_retry: Callable[[RetryEvent], None] | None = None
) -> ChatProvider:
    return LLMClient(settings, on_retry=on_retry)


def _build_mock(
    settings: Settings, *, on_retry: Callable[[RetryEvent], None] | None = None
) -> ChatProvider:
    return MockLLM(settings)


register_provider("openai", _build_openai)
register_provider("mock", _build_mock)


__all__ = [
    "ChatProvider",
    "ProviderFactory",
    "available_providers",
    "create_provider",
    "provider_name",
    "register_provider",
]
