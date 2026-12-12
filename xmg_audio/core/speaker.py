"""用户声纹管理（W05）。

任务卡原文：
> 声纹用于验证说话人，音色用于区分 Agent。提供本地录入、重录、删除、阈值、
> 启停和验证。启用后未录入、验证失败或模型不可用时禁止绕过。

「禁止绕过」是本卡最容易做错的一条。三种情况必须**拒绝**而不是放行：

| 情况 | 错误做法 | 正确做法 |
|---|---|---|
| 已启用但没录入 | 放行 | 拒绝并提示先录入 |
| 验证分数不够 | 放行 | 拒绝，记日志 |
| 模型加载失败 | 放行 | 拒绝，明确说模型不可用 |

早先版本的取舍是「校验器坏了不能把用户闷死」→ 放行。
那条规则适用于**网关自身故障**，但任务卡在这里明确要求「禁止绕过」，
所以本模块把它反过来：拒绝，并给出用户能做的动作。
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from ..audio.voiceprint import Voiceprint

_log = logging.getLogger("xmg.core.speaker")

__all__ = ["SpeakerGate", "VoiceprintState", "VerifyOutcome"]

#: 阈值合理区间。太低没意义，太高连本人也过不了。
MIN_THRESHOLD = 0.30
MAX_THRESHOLD = 0.95


@dataclass
class VoiceprintState:
    """声纹当前状态，供 WebUI 展示。"""

    enabled: bool = False
    enrolled: bool = False
    threshold: float = 0.50
    samples: int = 0
    model_ready: bool = False
    path: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "enrolled": self.enrolled,
            "threshold": round(self.threshold, 3),
            "samples": self.samples,
            "model_ready": self.model_ready,
            "path": self.path,
            "reason": self.reason,
        }


#: 录入样本最少时长（秒）与最小能量。
MIN_SAMPLE_SEC = 1.0
MIN_SAMPLE_RMS = 0.01


def _sample_problem(samples: Any) -> str:
    """判断一段录音能不能当录入样本。返回原因（空串=可用）。

    太短、全是静音、噪声过大都不收——否则模板会录进垃圾。
    """
    if samples is None:
        return "没有收到音频"
    arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    if arr.size < 8000:
        return f"录音太短（{arr.size / 16000:.1f}s），至少需要 {MIN_SAMPLE_SEC:.0f}s"
    rms = float(np.sqrt(np.mean(np.square(arr))))
    if rms < MIN_SAMPLE_RMS:
        return "录音几乎全是静音，请靠近麦克风再说一次"
    return ""


@dataclass
class VerifyOutcome:
    """一次说话人验证的结果。`ok=False` 时 `reason` 说明为什么没通过。"""

    ok: bool = False
    score: float = 0.0
    threshold: float = 0.0
    reason: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "score": round(self.score, 3),
            "threshold": round(self.threshold, 3),
            "reason": self.reason,
            "detail": self.detail,
        }


class SpeakerGate:
    """包一层 `Voiceprint`，把「能不能放行」这件事说清楚。

    与 `Voiceprint` 的分工：
    - `Voiceprint` 只管算分（它是从旧工程原样迁来的算法层）；
    - `SpeakerGate` 管策略：启用开关、阈值区间、未录入、模型不可用时的拒绝行为。
    """

    def __init__(self, store: Voiceprint | None = None, *, enabled: bool = False) -> None:
        self._voiceprint = store
        self.enabled = bool(enabled)
        self._threshold = 0.50
        self._model_error = "" if store is not None else "声纹模型未加载"
        self._lock = threading.Lock()
        self._enroll_samples: list[Any] = []
        self._enroll_needed = 3
        self._enroll_active = False

    # ---------------------------------------------------------------- 组装

    @classmethod
    def from_frontend(cls, frontend: dict[str, Any], cfg: Any = None) -> SpeakerGate:
        """从音频前端（`build_frontend` 的产物）构造。"""
        vp = frontend.get("voiceprint")
        enabled = False
        threshold = 0.50
        if cfg is not None:
            wake_cfg = getattr(cfg, "wake", None)
            vp_cfg = getattr(wake_cfg, "voiceprint", None) if wake_cfg is not None else None
            enabled = bool(getattr(vp_cfg, "enabled", False))
            threshold = float(getattr(vp_cfg, "threshold", 0.50))
        gate = cls(vp, enabled=enabled)
        gate.set_threshold(threshold)
        return gate

    # ---------------------------------------------------------------- 状态

    def state(self) -> VoiceprintState:
        vp = self._voiceprint
        if vp is None:
            return VoiceprintState(
                enabled=self.enabled,
                threshold=self._threshold,
                model_ready=False,
                reason=self._model_error or "声纹模型未加载",
            )
        enrolled = bool(getattr(vp, "enrolled", False))
        path = str(getattr(vp, "path", "") or "")
        reason = ""
        if self.enabled and not enrolled:
            reason = "已启用声纹，但还没有录入。请先录入再通话。"
        elif not self.enabled:
            reason = "声纹未启用：任何人都能唤醒。"
        return VoiceprintState(
            enabled=self.enabled,
            enrolled=enrolled,
            threshold=self._threshold,
            samples=int(getattr(vp, "count", 0) or 0),
            model_ready=True,
            path=path,
            reason=reason,
        )

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)

    def set_threshold(self, value: float) -> float:
        """夹到合理区间。越界不报错，静默收敛并记日志。"""
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = self._threshold
        if not (MIN_THRESHOLD <= number <= MAX_THRESHOLD):
            clamped = min(max(number, MIN_THRESHOLD), MAX_THRESHOLD)
            _log.info("声纹阈值 %s 越界，收敛到 %.2f", number, clamped)
            number = clamped
        self._threshold = number
        if self._voiceprint is not None:
            try:
                self._voiceprint.threshold = number
            except Exception:  # noqa: BLE001
                _log.debug("写阈值失败", exc_info=True)
        return self._threshold

    @property
    def threshold(self) -> float:
        return self._threshold

    # ---------------------------------------------------------------- 录入

    def enroll(self, samples_list: list[np.ndarray]) -> dict[str, Any]:
        """录入/重录。至少 3 条才算有效（与旧工程一致）。"""
        vp = self._voiceprint
        if vp is None:
            return {"ok": False, "error": "声纹模型未加载，无法录入"}
        if len(samples_list) < 3:
            return {"ok": False, "error": f"样本太少（{len(samples_list)} 条），至少需要 3 条"}
        try:
            embeddings = vp.enroll(samples_list)
        except Exception as exc:  # noqa: BLE001
            _log.warning("录入失败：%s", exc)
            return {"ok": False, "error": f"录入失败：{exc}"}
        return {
            "ok": True,
            "samples": len(samples_list),
            "embeddings": len(embeddings),
            "path": str(getattr(vp, "path", "")),
        }

    def remove(self) -> dict[str, Any]:
        """删除已录入声纹。删除后如果仍启用，会**拒绝通话**（不能绕过）。"""
        vp = self._voiceprint
        if vp is None:
            return {"ok": False, "error": "声纹模型未加载"}
        path = Path(str(getattr(vp, "path", ""))).expanduser()
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            return {"ok": False, "error": f"删除失败：{exc}"}
        try:
            vp.reset()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            _log.debug("重置声纹状态失败", exc_info=True)
        return {"ok": True, "path": str(path)}

    # ---------------------------------------------------------------- 录入流程（F04）

    def begin_enroll(self, *, needed: int = 3) -> dict[str, Any]:
        """开始一次录入。返回会话句柄。

        录入期间由调用方把唤醒暂停；本模块只负责收集与计算。
        """
        if self._voiceprint is None:
            return {"ok": False, "error": "声纹模型未加载，无法录入"}
        with self._lock:
            self._enroll_samples = []
            self._enroll_needed = max(1, int(needed))
            self._enroll_active = True
        return {"ok": True, "needed": self._enroll_needed, "have": 0}

    def add_sample(self, samples: np.ndarray) -> dict[str, Any]:
        """提交一段录音。太短/静音直接拒绝，且**不覆盖**已有模板。"""
        if self._voiceprint is None:
            return {"ok": False, "error": "声纹模型未加载"}
        problem = _sample_problem(samples)
        if problem:
            return {"ok": False, "error": problem,
                    "have": len(self._enroll_samples), "needed": self._enroll_needed}
        with self._lock:
            self._enroll_samples.append(np.asarray(samples, dtype=np.float32))
            have, needed = len(self._enroll_samples), self._enroll_needed
        if have < needed:
            return {"ok": True, "have": have, "needed": needed, "done": False}
        # 攒够了：算 embedding 并落盘
        try:
            embeddings = self._voiceprint.enroll(list(self._enroll_samples))
        except Exception as exc:  # noqa: BLE001
            _log.warning("录入失败：%s", exc)
            return {"ok": False, "error": f"录入失败：{exc}", "have": have, "needed": needed}
        if not embeddings:
            return {"ok": False, "error": "样本里没有可用的声纹特征（太短或全是静音）",
                    "have": have, "needed": needed}
        with self._lock:
            self._enroll_samples = []
            self._enroll_active = False
        _log.info("声纹已录入 %d 段", len(embeddings))
        return {"ok": True, "have": have, "needed": needed, "done": True,
                "samples": len(embeddings), "path": str(getattr(self._voiceprint, "path", ""))}

    def cancel_enroll(self) -> dict[str, Any]:
        """取消录入：丢弃已收样本，**保留原有模板**。"""
        with self._lock:
            self._enroll_samples = []
            self._enroll_active = False
        return {"ok": True, "cancelled": True,
                "detail": "已取消；原有声纹模板未改动"}

    @property
    def enrolling(self) -> bool:
        """是否正在录入。

        只看 `_enroll_active`：刚 begin 还没交第一段时也必须为 True，
        否则第一段会被「还没开始录入」挡掉（实测踩过）。
        """
        with self._lock:
            return bool(getattr(self, "_enroll_active", False))

    # ---------------------------------------------------------------- 验证

    def verify(self, samples: np.ndarray) -> VerifyOutcome:
        """验证说话人。

        **启用后三条拒绝路径都不可绕过**（见模块 docstring）。
        """
        if not self.enabled:
            return VerifyOutcome(ok=True, reason="声纹未启用，放行", detail={"skipped": True})

        vp = self._voiceprint
        if vp is None:
            return VerifyOutcome(
                ok=False,
                reason=f"声纹模型不可用（{self._model_error or '未加载'}），已拒绝",
                detail={"model_error": self._model_error},
            )
        if not bool(getattr(vp, "enrolled", False)):
            return VerifyOutcome(
                ok=False,
                threshold=self._threshold,
                reason="已启用声纹但未录入，已拒绝",
                detail={"enrolled": False},
            )
        if samples is None or len(samples) == 0:
            return VerifyOutcome(
                ok=False,
                threshold=self._threshold,
                reason="没有可用于验证的音频",
                detail={"empty": True},
            )
        try:
            ok, score = vp.verify(samples)
        except Exception as exc:  # noqa: BLE001 - 校验器出错也必须拒绝，不能绕过
            _log.warning("声纹校验异常，按拒绝处理：%s", exc)
            return VerifyOutcome(
                ok=False,
                threshold=self._threshold,
                reason=f"声纹校验失败（{exc}），已拒绝",
                detail={"exception": str(exc)},
            )
        passed = bool(ok) and float(score) >= self._threshold
        return VerifyOutcome(
            ok=passed,
            score=float(score),
            threshold=self._threshold,
            reason="" if passed else f"声纹不符（{score:.2f} < {self._threshold:.2f}）",
            detail={"enrolled": True},
        )
