"""Edge TTS Provider：edge-tts 流式合成（在线，作为降级路径）。

为什么要把 async 生成器转成同步迭代器：
`interfaces.TTSProvider.synthesize` 是同步生成器（SpeechPipeline 在播报线程里迭代它），
而 edge-tts 只有 async 接口。这里起一个独立线程跑事件循环，用 queue 把音频块递过来。

为什么线程里要有自己的事件循环而不是 `asyncio.run` 每句一次：
每句话重建一次事件循环 + 新建 aiohttp 连接池，首字延迟会明显变高；
这个线程是常驻的（daemon），随 Provider 创建一次。

cancel 的语义：`cancel.set()` 后迭代器尽快停止产出并返回，不等当前块下载完。
"""
from __future__ import annotations

import asyncio
import logging
import queue
import threading
from collections.abc import Iterator
from typing import Any

from ..interfaces import AudioChunk, Voice
from ..registry import TTS

_log = logging.getLogger("xmg.tts.edge")

__all__ = ["EdgeTTS"]

# 与 legacy 一致的超时：连不上 4s、收数据 8s 就放弃，别让用户干等
_CONNECT_TIMEOUT = 4
_RECEIVE_TIMEOUT = 8
# 队列上限：TTS 吐得比播放快时不能无限攒（一句话最多几十块）
_QUEUE_SIZE = 32


@TTS.register("edge")
class EdgeTTS:
    """`edge_tts.Communicate` 的同步封装。

    `streaming = True`：块一到就吐，SpeechPipeline 能边合成边播，首字延迟最低。
    """

    id = "edge"
    streaming = True

    def __init__(self, name: str, cfg: dict[str, Any] | None = None) -> None:
        self.profile = name
        self.cfg = cfg or {}
        # 允许配置覆盖默认超时（网络差的环境可以调大）
        self.connect_timeout = int(self.cfg.get("connect_timeout", _CONNECT_TIMEOUT))
        self.receive_timeout = int(self.cfg.get("receive_timeout", _RECEIVE_TIMEOUT))

    # ---------------------------------------------------------------- 契约

    def available(self) -> tuple[bool, str]:
        """Edge 不需要 Key，恒可用。

        刻意**不发网络请求**：契约明确要求 available() 不得联网，
        否则面板一刷新就要等一次超时。真正的网络错误留给 synthesize 抛，
        由 SpeechPipeline 降级到 system。
        """
        return True, ""

    def voices(self) -> list[Voice]:
        """返回配置里 `edge:` 开头的音色。"""
        return [
            Voice(id=voice_id, label=label, provider="edge")
            for voice_id, label in _configured_voices(self.cfg)
        ]

    def synthesize(self, text: str, voice: str, cancel: threading.Event) -> Iterator[AudioChunk]:
        """流式合成；`voice` 是不带 `edge:` 前缀的原始 id。"""
        content = (text or "").strip()
        if not content or cancel.is_set():
            return
        yield from self._stream(content, voice, cancel)

    # ---------------------------------------------------------------- 实现

    def _stream(self, text: str, voice: str, cancel: threading.Event) -> Iterator[AudioChunk]:
        """在后台线程跑事件循环，主线程从队列里同步取块。"""
        chunks: queue.Queue[Any] = queue.Queue(maxsize=_QUEUE_SIZE)
        stop = threading.Event()

        def worker() -> None:
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(self._produce(text, voice, cancel, stop, chunks))
            except Exception as exc:  # noqa: BLE001 - 任何异常都要递给主线程
                _put(chunks, stop, exc)
            finally:
                try:
                    loop.close()
                except Exception as exc:  # noqa: BLE001 - 关事件循环失败不影响结果
                    _log.debug("关闭 Edge 事件循环失败：%s", exc)
                _put(chunks, stop, _DONE)

        thread = threading.Thread(target=worker, name="xmg-edge-tts", daemon=True)
        thread.start()
        try:
            while True:
                try:
                    item = chunks.get(timeout=0.1)
                except queue.Empty:
                    if cancel.is_set():
                        return
                    if not thread.is_alive():
                        # 线程已退出但没送来 _DONE（极端情况）：当作结束
                        return
                    continue
                if item is _DONE:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield AudioChunk(data=item, format="mp3", sample_rate=24000)
                if cancel.is_set():
                    return
        finally:
            # 让后台线程别再往里塞：置 stop 并排空队列，否则它会卡在 put 上
            stop.set()
            _drain(chunks)
            thread.join(timeout=2.0)

    async def _produce(
        self,
        text: str,
        voice: str,
        cancel: threading.Event,
        stop: threading.Event,
        chunks: queue.Queue[Any],
    ) -> None:
        """真正的 async 生成器驱动。"""
        import edge_tts

        communicate = edge_tts.Communicate(
            text,
            voice,
            connect_timeout=self.connect_timeout,
            receive_timeout=self.receive_timeout,
            max_retries=0,  # 不重试：降级到 system 比在这里重试更快让用户听到声音
        )
        async for event in communicate.stream():
            if cancel.is_set() or stop.is_set():
                return
            if event.get("type") != "audio":
                continue
            data = event.get("data") or b""
            if not data:
                continue
            # 阻塞 put 会卡住事件循环，所以用 to_thread 包一层；
            # 队列满说明播放端跟不上，此时背压是合理的。
            await asyncio.to_thread(_put, chunks, stop, data)


# ---------------------------------------------------------------- 工具


class _Sentinel:
    """队列结束标记。"""

    __slots__ = ()


_DONE = _Sentinel()


def _put(chunks: queue.Queue[Any], stop: threading.Event, item: Any) -> None:
    """尽力放入队列；队列满或已停止时丢弃，绝不阻塞线程退出。"""
    while not stop.is_set():
        try:
            chunks.put(item, timeout=0.1)
            return
        except queue.Full:
            continue


def _drain(chunks: queue.Queue[Any]) -> None:
    while True:
        try:
            chunks.get_nowait()
        except queue.Empty:
            return


def _configured_voices(cfg: dict[str, Any]) -> list[tuple[str, str]]:
    """从配置里取 edge 音色；没有就返回空（T02 的默认值由上层注入）。"""
    voices = cfg.get("voices")
    if isinstance(voices, list) and voices:
        result = []
        for item in voices:
            if isinstance(item, dict) and item.get("id"):
                result.append((str(item["id"]), str(item.get("label") or item["id"])))
        return result
    return []
