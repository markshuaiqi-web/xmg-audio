"""OpenAI 兼容语音合成 Provider（POST {base_url}/audio/speech）。

用于对接任意自定义端口的本地或远程 TTS 服务（如 Kokoro-FastAPI、Fish Speech、
CosyVoice、GPT-SoVITS、LocalAI、OpenAI TTS 等），只需在设置页填写
`http://127.0.0.1:<端口>/v1` 与模型名即可直接使用，本地免鉴权服务无需 API Key。
"""
from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

from ..interfaces import AudioChunk, AudioFormat, Voice
from ..registry import TTS

_log = logging.getLogger("xmg.tts.openai_tts")

__all__ = ["OpenAiTTS"]

DEFAULT_MODEL = "tts-1"
DEFAULT_FORMAT = "wav"
DEFAULT_SAMPLE_RATE = 24000
DEFAULT_TIMEOUT = 25.0

_FORMAT_MAP: dict[str, AudioFormat] = {
    "wav": "wav",
    "mp3": "mp3",
    "pcm": "pcm_s16le",
    "pcm_s16le": "pcm_s16le",
}


@TTS.register("openai_tts")
class OpenAiTTS:
    """标准 OpenAI `/audio/speech` TTS Provider，支持任意自定义 HTTP 端口。"""

    streaming = True

    def __init__(self, name: str, cfg: dict[str, Any] | None = None) -> None:
        self.id = name
        self.profile = name
        cfg = cfg or {}
        self.base_url = str(cfg.get("base_url") or "").rstrip("/")
        self.api_key = str(cfg.get("api_key") or "").strip()
        self.model = str(cfg.get("model") or DEFAULT_MODEL)
        self.response_format = str(cfg.get("response_format") or DEFAULT_FORMAT).lower()
        self.speed = float(cfg.get("speed") or 1.0)
        self.timeout = float(cfg.get("timeout_sec") or DEFAULT_TIMEOUT)
        self.sample_rate = int(cfg.get("sample_rate") or DEFAULT_SAMPLE_RATE)
        self._voices_cfg = cfg.get("voices") if isinstance(cfg.get("voices"), list) else []

    def available(self) -> tuple[bool, str]:
        """只要配了接口地址即可用（本地自定义端口通常免 API Key）。"""
        if not self.base_url:
            return False, f"缺少 {self.id} 的接口地址（base_url）"
        return True, ""

    def voices(self) -> list[Voice]:
        result: list[Voice] = []
        for item in self._voices_cfg:
            if isinstance(item, dict) and item.get("id"):
                vid = str(item["id"])
                result.append(Voice(id=vid, label=str(item.get("label") or vid), provider=self.id))
        return result

    def synthesize(self, text: str, voice: str, cancel: threading.Event) -> Iterator[AudioChunk]:
        content = (text or "").strip()
        if not content or cancel.is_set():
            return
        if not self.base_url:
            raise RuntimeError(f"TTS {self.id} 缺少 base_url")

        api_fmt = "pcm" if self.response_format == "pcm_s16le" else self.response_format
        chunk_fmt: AudioFormat = _FORMAT_MAP.get(self.response_format, "wav")
        payload = {
            "model": self.model,
            "input": content,
            "voice": voice or "alloy",
            "response_format": api_fmt,
            "speed": self.speed,
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            f"{self.base_url}/audio/speech",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            resp = urllib.request.urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise PermissionError(f"{self.id} Key 无效（HTTP {exc.code}）") from exc
            raise RuntimeError(f"{self.id} 合成失败（HTTP {exc.code}）") from exc
        except (TimeoutError, urllib.error.URLError) as exc:
            raise TimeoutError(f"{self.id} 请求超时或无法连接：{exc}") from exc

        try:
            if chunk_fmt == "wav":
                # WAV 需要完整 RIFF 头再交给播放器
                data = resp.read()
                if cancel.is_set() or not data:
                    return
                yield AudioChunk(data=data, format="wav", sample_rate=self.sample_rate, channels=1)
                return
            # mp3 / pcm_s16le 边收边吐
            while not cancel.is_set():
                block = resp.read(4096)
                if not block:
                    break
                yield AudioChunk(data=block, format=chunk_fmt, sample_rate=self.sample_rate, channels=1)
        finally:
            try:
                resp.close()
            except Exception as exc:  # noqa: BLE001
                _log.debug("关闭 %s 响应失败：%s", self.id, exc)
