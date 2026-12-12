"""系统语音 Provider（macOS `say`）：最后的降级路径。

为什么它是降级链的最后一环：
MiMo 要 Key、Edge 要联网，只有 `say` 完全本地、零依赖、永远可用。
代价是音质和语气最朴素，所以只在前两者都不可用时用。

按 T03 的已知限制，`say` 对不存在的音色名**不报错**（静默退回默认嗓音），
所以这里在 `voices()` / `available()` 里先用 `list_voices()` 校验配置值——
让用户能看见"音色名写错了"，而不是默默听到另一个人的声音。
校验结果缓存，避免每次合成/每次面板刷新都起一个 `say -v ?` 子进程。
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from typing import Any

from ..interfaces import AudioChunk, Voice
from ..platform import system_tts
from ..registry import TTS

_log = logging.getLogger("xmg.tts.system")

__all__ = ["SystemTTS"]


@TTS.register("system")
class SystemTTS:
    """`platform.system_tts` 的 Provider 包装。

    `streaming = False`：`say` 一次性写完整段 WAV 才能读回，
    没有中间块可吐，所以整句合成完才交一个 chunk。
    """

    id = "system"
    streaming = False

    def __init__(self, name: str, cfg: dict[str, Any] | None = None) -> None:
        self.profile = name
        self.cfg = cfg or {}
        self._system_voices: list[str] | None = None
        self._voices_lock = threading.Lock()

    # ---------------------------------------------------------------- 契约

    def available(self) -> tuple[bool, str]:
        """检查 `say` 在不在、有没有可用音色。不发网络请求。"""
        voices = self._known_voices()
        if not voices:
            return False, "系统里没有可用的 say 音色"
        return True, ""

    def voices(self) -> list[Voice]:
        """配置里 `system:` 开头的音色。

        对配置了但系统里不存在的音色，label 里标出问题（而不是悄悄用默认嗓音）。
        macOS `say -v ?` 返回的音色名可能带地区后缀（如 `Tingting (中文（中国大陆）)`），
        而 `say -v Tingting` 合法可用，因此同时按全名与括号前的基础名匹配。
        """
        known: set[str] = set()
        for name in self._known_voices():
            low = name.lower()
            known.add(low)
            base = low.split(" (", 1)[0].strip()
            if base:
                known.add(base)
        result = []
        for voice_id, label in _configured_voices(self.cfg):
            raw_id = voice_id.split(":", 1)[1] if voice_id.startswith("system:") else voice_id
            if known and raw_id.lower() not in known:
                # 不隐藏这一项（用户配了就得能看见），但把问题写进 label
                result.append(Voice(id=voice_id, label=f"{label}（系统无此音色）", provider="system",
                                    extra={"missing": True}))
            else:
                result.append(Voice(id=voice_id, label=label, provider="system"))
        return result

    def synthesize(self, text: str, voice: str, cancel: threading.Event) -> Iterator[AudioChunk]:
        """合成一句话，输出一个 WAV chunk。

        `cancel` 透传给 `synthesize_wav`：它在 say 运行期间每 50ms 轮询一次，
        被 set 时杀掉进程并抛 `InterruptedError`。这里把 InterruptedError 转成
        "静默结束"——对调用方来说取消不是错误，SpeechPipeline 不需要为它走降级。
        """
        content = (text or "").strip()
        if not content or cancel.is_set():
            return
        voice_name = voice or system_tts.DEFAULT_VOICE
        try:
            data = system_tts.synthesize_wav(content, voice_name, cancel)
        except InterruptedError:
            _log.debug("系统语音合成被取消")
            return
        if not data:
            return
        # 采样率与位深是 T03 里写死的：16bit / 22050Hz / 单声道
        yield AudioChunk(data=data, format="wav", sample_rate=22050, channels=1)

    # ---------------------------------------------------------------- 内部

    def _known_voices(self) -> list[str]:
        """系统可用音色（缓存）。

        缓存是必须的：`say -v ?` 要起子进程、输出 180 多行，
        面板每 400ms 刷一次，不缓存会把 CPU 吃满。
        """
        with self._voices_lock:
            if self._system_voices is None:
                try:
                    self._system_voices = system_tts.list_voices()
                except Exception as exc:  # noqa: BLE001 - 非 macOS / say 缺失
                    _log.warning("列出系统音色失败：%s", exc)
                    self._system_voices = []
            return self._system_voices

    def refresh_voices(self) -> list[str]:
        """强制重读系统音色（用户在系统设置里装了新声音后调用）。"""
        with self._voices_lock:
            self._system_voices = None
        return self._known_voices()


def _configured_voices(cfg: dict[str, Any]) -> list[tuple[str, str]]:
    """从配置里取 system 音色。"""
    voices = cfg.get("voices")
    if isinstance(voices, list) and voices:
        result = []
        for item in voices:
            if isinstance(item, dict) and item.get("id"):
                result.append((str(item["id"]), str(item.get("label") or item["id"])))
        return result
    return []
