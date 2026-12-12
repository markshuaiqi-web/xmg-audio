"""按 type 名注册与创建插件（Agent 适配器 / TTS Provider）。

用法：
    @AGENTS.register("dsh_acp")
    class DshAcpAdapter: ...

    adapter = AGENTS.create("dsh", {"type": "dsh_acp", ...}, context)
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, Generic, TypeVar

T = TypeVar("T")


class Registry(Generic[T]):
    def __init__(self, kind: str):
        self.kind = kind
        self._factories: dict[str, Callable[..., T]] = {}

    def register(self, type_name: str) -> Callable[[Callable[..., T]], Callable[..., T]]:
        def deco(factory: Callable[..., T]) -> Callable[..., T]:
            if type_name in self._factories:
                raise ValueError(f"{self.kind} 类型重复注册：{type_name}")
            self._factories[type_name] = factory
            return factory

        return deco

    def types(self) -> list[str]:
        return sorted(self._factories)

    def create(self, name: str, cfg: dict[str, Any], *args: Any, **kwargs: Any) -> T:
        """name 为 profile 名；cfg 必须含 type。工厂签名：factory(name, cfg, *args, **kwargs)。"""
        type_name = cfg.get("type")
        if not type_name:
            raise ValueError(f"{self.kind} profile {name!r} 缺少 type 字段")
        factory = self._factories.get(type_name)
        if factory is None:
            raise KeyError(f"未知的 {self.kind} 类型 {type_name!r}（已注册：{', '.join(self.types()) or '无'}）")
        return factory(name, cfg, *args, **kwargs)


AGENTS: Registry = Registry("agent")
TTS: Registry = Registry("tts")
