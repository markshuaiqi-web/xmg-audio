"""VAD：silero 语音/静音跟踪 + 一段话的采集。

`VadTracker` 仍按 silero 的窗口喂。`collect_utterance` 不再把等待期间的噪声整段拼进结果：
只留语音开始前约 200ms 预卷、语音本身，以及很短的收尾。VAD 判成语音的时长不足约 0.35s
就丢掉，避免房间白噪声被当成一句话送进识别器。
"""
from __future__ import annotations

import logging
import queue
import threading
from collections import deque
from typing import Any

import numpy as np

_log = logging.getLogger("xmg.audio.vad")

__all__ = ["MIN_SPEECH_SEC", "PRE_ROLL_SEC", "TAIL_SEC", "VadTracker", "collect_utterance"]

# 语音开始前保留的上下文。太长会把等待时的白噪声送进识别器。
PRE_ROLL_SEC = 0.20
# 实际被 VAD 判成语音的时长短于这个值，就当噪声闪断，返回 None。
MIN_SPEECH_SEC = 0.35
# 说完后留给识别器的收尾。结束判定仍用 end_silence，但不必把整段尾部静音都交出去。
TAIL_SEC = 0.10


class VadTracker:
    """silero VAD 的语音/静音状态跟踪。

    silero 要求按它自己的窗口（`window_size()`，16kHz 下 512 帧）喂入，
    这里用 buffer 把任意大小的块攒够窗口再喂。
    """

    def __init__(self, vad: Any) -> None:
        self.vad = vad
        self.window = int(vad.window_size())
        self.buf = np.empty(0, dtype=np.float32)
        self.reset()

    def reset(self) -> None:
        self.vad.reset()
        self.buf = np.empty(0, dtype=np.float32)

    def feed(self, chunk: np.ndarray) -> bool:
        """喂入一块音频，返回本块是否含语音。"""
        self.buf = np.concatenate([self.buf, chunk.astype(np.float32)])
        out = False
        while len(self.buf) >= self.window:
            win, self.buf = self.buf[: self.window], self.buf[self.window :]
            out = self.vad.is_speech(win)
        return out


def _take_head(chunks: list[np.ndarray], limit: int) -> list[np.ndarray]:
    """取开头最多 `limit` 个采样。收尾要的是刚说完的那一点，不是静音的末尾。"""
    if limit <= 0 or not chunks:
        return []
    out: list[np.ndarray] = []
    got = 0
    for chunk in chunks:
        if got >= limit:
            break
        remain = limit - got
        if len(chunk) <= remain:
            out.append(chunk)
            got += len(chunk)
        else:
            out.append(chunk[:remain])
            got = limit
    return out


def collect_utterance(
    vad_tracker: VadTracker,
    q: queue.Queue[np.ndarray],
    *,
    sr: int = 16000,
    max_wait: float = 8.0,
    max_len: float = 15.0,
    end_silence: float = 0.8,
    cancel: threading.Event | None = None,
    pre_roll: float = PRE_ROLL_SEC,
    min_speech: float = MIN_SPEECH_SEC,
    tail: float = TAIL_SEC,
) -> np.ndarray | None:
    """等待并采集一段完整语音；返回音频，或 None。

    - `max_wait`：一直没人说话就放弃（用户唤醒了又走开）；
    - `max_len`：从开口算起最长录多久，防止有人一直说下去把网关占死；
    - `end_silence`：说完后静音多久算结束；
    - 返回值只含约 `pre_roll` 秒预卷 + 语音（含中间短停顿）+ 约 `tail` 秒收尾。
      等待期间的噪声不进入结果。VAD 语音短于 `min_speech` 时返回 None。
    """
    preroll: deque[np.ndarray] = deque()
    preroll_n = 0
    preroll_limit = max(0, int(pre_roll * sr))
    speech: list[np.ndarray] = []
    speech_n = 0
    gap: list[np.ndarray] = []
    speech_started = False
    silent = 0.0
    waited = 0.0
    spoken_dur = 0.0
    min_speech_n = max(1, int(min_speech * sr))
    tail_n = max(0, int(tail * sr))

    def _finish() -> np.ndarray | None:
        if speech_n < min_speech_n:
            _log.debug("语音太短（%.2fs < %.2fs），丢弃", speech_n / sr, min_speech)
            return None
        parts = list(preroll) + speech + _take_head(gap, tail_n)
        if not parts:
            return None
        return np.concatenate(parts)

    while True:
        if cancel is not None and cancel.is_set():
            return None
        try:
            chunk = q.get(timeout=0.1)
        except queue.Empty:
            waited += 0.1
            if not speech_started and waited >= max_wait:
                return None
            continue
        is_speech = vad_tracker.feed(chunk)
        if not speech_started:
            if not is_speech:
                waited += len(chunk) / sr
                if waited >= max_wait:
                    return None
                preroll.append(chunk)
                preroll_n += len(chunk)
                while preroll_n > preroll_limit and len(preroll) > 1:
                    preroll_n -= len(preroll.popleft())
                continue
            speech_started = True
        spoken_dur += len(chunk) / sr
        if is_speech:
            if gap:
                speech.extend(gap)
                gap = []
            speech.append(chunk)
            speech_n += len(chunk)
            silent = 0.0
        else:
            gap.append(chunk)
            silent += len(chunk) / sr
            if silent >= end_silence:
                return _finish()
        if spoken_dur >= max_len:
            # 到顶了：够长就返回已录的话，不够长仍按噪声丢掉
            _log.debug("采集达到最长 %.1fs，直接返回", max_len)
            return _finish()
