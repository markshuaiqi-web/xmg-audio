"""统一音频播放器：sounddevice 常开输出流 + 线程安全缓冲 + 增量解码。

为什么不用 afplay / ffplay / say 播（legacy 的做法，见 legacy/streaming_speech.py）：
每句话起一个子进程，首声延迟 100ms 起步，`stop` 还得靠 kill 子进程，做不到 50ms 内静音；
而且子进程互相抢音频设备，连续播两句中间会有可听见的断点。改成进程内常开的
OutputStream，缓冲里没数据就补零，打断只是把缓冲清空，天然满足 < 50ms。

三条解码路径对应三个 Provider：
- `pcm_s16le`：MiMo 流式直通，**首要路径**，零解码开销；
- `wav`：系统 say / 一次性合成；
- `mp3`：Edge 流式，按字节到达，需增量解码（见 `_Mp3Decoder`）。
"""
from __future__ import annotations

import logging
import struct
import threading
from collections import deque

import miniaudio
import numpy as np
import sounddevice as sd

from ..interfaces import AudioChunk

_log = logging.getLogger("xmg.audio.player")

__all__ = ["SoundDevicePlayer"]

# 播放线程每次向声卡要的帧数：24000Hz 下 480 帧 = 20ms，
# 与 Core Audio 默认缓冲同量级，够小以压住打断延迟，够大以避免爆音。
_BLOCK_FRAMES = 480


class _Ring:
    """float32 单声道环形缓冲。

    用 deque 而不是自己维护读写指针：deque 的 append/popleft 在 CPython 里是原子的，
    音频回调线程与喂数据的线程可以并发访问，锁只用来保护“取一整块”这个复合操作，
    临界区极短——音频回调里绝不能做可能阻塞的操作。
    """

    def __init__(self) -> None:
        self._chunks: deque[np.ndarray] = deque()
        self._lock = threading.Lock()

    def write(self, samples: np.ndarray) -> None:
        if samples.size == 0:
            return
        with self._lock:
            self._chunks.append(samples)

    def read(self, count: int) -> tuple[np.ndarray, bool]:
        """取 `count` 帧；不够就补零，并返回是否发生了欠载。"""
        out = np.zeros(count, dtype=np.float32)
        filled = 0
        underrun = False
        with self._lock:
            while filled < count and self._chunks:
                head = self._chunks[0]
                need = count - filled
                if head.size <= need:
                    out[filled : filled + head.size] = head
                    filled += head.size
                    self._chunks.popleft()
                else:
                    out[filled : filled + need] = head[:need]
                    self._chunks[0] = head[need:]
                    filled = count
            if filled < count:
                underrun = True
        return out, underrun

    def clear(self) -> None:
        with self._lock:
            self._chunks.clear()

    def __len__(self) -> int:
        with self._lock:
            return sum(chunk.size for chunk in self._chunks)


class _Mp3Decoder:
    """MP3 增量解码：累计字节，整段重解，只交出新增的帧。

    为什么“整段重解”而不是喂给 miniaudio 的有状态流：
    实测 miniaudio.decode 对**截断的** MP3 前缀解码结果与完整文件逐字节一致
    （1024/2048/4096/8192/11232 字节前缀的 maxdiff 都是 0），所以“重解前缀 + 只取新增”
    与真流式等价，而且没有额外的解码线程和队列要管、cancel 天然即时。
    代价是 O(n²)：实测 180KB（约 60s 语音）按 1KB 块喂入，累计解码 353ms，
    摊到 60s 里是 0.6% CPU，可以接受；更长的音频由 `_REDECODE_HINT_BYTES` 提示。
    """

    def __init__(self) -> None:
        self._buf = b""
        self._emitted = 0  # 已经交出去的帧数

    def reset(self) -> None:
        self._buf = b""
        self._emitted = 0

    def feed(self, data: bytes, sample_rate: int) -> np.ndarray:
        """喂入新字节，返回本次新增的 float32 单声道样本（可能为空）。"""
        self._buf += data
        if len(self._buf) > _REDECODE_HINT_BYTES:
            # 只在真的超长时提醒一次，别每块都刷
            _log.debug("MP3 缓冲已达 %d 字节，重解码开销将随长度平方增长", len(self._buf))
        try:
            decoded = miniaudio.decode(
                self._buf,
                output_format=miniaudio.SampleFormat.FLOAT32,
                nchannels=1,
                sample_rate=sample_rate,
            )
        except miniaudio.DecodeError:
            # 数据还不完整（只到了半个帧）是常态，等下一块；不是错误
            return np.zeros(0, dtype=np.float32)
        samples = np.frombuffer(decoded.samples, dtype=np.float32)
        if samples.size <= self._emitted:
            return np.zeros(0, dtype=np.float32)
        fresh = samples[self._emitted :]
        self._emitted = samples.size
        return fresh


# 超过这个长度还继续“整段重解”就该换成有状态解码器了；仅用于日志提示
_REDECODE_HINT_BYTES = 512 * 1024


