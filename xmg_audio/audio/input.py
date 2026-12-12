"""麦克风输入：sounddevice 回调 → queue。

为什么用 queue 而不是让调用方直接读流：主循环要同时看「停」、看超时、看退出，
阻塞读会把整个状态机卡住。queue 让主循环能用 `get(timeout=...)` 保持响应。
"""
from __future__ import annotations

import logging
import queue
import threading
from typing import Any, Self

import numpy as np
import sounddevice as sd

_log = logging.getLogger("xmg.audio.input")

__all__ = ["DEFAULT_CHUNK", "DEFAULT_SR", "AudioInput"]

DEFAULT_SR = 16000
DEFAULT_CHUNK = 512  # 32ms @16kHz，与 legacy 一致


class AudioInput:
    """单声道 float32 麦克风输入。

    回调只做 `queue.put`：音频回调在实时线程里，任何耗时操作都会造成爆音/丢帧。
    """

    def __init__(
        self,
        device: str | int | None = None,
        sr: int = DEFAULT_SR,
        chunk: int = DEFAULT_CHUNK,
        *,
        maxsize: int = 512,
    ) -> None:
        self.device = device
        self.sr = int(sr)
        self.chunk = int(chunk)
        self.queue: queue.Queue[np.ndarray] = queue.Queue(maxsize=maxsize)
        self._stream: sd.InputStream | None = None
        self._dropped = 0
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- 生命周期

    def start(self) -> None:
        """打开麦克风。重复调用无副作用。"""
        with self._lock:
            if self._stream is not None:
                return
            stream = sd.InputStream(
                samplerate=self.sr,
                channels=1,
                dtype="float32",
                blocksize=self.chunk,
                device=self.device,
                callback=self._callback,
            )
            stream.start()
            self._stream = stream
        _log.info("麦克风已打开：%dHz, %d 帧/块, device=%r", self.sr, self.chunk, self.device)

    def stop(self) -> None:
        """关闭麦克风；幂等。"""
        with self._lock:
            stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            stream.stop()
            stream.close()
        except Exception as exc:  # noqa: BLE001 - 设备可能已被拔掉
            _log.warning("关闭麦克风失败：%s", exc)
        _log.info("麦克风已关闭")

    def drain(self) -> int:
        """清空队列（丢弃积压），返回丢掉多少块。

        唤醒播报「我在」之后必须 drain：否则播报期间收到的声音会被当成指令，
        而那段其实是扬声器回采。
        """
        dropped = 0
        while True:
            try:
                self.queue.get_nowait()
                dropped += 1
            except queue.Empty:
                return dropped

    def read(self, timeout: float = 0.1) -> np.ndarray | None:
        """取一块音频；超时返回 None（主循环靠它保持响应）。"""
        try:
            return self.queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # ---------------------------------------------------------------- 内部

    def _callback(self, indata: Any, _frames: int, _time_info: Any, status: Any) -> None:
        if status:
            _log.debug("麦克风状态：%s", status)
        try:
            # 队列满说明消费端跟不上：丢新的（保留旧的），并记数。
            # 反过来丢旧的会打乱时间轴，而语音是按顺序解码的。
            self.queue.put_nowait(indata[:, 0].copy())
        except queue.Full:
            self._dropped += 1

    @property
    def dropped(self) -> int:
        """累计因队列满被丢掉的块数，排查卡顿用。"""
        return self._dropped

    @property
    def running(self) -> bool:
        return self._stream is not None


def list_input_devices() -> list[dict[str, Any]]:
    """列出可用的输入设备（`xmg mic-test` 用）。"""
    devices = []
    try:
        for index, info in enumerate(sd.query_devices()):
            if int(info.get("max_input_channels") or 0) > 0:
                devices.append({"index": index, "name": info.get("name", ""),
                                "channels": int(info["max_input_channels"]),
                                "default_sr": int(info.get("default_samplerate") or 0)})
    except Exception as exc:  # noqa: BLE001 - 没有声卡的环境
        _log.warning("枚举输入设备失败：%s", exc)
    return devices
