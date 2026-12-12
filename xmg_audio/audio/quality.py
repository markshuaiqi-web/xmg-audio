"""音频质量与异常恢复（W11）。

任务卡要求：
> 优先复用现有 VAD、分段、播放和打断逻辑。验证外放回声、连续讲话、噪声、
> 耳机切换、设备拔插、睡眠唤醒及权限丢失。按真实支持情况提供降噪和回声消除，
> **未实现的选项明确禁用**。
> 防止播报再次唤醒、把自己回复送回会话和重复朗读。保证用户说「停」仍能打断。
> 设备重连后恢复原监听策略，保留用户手动暂停状态。

最容易被糊弄的一条是「降噪和回声消除」：填个开关很容易，真做出来很难。
本模块的做法是**把能力和开关绑死**——

| 能力 | 我们真做了什么 | 是否可开启 |
|---|---|---|
| 回声消除（AEC） | **没做**。sounddevice 拿不到系统 AEC | **不可开启**，UI 置灰并说明原因 |
| 降噪 | 做了：能量门 + 稳态噪声门（复用 `asr.is_steady_low_energy_noise`） | 可开启 |
| 自动增益 | 做了：按块 RMS 限幅，防止过载 | 可开启 |
| 播报期回声抑制 | 做了：播报结束后的静音窗 + bigram 回声比对 | 自动生效 |

所以 `available` 与 `enabled` 是两套独立字段：
`available=False` 的选项，`set()` 会拒绝，UI 显示「不支持」。
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .asr import is_steady_low_energy_noise, noise_envelope

_log = logging.getLogger("xmg.audio.quality")

__all__ = [
    "AUDIO_FEATURES",
    "AudioCapabilities",
    "AudioQuality",
    "DeviceWatcher",
    "PlaybackGuard",
    "SUPPORTED_SAMPLE_RATES",
]

#: 我们声称支持的采样率。真实设备可能更多，但只写验证过的。
SUPPORTED_SAMPLE_RATES = (16000, 24000, 48000)

#: 每项能力：实现情况 + 为什么。
AUDIO_FEATURES: dict[str, dict[str, Any]] = {
    "denoise": {
        "implemented": True,
        "label": "降噪",
        "detail": "能量门 + 稳态噪声门，过滤风扇/空调这类持续低能量底噪。",
        "default": True,
    },
    "echo_cancel": {
        "implemented": False,
        "label": "回声消除（AEC）",
        "detail": (
            "未实现。sounddevice 拿不到系统的回声参考信号，做不了真正的 AEC。"
            "外放时请用耳机，或依赖播报期回声抑制。"
        ),
        "default": False,
    },
    "agc": {
        "implemented": True,
        "label": "自动增益",
        "detail": "按块限幅，避免贴麦说话时削顶。",
        "default": True,
    },
    "playback_guard": {
        "implemented": True,
        "label": "播报期回声抑制",
        "detail": "播报结束后留静音窗，并用 bigram 比对丢掉自己的声音。自动生效。",
        "default": True,
    },
}


@dataclass
class AudioCapabilities:
    """能力清单。`available` 只对**真实现了**的项为 True。"""

    sample_rates: tuple[int, ...] = SUPPORTED_SAMPLE_RATES
    features: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {k: dict(v) for k, v in AUDIO_FEATURES.items()}
    )

    def available(self, name: str) -> bool:
        item = self.features.get(name)
        return bool(item and item.get("implemented"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_rates": list(self.sample_rates),
            "features": {
                name: {
                    "available": bool(item.get("implemented")),
                    "label": item.get("label", name),
                    "detail": item.get("detail", ""),
                }
                for name, item in self.features.items()
            },
        }


class AudioQuality:
    """降噪/增益的开关与处理。

    `set()` 只接受**已实现**的能力，未实现的明确拒绝——UI 据此置灰。
    """

    def __init__(self, capabilities: AudioCapabilities | None = None) -> None:
        self.caps = capabilities or AudioCapabilities()
        self._lock = threading.Lock()
        self._enabled: dict[str, bool] = {
            name: bool(item.get("default"))
            for name, item in AUDIO_FEATURES.items()
            if item.get("implemented")
        }
        # 降噪的滚动窗口（见 prepare_capture）
        from collections import deque

        self._window: deque[np.ndarray] = deque(maxlen=64)

    # ---------------------------------------------------------------- 开关

    def state(self) -> dict[str, Any]:
        with self._lock:
            enabled = dict(self._enabled)
        payload = self.caps.to_dict()
        for name, item in payload["features"].items():
            item["enabled"] = bool(enabled.get(name, False))
            if not item["available"]:
                item["enabled"] = False
                item["locked_reason"] = "本机未实现，无法开启"
        return payload

    def set(self, name: str, value: bool) -> dict[str, Any]:
        """开/关某项能力。未实现的拒绝并说明原因。"""
        if name not in self.caps.features:
            return {"ok": False, "error": f"未知能力：{name}"}
        if not self.caps.available(name):
            return {
                "ok": False,
                "error": f"「{self.caps.features[name].get('label', name)}」未实现，不能开启",
                "reason": self.caps.features[name].get("detail", ""),
                "available": False,
            }
        with self._lock:
            self._enabled[name] = bool(value)
        return {"ok": True, "name": name, "enabled": bool(value)}

    # ---------------------------------------------------------------- 处理

    #: 判稳态噪声需要的最少样本数（`noise_envelope` 要 4 帧 × 20ms）。
    DENOISE_WINDOW_SEC = 0.1

    def prepare_capture(self, chunk: np.ndarray, *, sr: int = 16000) -> np.ndarray | None:
        """采集侧处理。返回 None 表示整块丢掉。

        降噪：**必须累计到一个足够长的窗口才能判断**。
        单个 512 帧块（约 32ms）比 `noise_envelope` 要求的 4×20ms 还短，
        直接判会永远返回「看不出」，降噪等于没开。
        所以这里维护一个滚动窗口，攒够才判，判为稳态噪声才丢。

        增益：限幅到 ±0.98，避免贴麦削顶。
        """
        if chunk is None or len(chunk) == 0:
            return None
        with self._lock:
            denoise = self._enabled.get("denoise", False)
            agc = self._enabled.get("agc", False)

        out = chunk
        if agc:
            peak = float(np.max(np.abs(out))) if len(out) else 0.0
            if peak > 0.98:
                out = (out * (0.98 / peak)).astype(out.dtype, copy=False)

        if not denoise:
            return out

        needed = max(4, int(self.DENOISE_WINDOW_SEC * sr))
        with self._lock:
            self._window.append(np.asarray(out, dtype=np.float32).reshape(-1))
            total = sum(len(x) for x in self._window)
            if total < needed:
                # 还没攒够，先放行（不误丢真正的话音开头）
                return out
            window = np.concatenate(list(self._window))
            self._window.clear()

        if is_steady_low_energy_noise(window, sr=sr):
            _log.debug("丢弃稳态低能量噪声窗口（%d 帧）", len(window))
            return None
        return out

    def describe_noise(self, samples: np.ndarray, *, sr: int = 16000) -> dict[str, Any]:
        """噪声画像，供诊断与真机记录使用。"""
        rms, cv = noise_envelope(samples, sr=sr)
        return {
            "rms": round(float(rms), 4),
            "cv": round(float(cv), 4),
            "likely_steady_noise": bool(is_steady_low_energy_noise(samples, sr=sr)),
        }


class PlaybackGuard:
    """防止播报再次唤醒自己、或把回复读两遍。

    三件事：
    1. **静音窗**：播报结束后一小段时间内不做唤醒判定（回声尾巴）。
    2. **回声标记**：记下刚念过的文本，供 `Intents.is_echo` 比对。
    3. **同一轮只念一次**：用 turn 标记挡住重复的最终结果。
    """

    def __init__(self, *, mute_tail: float = 0.6) -> None:
        self.mute_tail = float(mute_tail)
        self._lock = threading.Lock()
        self._speaking_until = 0.0
        self._last_spoken = ""
        self._spoken_turns: set[str] = set()

    # ---------------------------------------------------------------- 静音窗

    def note_speaking(self, seconds: float) -> None:
        """标记「正在播报，预计还要 seconds 秒」。"""
        with self._lock:
            self._speaking_until = max(self._speaking_until, time.monotonic() + float(seconds))

    def note_finished(self, text: str = "") -> None:
        """播报结束：进入静音尾窗。"""
        with self._lock:
            self._speaking_until = max(self._speaking_until, time.monotonic() + self.mute_tail)
            if text:
                self._last_spoken = text

    def muted(self) -> bool:
        """现在是否处在播报/静音尾窗（此时不该判唤醒）。"""
        with self._lock:
            return time.monotonic() < self._speaking_until

    @property
    def last_spoken(self) -> str:
        with self._lock:
            return self._last_spoken

    # ---------------------------------------------------------------- 去重

    def claim_turn(self, turn_id: str) -> bool:
        """认领一轮播报。返回 False 表示这一轮已经念过（防重复朗读）。"""
        if not turn_id:
            return True
        with self._lock:
            if turn_id in self._spoken_turns:
                return False
            self._spoken_turns.add(turn_id)
            # 只留最近 64 轮，避免无限增长
            if len(self._spoken_turns) > 64:
                self._spoken_turns = set(list(self._spoken_turns)[-32:])
            return True

    def reset(self) -> None:
        with self._lock:
            self._speaking_until = 0.0
            self._last_spoken = ""
            self._spoken_turns.clear()


@dataclass
class DeviceState:
    """音频设备状态快照。"""

    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    default_input: str = ""
    default_output: str = ""
    available: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "inputs": list(self.inputs),
            "outputs": list(self.outputs),
            "default_input": self.default_input,
            "default_output": self.default_output,
            "available": self.available,
            "error": self.error,
        }


class DeviceWatcher:
    """监听设备变化，并在重连后**恢复原策略**（含用户手动暂停）。

    关键约束（任务卡原文）：
    > 设备重连后恢复原监听策略，保留用户手动暂停状态。

    所以「用户主动暂停」优先于「设备恢复」：
    设备回来不该把用户暂停的监听偷偷打开。
    """

    def __init__(self, *, sample: Any = None) -> None:
        self._sample = sample or _query_devices
        self._lock = threading.Lock()
        self._last = DeviceState()
        self._user_paused = False
        self._user_wants_listen = False
        self._restore_events: list[dict[str, Any]] = []

    # ---------------------------------------------------------------- 状态

    def snapshot(self) -> DeviceState:
        with self._lock:
            return self._last

    def poll(self) -> dict[str, Any]:
        """查一次设备，判断是否发生插入/拔出/切换。"""
        fresh = self._sample()
        with self._lock:
            before = self._last
            self._last = fresh
            change = _classify(before, fresh)
            restore = None
            if change in ("added", "changed") and not self._user_paused and self._user_wants_listen:
                # 设备回来了且用户没有手动暂停 → 恢复监听
                restore = {
                    "at": time.time(),
                    "change": change,
                    "reason": "设备恢复，按原策略继续监听",
                }
                self._restore_events.append(restore)
            lost = None
            if change == "removed" and self._user_wants_listen:
                lost = {
                    "at": time.time(),
                    "change": change,
                    "reason": "音频设备消失，监听已暂停（等待设备回来）",
                }
        return {
            "state": fresh.to_dict(),
            "change": change,
            "restore": restore,
            "lost": lost,
        }

    # ---------------------------------------------------------------- 策略

    def note_user_pause(self, paused: bool, *, wants_listen: bool | None = None) -> None:
        """用户手动暂停/恢复。**这是最高优先级的意图**。"""
        with self._lock:
            self._user_paused = bool(paused)
            if wants_listen is not None:
                self._user_wants_listen = bool(wants_listen)

    @property
    def user_paused(self) -> bool:
        with self._lock:
            return self._user_paused

    @property
    def should_listen(self) -> bool:
        """现在该不该监听：用户想听、没手动暂停、设备在。"""
        with self._lock:
            return bool(self._user_wants_listen and not self._user_paused and self._last.available)

    @property
    def restore_events(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._restore_events)


def _query_devices() -> DeviceState:
    """读真实音频设备。失败不抛，返回 available=False + 原因。"""
    try:
        import sounddevice as sd
    except Exception as exc:  # noqa: BLE001
        return DeviceState(error=f"sounddevice 不可用：{exc}")
    try:
        devices = sd.query_devices()
    except Exception as exc:  # noqa: BLE001
        return DeviceState(error=f"列举设备失败：{exc}")
    inputs = [d["name"] for d in devices if d.get("max_input_channels", 0) > 0]
    outputs = [d["name"] for d in devices if d.get("max_output_channels", 0) > 0]
    di = do = ""
    try:
        di_name, _ = sd.query_devices(kind="input")
        di = di_name.get("name", "")
    except Exception:  # noqa: BLE001
        pass
    try:
        do_name, _ = sd.query_devices(kind="output")
        do = do_name.get("name", "")
    except Exception:  # noqa: BLE001
        pass
    return DeviceState(
        inputs=inputs, outputs=outputs,
        default_input=di, default_output=do,
        available=bool(inputs and outputs),
    )


def _classify(before: DeviceState, after: DeviceState) -> str:
    """判定设备变化类型。"""
    if not before.available and after.available:
        return "added"
    if before.available and not after.available:
        return "removed"
    if (before.inputs, before.outputs) != (after.inputs, after.outputs):
        return "changed"
    if (before.default_input, before.default_output) != (after.default_input, after.default_output):
        return "changed"
    return "none"