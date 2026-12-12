"""MiMo TTS Provider（mimo-v2.5-tts）：首选音色，支持流式 PCM。

协议要点（与 legacy 一致，改了就出不了声）：
- 走 OpenAI 兼容的 `/v1/chat/completions`，**要念的文本放在 assistant 消息**，
  风格指令放在 user 消息。反过来只会得到一段对风格指令的朗读。
- 鉴权同时带 `Authorization: Bearer` 和 `api-key` 两个头：服务端两种都认，
  但不同部署校验的不一定是同一个，legacy 两个都带，这里保持一致。
- 非流式：`audio.format = wav|mp3`，音频在 `choices[0].message.audio.data`（base64）。
- 流式：`stream: true` + `format: pcm16`，SSE 每块在 `choices[0].delta.audio.data`（base64 PCM）。

为什么要手写 SSE 解析而不用现成库：整个 Provider 只有两条路径、一个端点，
为它引入 openai/httpx 依赖不划算；标准库 urllib + 逐行解析已经够用，
而且能精确控制"cancel 时立刻关连接"这件事。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..interfaces import AudioChunk, Voice
from ..registry import TTS

_log = logging.getLogger("xmg.tts.mimo")

__all__ = ["DEFAULT_BASE_URL", "DEFAULT_MODEL", "DESIGN_MODEL", "MimoTTS"]

DEFAULT_BASE_URL = "https://api.xiaomimimo.com/v1"
DEFAULT_MODEL = "mimo-v2.5-tts"
# 文字描述生成音色（实验性，见任务卡需求 5）
DESIGN_MODEL = "mimo-v2.5-tts-voicedesign"
DEFAULT_STYLE = "语速自然，像在屋里说话，不要播音腔。"
DEFAULT_SAMPLE_RATE = 24000
DEFAULT_TIMEOUT = 25.0

# 4xx 里这几个通常表示"服务端不支持这个参数/模型"，值得回退到非流式
_FALLBACK_STATUS = frozenset({400, 404, 405, 415, 422})


@TTS.register("mimo")
class MimoTTS:
    """MiMo 语音合成。

    `streaming` 由配置决定（`stream: true` 时吐 pcm_s16le 块，否则一次性吐 wav）。
    """

    id = "mimo"

    def __init__(self, name: str, cfg: dict[str, Any] | None = None) -> None:
        self.profile = name
        cfg = cfg or {}
        self.base_url = str(cfg.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        self.model = str(cfg.get("model") or DEFAULT_MODEL)
        self.stream = bool(cfg.get("stream", True))
        self.style_prompt = str(cfg.get("style_prompt") or DEFAULT_STYLE)
        self.timeout = float(cfg.get("timeout_sec") or DEFAULT_TIMEOUT)
        self.sample_rate = int(cfg.get("sample_rate") or DEFAULT_SAMPLE_RATE)
        self.voices_extra = cfg.get("voices_extra") or {}
        self.legacy_hermes_env = bool(cfg.get("legacy_hermes_env", True))
        self._api_key = str(cfg.get("api_key") or "").strip()
        self._key_checked = False

    @property
    def streaming(self) -> bool:  # type: ignore[override]
        return self.stream

    # ---------------------------------------------------------------- Key

    def _resolve_key(self) -> str:
        """按 配置 → 环境变量 → legacy ~/.hermes/.env 的顺序找 Key。

        legacy 那一步是迁移期的便利：用户旧环境把 Key 放在 Hermes 的 .env 里，
        不想让他为了试新网关再抄一遍。可以配置 `legacy_hermes_env: false` 关掉。
        只在真的缺 Key 时才去读文件（`_key_checked` 保证只读一次）。
        """
        if self._api_key:
            return self._api_key
        if not self._key_checked:
            self._key_checked = True
            env_key = os.environ.get("XIAOMI_API_KEY", "").strip()
            if env_key:
                self._api_key = env_key
            elif self.legacy_hermes_env:
                legacy = _read_legacy_env_key()
                if legacy:
                    self._api_key = legacy
                    _log.info("已从 ~/.hermes/.env 读取 XIAOMI_API_KEY（迁移期兼容）")
        return self._api_key

    def available(self) -> tuple[bool, str]:
        """没有 Key 就不可用。不得发网络请求。"""
        if not self._resolve_key():
            return False, "缺少 XIAOMI_API_KEY"
        return True, ""

    # ---------------------------------------------------------------- 音色

    def voices(self) -> list[Voice]:
        """配置里 `mimo:` 前缀的音色。

        `Voice.extra["style"]` 可以覆盖该音色的风格指令（任务卡需求 4）。
        """
        result = []
        for item in self.voices_extra if isinstance(self.voices_extra, list) else []:
            if isinstance(item, dict) and item.get("id"):
                result.append(_make_voice(str(item["id"]), str(item.get("label") or item["id"]),
                                          item.get("style")))
        return result

    # ---------------------------------------------------------------- 合成

    def synthesize(self, text: str, voice: str, cancel: threading.Event) -> Iterator[AudioChunk]:
        """合成一句话。`voice` 是不带 `mimo:` 前缀的原始 id。"""
        content = (text or "").strip()
        if not content or cancel.is_set():
            return
        key = self._resolve_key()
        if not key:
            raise PermissionError("MiMo Key 无效")

        design = voice.startswith("design:")
        style, raw_voice = self._resolve_style(voice)
        if design:
            # voicedesign：描述放在 user 消息里，assistant 仍然是要念的文本
            style = voice[len("design:") :].strip() or style

        if self.stream:
            try:
                yield from self._synthesize_stream(content, raw_voice, style, key, cancel, design)
                return
            except _StreamUnsupported as exc:
                # 4xx 说明这个部署不吃流式参数：退回非流式，用户至少能听到声音
                _log.warning("MiMo 流式不可用（%s），改用非流式", exc)
        yield from self._synthesize_once(content, raw_voice, style, key, cancel, design)

    def _resolve_style(self, voice: str) -> tuple[str, str]:
        """取出该音色的风格覆盖；没有就用全局 style_prompt。"""
        for item in self.voices_extra if isinstance(self.voices_extra, list) else []:
            if isinstance(item, dict) and item.get("id") == voice and item.get("style"):
                return str(item["style"]), voice
        return self.style_prompt, voice

    def _payload(self, text: str, voice: str, style: str, *, stream: bool, design: bool) -> dict[str, Any]:
        """组装请求体。

        messages 顺序是**硬要求**：user = 风格指令，assistant = 要念的文本。
        写反了模型会去朗读风格指令。
        """
        model = DESIGN_MODEL if design else self.model
        fmt = "pcm16" if stream else "wav"
        return {
            "model": model,
            "messages": [
                {"role": "user", "content": style},
                {"role": "assistant", "content": text},
            ],
            "audio": {"format": fmt, "voice": voice},
            **({"stream": True} if stream else {}),
        }

    def _request(self, payload: dict[str, Any], key: str) -> urllib.request.Request:
        return urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
                "api-key": key,  # 两种鉴权头都带，见模块注释
                "Accept": "text/event-stream" if payload.get("stream") else "application/json",
            },
            method="POST",
        )

    def _synthesize_once(
        self, text: str, voice: str, style: str, key: str, cancel: threading.Event, design: bool
    ) -> Iterator[AudioChunk]:
        payload = self._payload(text, voice, style, stream=False, design=design)
        try:
            with urllib.request.urlopen(self._request(payload, key), timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise _translate_http_error(exc) from exc
        except (TimeoutError, urllib.error.URLError) as exc:
            raise TimeoutError(f"MiMo 请求超时或无法连接：{exc}") from exc
        if cancel.is_set():
            return
        try:
            body = json.loads(raw)
            data = body["choices"][0]["message"]["audio"]["data"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(f"MiMo 返回结构不符合预期：{exc}") from exc
        if not data:
            raise RuntimeError("MiMo 没有返回音频")
        yield AudioChunk(data=base64.b64decode(data), format="wav", sample_rate=self.sample_rate)

    def _synthesize_stream(
        self,
        text: str,
        voice: str,
        style: str,
        key: str,
        cancel: threading.Event,
        design: bool,
    ) -> Iterator[AudioChunk]:
        payload = self._payload(text, voice, style, stream=True, design=design)
        try:
            response = urllib.request.urlopen(self._request(payload, key), timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in _FALLBACK_STATUS:
                raise _StreamUnsupported(f"HTTP {exc.code}") from exc
            raise _translate_http_error(exc) from exc
        except (TimeoutError, urllib.error.URLError) as exc:
            raise TimeoutError(f"MiMo 请求超时或无法连接：{exc}") from exc

        emitted = 0
        try:
            for line in response:
                if cancel.is_set():
                    return
                chunk = _parse_sse_line(line)
                if chunk is None:
                    continue
                data = _extract_delta_audio(chunk)
                if not data:
                    continue
                emitted += 1
                yield AudioChunk(
                    data=base64.b64decode(data),
                    format="pcm_s16le",
                    sample_rate=self.sample_rate,
                    channels=1,
                )
        except (TimeoutError, urllib.error.URLError) as exc:
            raise TimeoutError(f"MiMo 流式中断：{exc}") from exc
        finally:
            # cancel 或正常结束都要立刻关连接，否则服务端会继续推流直到超时
            try:
                response.close()
            except Exception as exc:  # noqa: BLE001
                _log.debug("关闭 MiMo 流失败：%s", exc)
        if emitted == 0:
            # 一条音频都没收到：当作这个部署不支持流式，让上层回退
            raise _StreamUnsupported("流式响应里没有音频数据")


# ---------------------------------------------------------------- 工具


class _StreamUnsupported(Exception):
    """服务端不支持流式（或流式返回空），应回退到非流式。"""


def _parse_sse_line(line: bytes) -> dict[str, Any] | None:
    """解析一行 SSE，返回 JSON 对象；非 data 行返回 None。"""
    text = line.decode("utf-8", "replace").strip()
    if not text.startswith("data:"):
        return None
    payload = text[len("data:") :].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        parsed = json.loads(payload)
    except ValueError:
        _log.debug("跳过无法解析的 SSE 行：%r", text[:120])
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_delta_audio(chunk: dict[str, Any]) -> str:
    """从流式块里取 base64 音频。取不到返回空串。"""
    try:
        audio = chunk["choices"][0]["delta"]["audio"]
    except (KeyError, IndexError, TypeError):
        return ""
    if not isinstance(audio, dict):
        return ""
    return str(audio.get("data") or "")


def _translate_http_error(exc: urllib.error.HTTPError) -> Exception:
    """把 HTTP 错误翻成契约要求的异常类型。"""
    if exc.code in (401, 403):
        return PermissionError("MiMo Key 无效")
    if exc.code == 408 or exc.code == 504:
        return TimeoutError(f"MiMo 超时（HTTP {exc.code}）")
    detail = ""
    try:
        detail = exc.read().decode("utf-8", "replace")[:300]
    except Exception as read_exc:  # noqa: BLE001 - 读不到响应体就只报状态码
        _log.debug("读取 MiMo 错误响应体失败：%s", read_exc)
    return RuntimeError(f"MiMo 请求失败（HTTP {exc.code}）：{detail or exc.reason}")


def _make_voice(voice_id: str, label: str, style: Any) -> Voice:
    extra = {"style": str(style)} if style else {}
    return Voice(id=voice_id, label=label, provider="mimo", extra=extra)


def _read_legacy_env_key() -> str:
    """从 ~/.hermes/.env 读 XIAOMI_API_KEY（迁移期兼容）。"""
    path = Path.home() / ".hermes" / ".env"
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or not stripped.startswith("XIAOMI_API_KEY="):
                continue
            return stripped.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        return ""
    return ""