class SoundDevicePlayer:
    """`interfaces.AudioPlayer` 的 macOS 实现。

    线程模型：`feed`/`finish`/`stop` 在调用方线程（SpeechPipeline 的播报线程），
    真正的取样在 sounddevice 的音频回调线程；两者只通过 `_Ring` 交换数据。
    """

    def __init__(
        self,
        output_device: str | int | None = None,
        sample_rate: int = 24000,
        on_first_audio: object = None,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.output_device = output_device
        self.on_first_audio = on_first_audio

        self._ring = _Ring()
        self._mp3 = _Mp3Decoder()
        self._lock = threading.Lock()
        self._stream: sd.OutputStream | None = None
        self._started = False  # 已真正向声卡送出过非零样本
        self._finished = False  # 本轮已 finish，且不会再喂数据
        self._first_audio_fired = False
        self._underruns = 0
        self._silence = threading.Event()
        self._silence.set()

    # ------------------------------------------------------------ AudioPlayer

    def feed(self, chunk: AudioChunk) -> None:
        """喂入一块音频。可多次调用；自动解码、混单声道、重采样。"""
        samples = self._decode(chunk)
        if samples.size == 0:
            return
        with self._lock:
            if self._finished:
                # 上一轮已 finish，这一块属于新一轮：把“说过话”的状态复位，
                # 这样 on_first_audio 每轮都会再触发一次
                self._finished = False
                self._started = False
                self._first_audio_fired = False
            self._silence.clear()
        self._ring.write(samples)
        self._ensure_stream()

    def finish(self) -> None:
        """本轮不再有数据。缓冲播空后 `playing` 变 False。"""
        # 本轮不会再喂 MP3 字节，立刻清空解码缓冲，避免下一轮拼接到上一轮末尾
        self._mp3.reset()
        with self._lock:
            self._finished = True
            no_stream = self._stream is None
        if no_stream:
            # 无输出设备降级时没有回调会触发，直接清空并唤醒 wait_done
            self._ring.clear()
            self._silence.set()

    def stop(self) -> None:
        """立刻静音（目标 < 50ms）：清空缓冲与解码残留，之后可再 feed。

        不需要关流：回调下一次拿到空缓冲就输出静音，20ms 一个块，
        所以最坏延迟是一个块周期，远小于 50ms 目标。
        """
        self._ring.clear()
        self._mp3.reset()
        with self._lock:
            self._started = False
            self._finished = False
            self._first_audio_fired = False
            self._silence.set()

    @property
    def playing(self) -> bool:
        """已出声且未播完。

        先读缓冲长度再拿自己的锁：`len(self._ring)` 内部会取环形缓冲的锁，
        嵌套两把锁容易和音频回调形成锁序反转，宁可多读一次状态。
        """
        buffered = len(self._ring)
        with self._lock:
            if not self._started:
                return False
            if not self._finished:
                return True
            return buffered > 0

    # ------------------------------------------------------------ 扩展（测试/收尾用）

    def wait_done(self, timeout: float = 10.0) -> bool:
        """等本轮播完；返回是否在超时前播完。goodbye 之类的等待用它。"""
        return self._silence.wait(timeout)

    def close(self) -> None:
        """释放音频设备。幂等。"""
        self.stop()
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception as exc:  # noqa: BLE001 - 关设备失败不该拖垮退出流程
                _log.warning("关闭输出流失败：%s", exc)

    @property
    def underruns(self) -> int:
        """累计欠载次数，排查卡顿用。"""
        return self._underruns

    # ------------------------------------------------------------ 解码

    def _decode(self, chunk: AudioChunk) -> np.ndarray:
        fmt = chunk.format
        if fmt == "pcm_s16le":
            return self._pcm16_to_float(chunk.data, chunk.sample_rate, chunk.channels)
        if fmt == "wav":
            return self._decode_wav(chunk)
        if fmt == "mp3":
            fresh = self._mp3.feed(chunk.data, self.sample_rate)
            return fresh.astype(np.float32, copy=False)
        if fmt == "ogg_opus":
            # miniaudio 的 FileFormat 只到 VORBIS，不含 OPUS；本项目当前没有 Provider 用 opus
            raise NotImplementedError("ogg_opus 暂不支持：miniaudio 无法解码 Opus，改用 mp3 或 wav")
        raise ValueError(f"未知音频格式：{fmt!r}")

    def _pcm16_to_float(self, data: bytes, rate: int, channels: int) -> np.ndarray:
        usable = len(data) - (len(data) % 2)
        if usable <= 0:
            return np.zeros(0, dtype=np.float32)
        raw = np.frombuffer(data[:usable], dtype="<i2").astype(np.float32)
        raw /= 32768.0  # int16 满量程 → [-1, 1)
        if channels > 1:
            raw = _to_mono(raw, channels)
        return _resample(raw, rate, self.sample_rate)

    def _decode_wav(self, chunk: AudioChunk) -> np.ndarray:
        """剥掉 RIFF 头再按 pcm16 走。

        只支持 16bit PCM 的 WAV（say / 我们的合成路径都是这个格式）；
        遇到别的编码直接报错，而不是放出一段噪音——静默放噪音更难排查。
        """
        info = _parse_wav_header(chunk.data)
        if info is None:
            raise ValueError("WAV 数据不合法：找不到 RIFF/fmt/data 头")
        rate, channels, bits, offset = info
        if bits != 16:
            raise ValueError(f"只支持 16bit WAV，收到 {bits}bit")
        return self._pcm16_to_float(chunk.data[offset:], rate, channels)

    # ------------------------------------------------------------ 输出流

    def _ensure_stream(self) -> None:
        """首次 feed 时才开设备：导入模块、跑单测都不该碰声卡。"""
        if self._stream is not None:
            return
        try:
            stream = sd.OutputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="float32",
                blocksize=_BLOCK_FRAMES,
                device=self.output_device,
                callback=self._callback,
            )
            stream.start()
        except Exception as exc:  # noqa: BLE001 - sounddevice 的异常类型随平台后端变化
            # 没有输出设备（CI / 无声卡的机器）不该让整条链路崩：降级成“静默播放”，
            # 状态机照常走完，只是听不到声音。
            _log.warning("打开输出设备失败，本轮静默：%s", exc)
            self._stream = None
            return
        self._stream = stream
        _log.debug("输出流已启动：%dHz, %d 帧/块", self.sample_rate, _BLOCK_FRAMES)

    def _callback(self, outdata, frames, _time, status) -> None:
        """音频回调。绝不能阻塞、绝不能抛异常（抛了会让整个流停掉）。"""
        if status:
            _log.debug("输出流状态：%s", status)
        try:
            data, underrun = self._ring.read(frames)
            if underrun:
                self._underruns += 1
            outdata[:, 0] = data
            if data.size and np.any(data):
                self._mark_started()
            self._maybe_silent(underrun)
        except Exception:  # noqa: BLE001
            _log.exception("音频回调出错，本块输出静音")
            outdata.fill(0)

    def _mark_started(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            first = not self._first_audio_fired
            self._first_audio_fired = True
        if first and callable(self.on_first_audio):
            try:
                self.on_first_audio()
            except Exception:  # noqa: BLE001 - 回调是外部代码，不能让它带崩音频线程
                _log.exception("on_first_audio 回调失败")

    def _maybe_silent(self, underrun: bool) -> None:
        """缓冲空了且本轮已 finish，就认为播完了，唤醒 wait_done。"""
        if not underrun:
            return
        with self._lock:
            done = self._finished
        if done and len(self._ring) == 0:
            self._silence.set()


# ---------------------------------------------------------------- 工具


def _to_mono(samples: np.ndarray, channels: int) -> np.ndarray:
    """多声道取均值混成单声道。"""
    usable = samples.size - (samples.size % channels)
    if usable <= 0:
        return np.zeros(0, dtype=np.float32)
    return samples[:usable].reshape(-1, channels).mean(axis=1)


def _resample(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """线性插值重采样。

    语音场景够用：重采样只在 22050↔24000、16000↔24000 之间发生，
    线性插值带来的高频损失落在 11kHz 以上，人声基本没有能量。
    逐块重采样在块边界会有一帧级的不连续，实测听不出来；换成有状态的重采样器
    会引入延迟和相位问题，得不偿失。
    """
    if src_rate == dst_rate or samples.size == 0:
        return samples
    if src_rate <= 0 or dst_rate <= 0:
        return samples
    count = round(samples.size * dst_rate / src_rate)
    if count <= 0:
        return np.zeros(0, dtype=np.float32)
    src_index = np.arange(count, dtype=np.float64) * (src_rate / dst_rate)
    src_index = np.clip(src_index, 0, samples.size - 1)
    return np.interp(src_index, np.arange(samples.size), samples).astype(np.float32)


def _parse_wav_header(data: bytes) -> tuple[int, int, int, int] | None:
    """解析 RIFF 头，返回 (采样率, 声道数, 位深, data 起始偏移)；不合法返回 None。

    手写而不是用 wave 模块：wave 要文件对象，而这里拿到的是流式 bytes，
    包一层 BytesIO 只为读几十字节不划算；而且 say 输出的 fmt 块有时带扩展字段，
    wave 模块对某些变体比较挑剔。

    返回偏移而不是让调用方 `find(b"data")`：LIST/INFO 块的内容里完全可能出现
    "data" 这四个字节，按块遍历才不会切错位置。
    """
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    pos = 12
    rate = channels = bits = None
    while pos + 8 <= len(data):
        chunk_id = data[pos : pos + 4]
        (size,) = struct.unpack("<I", data[pos + 4 : pos + 8])
        body = pos + 8
        if chunk_id == b"fmt ":
            if body + 16 > len(data):
                return None
            _, channels, rate, _, _, bits = struct.unpack("<HHIIHH", data[body : body + 16])
        elif chunk_id == b"data":
            if rate is None or channels is None or bits is None:
                return None
            return int(rate), int(channels), int(bits), body
        pos = body + size + (size & 1)  # RIFF 块按偶数字节对齐
    return None
