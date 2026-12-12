"""XMG-Audio 模块契约。

所有 Agent 适配器、TTS Provider、播放器都只通过这里的类型互相协作。
本文件已冻结：修改须经评审（见 AGENTS.md）。
"""
from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

# ---------------------------------------------------------------- Agent


@dataclass(frozen=True)
class Handoff:
    """快答模型决定把实事转交给另一个适配器。"""

    target: str  # 目标 agent profile 名，如 "dsh_worker"
    task: str  # 一句话任务描述
    label: str = ""  # 播报用名字，如 "DSH"


@dataclass(frozen=True)
class ReplyUpdate:
    """一轮回复的最新进展。

    text 是**累计全文**而不是增量——与 SpeechSegments.take() 的语义一致，
    播报层自己记住念到哪里。
    """

    text: str = ""
    done: bool = False
    error: str = ""  # 非空时直接播报这句口语化的错误
    reconnect: bool = False  # True = 需要挂断，让用户重新唤醒
    handoff: Handoff | None = None


@dataclass(frozen=True)
class WakeContext:
    call_id: str  # 每次唤醒一个 uuid
    speaker_score: float = 0.0


Capability = Literal["streaming", "cancel", "attach_ui", "handoff", "history", "resume"]


@runtime_checkable
class AgentAdapter(Protocol):
    """后台 Agent 适配器。

    主循环是非阻塞轮询（要随时响应「停」），因此所有方法都必须立即返回；
    耗时工作放在适配器自己的线程里。
    """

    id: str  # profile 名
    capabilities: frozenset[str]

    def open(self, ctx: WakeContext) -> None:
        """唤醒时调用：建连接、握手、选会话。"""

    def ready(self) -> bool:
        """是否已可提交（如 hermes_desktop 需等插件 ack）。"""

    def submit(self, text: str) -> bool:
        """提交一句用户话。非阻塞；返回 False 表示提交失败。"""

    def poll(self) -> ReplyUpdate | None:
        """非阻塞取进展；无新进展返回 None，同一状态不得重复返回。"""

    @property
    def pending(self) -> bool:
        """有一轮（或后台转交任务）正在进行。"""

    def cancel(self) -> None:
        """取消当前轮，幂等。"""

    def close(self) -> None:
        """挂断时调用：释放线程/子进程。幂等。"""


# ---------------------------------------------------------------- TTS

AudioFormat = Literal["mp3", "wav", "pcm_s16le", "ogg_opus"]


@dataclass(frozen=True)
class AudioChunk:
    data: bytes
    format: AudioFormat
    sample_rate: int = 24000  # 仅 pcm_s16le 需要
    channels: int = 1


@dataclass(frozen=True)
class Voice:
    id: str  # 全局唯一 "provider:voice"，如 "mimo:冰糖"
    label: str  # 面板显示名，如 "冰糖·MiMo"
    provider: str
    extra: dict = field(default_factory=dict)  # 如 {"style": "温柔一点"}


@runtime_checkable
class TTSProvider(Protocol):
    id: str
    streaming: bool  # 能否边合成边吐音频块

    def available(self) -> tuple[bool, str]:
        """(是否可用, 不可用的原因)，如缺 Key。不得发网络请求。"""

    def voices(self) -> list[Voice]: ...

    def synthesize(self, text: str, voice: str, cancel: threading.Event) -> Iterator[AudioChunk]:
        """合成一句话。voice 为去掉 "provider:" 前缀的原始 id。
        cancel.set() 后须尽快停止迭代；失败直接抛异常，由 SpeechPipeline 降级。"""


# ---------------------------------------------------------------- 播放


@runtime_checkable
class AudioPlayer(Protocol):
    def feed(self, chunk: AudioChunk) -> None:
        """可多次喂入，自动解码/重采样。"""

    def finish(self) -> None:
        """本轮不再有数据，播完自然结束。"""

    def stop(self) -> None:
        """立刻静音（目标 < 50ms），清空缓冲；之后可再 feed 开始新一轮。"""

    @property
    def playing(self) -> bool:
        """已出声且未播完。"""


def split_voice_id(voice_id: str) -> tuple[str, str]:
    """"mimo:冰糖" -> ("mimo", "冰糖")。"""
    provider, sep, raw = voice_id.partition(":")
    if not sep or not provider or not raw:
        raise ValueError(f"音色 id 须为 'provider:voice' 形式：{voice_id!r}")
    return provider, raw
