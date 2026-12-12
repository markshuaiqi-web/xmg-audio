"""唤醒词：sherpa-onnx 中文 KWS 封装 + 回看缓冲。

为什么需要回看缓冲：KWS 命中时，用户其实已经把唤醒词说完了；声纹验证需要
**包含唤醒词的那段音频**才有意义。所以一边喂 KWS 一边把块存进环形缓冲，
命中时把最近 ROLLBACK_SECS 秒取出来交给声纹。
"""
from __future__ import annotations

import logging
import os
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

_log = logging.getLogger("xmg.audio.wake")

__all__ = ["ROLLBACK_SECS", "WakeWord", "write_keywords_file"]

ROLLBACK_SECS = 2.0
DEFAULT_SR = 16000
DEFAULT_CHUNK = 512
DEFAULT_THRESHOLD = 0.35


class WakeWord:
    """封装 sherpa KWS：喂块、判命中、取回看音频。

    `feed()` 的调用顺序与 legacy 一致（先 accept 再 while is_ready 循环 decode），
    这个顺序是官方示例给的，改了就可能在多帧命中时漏掉结果。
    """

    def __init__(
        self,
        spotter: Any,
        *,
        sr: int = DEFAULT_SR,
        chunk: int = DEFAULT_CHUNK,
        rollback_secs: float = ROLLBACK_SECS,
    ) -> None:
        self.spotter = spotter
        self.sr = int(sr)
        self.chunk = int(chunk)
        self.rollback_secs = float(rollback_secs)
        self._stream = spotter.create_stream()
        # maxlen 用块数算：每块 chunk 帧，回看 rollback_secs 秒
        self._rollback: deque[np.ndarray] = deque(maxlen=max(1, int(self.rollback_secs * self.sr // self.chunk)))

    def feed(self, chunk: np.ndarray) -> str | None:
        """喂入一块音频；命中返回唤醒词文本，否则 None。

        命中后自动 reset_stream，并把这最后一块也放进回看缓冲，
        这样 `lookback()` 拿到的是"说完唤醒词为止"的完整片段。
        """
        self._stream.accept_waveform(self.sr, chunk)
        hit: str | None = None
        while self.spotter.is_ready(self._stream):
            self.spotter.decode_stream(self._stream)
            result = self.spotter.get_result(self._stream)
            if result:
                hit = result
                break
        if hit:
            _log.debug("唤醒命中：%r", hit)
            self.spotter.reset_stream(self._stream)
        self._rollback.append(chunk)
        return hit

    def lookback(self) -> np.ndarray:
        """回看缓冲里的音频（声纹验证用）。空缓冲返回空数组。"""
        if not self._rollback:
            return np.empty(0, dtype=np.float32)
        return np.concatenate(list(self._rollback))

    def reset(self) -> None:
        """清空 KWS 状态与回看缓冲。"""
        self.spotter.reset_stream(self._stream)
        self._rollback.clear()

    @property
    def buffered_secs(self) -> float:
        return sum(len(c) for c in self._rollback) / self.sr


def write_keywords_file(
    keywords: Sequence[str],
    path: str | os.PathLike[str],
    *,
    tokens_file: str | os.PathLike[str] | None = None,
) -> Path:
    """复用可离线运行的词表生成器，保留原有调用接口。"""
    from .wakeword_tool import write_keywords

    if not tokens_file:
        raise ValueError("生成关键词需要 tokens_file（sherpa KWS 的 tokens.txt）")
    return write_keywords(list(keywords), Path(path), tokens_file=Path(tokens_file))


def resolve_keywords_file(
    configured: str | os.PathLike[str] | None,
    *,
    fallback: str | os.PathLike[str] | None = None,
) -> Path:
    """定位可用的 keywords.txt：优先配置路径，其次 fallback。

    找不到就抛错——没有关键词文件 KWS 根本建不起来，早点报比运行时空转好。
    """
    for candidate in (configured, fallback):
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if path.is_file():
            return path
    raise FileNotFoundError(
        f"找不到唤醒词文件：configured={configured!r} fallback={fallback!r}。"
        "请在配置里设置 wake.keywords_file，或先运行 xmg wakeword（T18）。"
    )


# ---------------------------------------------------------------- 一次性构建


def build_frontend(cfg: Any, *, models_dir: Path | None = None) -> dict[str, Any]:
    """按配置一次构建唤醒/声纹/ASR/VAD 全部模型。

    放在本模块而不是新开一个 `frontend.py`：任务卡的交付物清单里只有
    input/wake/vad/voiceprint/asr 五个模块，没有专门的组装模块；而 KWS 是整条
    链路（唤醒 → 声纹 → VAD → ASR）的入口，把组装放这里最不容易找错地方。

    返回 dict 而不是元组：字段会随任务卡增加，dict 让调用方按名字取，
    T07 加东西时不必改所有调用点。

    模型路径一律来自 `models_dir()` + 配置里的可选项，不在代码里写死路径。
    """
    import sherpa_onnx as so

    from ..platform import paths
    from .asr import SherpaParaformer, silence_onnxruntime_logs
    from .vad import VadTracker
    from .voiceprint import Voiceprint, legacy_voiceprint_path

    root = Path(models_dir) if models_dir is not None else paths.models_dir(
        getattr(cfg.wake, "models_dir", None) if cfg is not None else None
    )
    wake_cfg = cfg.wake
    asr_cfg = cfg.asr

    kws_dir = root / getattr(wake_cfg, "kws_dir", "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01")
    asr_dir = root / getattr(asr_cfg, "paraformer_dir", "sherpa-onnx-paraformer-zh-small-2024-03-09")
    speaker_model = root / getattr(wake_cfg.voiceprint, "speaker_model", "speaker.onnx")
    vad_model = root / getattr(asr_cfg, "vad_model", "silero_vad.onnx")

    # 优先顺序：配置显式指定 → T18 生成的 data_dir()/keywords.txt → 应用内置词表
    data_keywords = paths.data_dir() / "keywords.txt"
    configured_kw = getattr(wake_cfg, "keywords_file", None)
    keywords_file = resolve_keywords_file(
        configured_kw or (data_keywords if data_keywords.is_file() else None),
        fallback=_repo_keywords(),
    )
    # 把日志压到 ERROR，否则 paraformer 的 Reshape 报错会刷屏（见任务卡引用）
    silence_onnxruntime_logs()

    spotter = so.KeywordSpotter(
        tokens=str(kws_dir / "tokens.txt"),
        encoder=str(kws_dir / "encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
        decoder=str(kws_dir / "decoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
        joiner=str(kws_dir / "joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
        keywords_file=str(keywords_file),
        keywords_threshold=float(getattr(wake_cfg, "threshold", DEFAULT_THRESHOLD)),
        num_threads=2,
    )
    recognizer = so.OfflineRecognizer.from_paraformer(
        paraformer=str(asr_dir / "model.int8.onnx"),
        tokens=str(asr_dir / "tokens.txt"),
        num_threads=2,
    )
    extractor = so.SpeakerEmbeddingExtractor(
        so.SpeakerEmbeddingExtractorConfig(model=str(speaker_model), num_threads=2)
    )
    vad_cfg = so.VadModelConfig(
        silero_vad=so.SileroVadModelConfig(
            model=str(vad_model),
            threshold=0.5,
            min_silence_duration=0.5,
            min_speech_duration=0.25,
        )
    )
    vad = so.VadModel.create(vad_cfg)

    wake = WakeWord(spotter, rollback_secs=ROLLBACK_SECS)
    voiceprint = Voiceprint(
        extractor,
        path=paths.data_dir() / "voiceprint.json",
        threshold=float(wake_cfg.voiceprint.threshold),
        legacy_path=legacy_voiceprint_path(),
    )
    return {
        "wake": wake,
        "voiceprint": voiceprint,
        "vad": VadTracker(vad),
        "asr": SherpaParaformer(recognizer),
        "keywords_file": keywords_file,
        "models_dir": root,
    }


def _repo_keywords() -> Path | None:
    """随应用分发的默认唤醒词。"""
    candidate = Path(__file__).resolve().parents[2] / "assets" / "keywords.txt"
    return candidate if candidate.is_file() else None
