"""ASR：sherpa paraformer 中文识别 + 短音频前置过滤。

两个 legacy 里被反复踩到的点，这里都收口掉：

1. **短音频/静音直接返回空串**。legacy 里对极短音频也照样建流解码，
   paraformer 偶尔会在这种输入上抛 Reshape 异常（`legacy_voice_excerpt.log`
   里那一大片 onnxruntime 报错就是这个），而且返回的往往是乱码。
   先按 0.15s 与 RMS≈0 过滤，异常和噪声一起消失。

2. **把 onnxruntime 日志压到 ERROR**。sherpa 内部会打印大量
   `Non-zero status code returned while running Reshape node` 之类的行，
   污染网关日志。它在 Python 侧走的是 C++ 的日志系统，只能通过
   `sherpa_onnx.set_log_level` 控制；没有这个 API 的老版本退化为调
   onnxruntime 的 `set_default_logger_severity`。
"""
from __future__ import annotations

import logging
import math
from typing import Any, Protocol, runtime_checkable

import numpy as np

_log = logging.getLogger("xmg.audio.asr")

__all__ = [
    "ASR",
    "MIN_RMS",
    "MIN_SECONDS",
    "NOISE_FRAME_SEC",
    "NOISE_RMS_MAX",
    "STEADY_CV_MAX",
    "SherpaParaformer",
    "is_loop_hallucination",
    "is_steady_low_energy_noise",
    "silence_onnxruntime_logs",
]

# 短于这个时长直接判为"没有内容"（legacy 里 0.3s 以下基本是噪声）
MIN_SECONDS = 0.15
# RMS 低于这个值当作数字静音。float32 满量程 1.0，1e-4 约 -80dBFS。
# 房间白噪声通常远高于这个值，所以它挡不住识别器循环幻觉。
MIN_RMS = 1e-4
# 稳态低能量噪声门。20ms 帧能量的变异系数：白噪声约 0.04，平滑房间底噪约 0.2–0.4，
# 正常音量的中文短句约 0.85 以上。只在整体 RMS 低于正常说话（约 -26 dBFS）时生效，
# 避免把响度正常、但某一小段比较平的声音切掉。
NOISE_RMS_MAX = 0.05
STEADY_CV_MAX = 0.50
NOISE_FRAME_SEC = 0.02
# Paraformer 在白噪声上会循环吐这些字。占绝大多数时当幻觉丢掉。
_LOOP_CHARS = frozenset("的我好嗯啊呃哦呀呢吧了有是对啦喂额")


@runtime_checkable
class ASR(Protocol):
    """语音识别器。"""

    def transcribe(self, samples: np.ndarray) -> str: ...


class SherpaParaformer:
    """sherpa-onnx paraformer 封装。

    `recognizer` 允许注入，测试里不必加载 300MB 模型。
    """

    def __init__(self, recognizer: Any, *, sr: int = 16000) -> None:
        self.recognizer = recognizer
        self.sr = int(sr)

    def transcribe(self, samples: np.ndarray) -> str:
        """识别一段音频；太短或静音返回 ""。"""
        audio = np.asarray(samples, dtype=np.float32).reshape(-1)
        if audio.size == 0:
            return ""
        if audio.size / self.sr < MIN_SECONDS:
            _log.debug("音频太短（%.3fs），跳过识别", audio.size / self.sr)
            return ""
        rms = float(np.sqrt(np.mean(np.square(audio))))
        if not math.isfinite(rms) or rms < MIN_RMS:
            _log.debug("音频近似静音（rms=%.2e），跳过识别", rms)
            return ""
        if is_steady_low_energy_noise(audio, sr=self.sr):
            _log.debug("稳态低能量噪声，跳过识别")
            return ""
        try:
            stream = self.recognizer.create_stream()
            stream.accept_waveform(self.sr, audio)
            self.recognizer.decode_stream(stream)
        except Exception as exc:  # noqa: BLE001 - 模型内部异常不该带崩网关
            _log.warning("识别失败：%s", exc)
            return ""
        result = getattr(stream, "result", None)
        text = str(getattr(result, "text", "") or "").strip()
        if is_loop_hallucination(text):
            # 白噪声进 Paraformer 会循环吐「的 / 我 / 好」。这里丢掉，会话层还会再滤一次。
            _log.info("丢弃重复字幻觉：%r", text)
            return ""
        return text


def noise_envelope(samples: np.ndarray, sr: int = 16000) -> tuple[float, float]:
    """返回 (整体 RMS, 20ms 帧 RMS 的变异系数)。"""
    audio = np.asarray(samples, dtype=np.float32).reshape(-1)
    if audio.size == 0:
        return 0.0, 0.0
    rms = float(np.sqrt(np.mean(np.square(audio))))
    frame = max(1, int(NOISE_FRAME_SEC * sr))
    if audio.size < frame * 4:
        # 太短，看不出是不是稳态；交给 MIN_SECONDS，不要误判成噪声。
        return rms, 1.0
    count = audio.size // frame
    frames = audio[: count * frame].reshape(count, frame)
    frame_rms = np.sqrt(np.mean(np.square(frames), axis=1))
    mean = float(np.mean(frame_rms))
    if mean < 1e-8:
        return rms, 0.0
    return rms, float(np.std(frame_rms) / mean)


def is_steady_low_energy_noise(samples: np.ndarray, sr: int = 16000) -> bool:
    """明显的稳态低能量噪声（房间白噪声一类）。正常音量、有起伏的短句返回 False。"""
    rms, cv = noise_envelope(samples, sr)
    if not math.isfinite(rms) or not math.isfinite(cv):
        return True
    return rms < NOISE_RMS_MAX and cv < STEADY_CV_MAX


def is_loop_hallucination(text: str) -> bool:
    """识别结果是不是单字大量循环，或「的 / 我 / 好 / 嗯」一类占了绝大多数。

    这是白噪声进 Paraformer 之后的实际失败形态，例如
    「好的好的的的的的的的的的我我我我我我有有有的的我我我我的的的我的好了」。
    短确认（「好的」「嗯」）不够长，不会被丢掉。
    """
    chars = [ch for ch in text if not ch.isspace() and ch not in "，。！？、,.!?;；：:\"'“”"]
    count = len(chars)
    if count < 8:
        return False
    freq: dict[str, int] = {}
    for ch in chars:
        freq[ch] = freq.get(ch, 0) + 1
    top = max(freq.values())
    if top >= 6 and top / count >= 0.55:
        return True
    loop = sum(freq.get(ch, 0) for ch in _LOOP_CHARS)
    return loop / count >= 0.75


def silence_onnxruntime_logs(level: int = 3) -> None:
    """把 onnxruntime 日志压到 ERROR 及以上（3 = ERROR）。

    `level` 是 onnxruntime 的 severity 数值：0=VERBOSE 1=INFO 2=WARNING 3=ERROR 4=FATAL。
    优先用 sherpa 自己的开关（它会同时管住 C++ 侧），没有就退回 onnxruntime。
    """
    try:
        import sherpa_onnx as so

        setter = getattr(so, "set_log_level", None)
        if callable(setter):
            # sherpa 的等级是字符串：verbose/debug/info/warning/error/fatal
            setter("error" if level >= 3 else "warning")
            return
    except ImportError:
        pass
    try:
        import onnxruntime

        options = onnxruntime.SessionOptions()
        options.log_severity_level = level
        onnxruntime.set_default_logger_severity(level)
    except (ImportError, AttributeError) as exc:
        _log.debug("无法调整 onnxruntime 日志级别：%s", exc)
