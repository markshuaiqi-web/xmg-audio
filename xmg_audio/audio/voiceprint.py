"""声纹：注册样本 + 余弦验证。

从 `legacy/wake_daemon.py` 的 `Voiceprint` 迁移，行为不变：
- 未注册时**放行**（只靠唤醒词），这是刻意的——用户没注册不该被挡在门外；
- 验证窗口是唤醒词那 2 秒回看音频，比注册样本短，所以阈值留了余量。

首次运行会把声纹迁到当前数据目录，省得用户重新注册 5 遍。顺序是：
仓库里的 `legacy/voiceprint.json`，然后是命令行 / Hermes 版的数据目录
（macOS 上为 ~/Library/Application Support/xmg-audio/voiceprint.json）。
桌面版把 `XMG_DESKTOP_HOME` 指到另一份目录，所以第二步不能省。
文件不存在就跳过，不因此退出。
"""
from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from typing import Any

import numpy as np

_log = logging.getLogger("xmg.audio.voiceprint")

__all__ = ["DEFAULT_THRESHOLD", "Voiceprint", "installed_voiceprint_path"]

DEFAULT_THRESHOLD = 0.50
DEFAULT_SR = 16000


class Voiceprint:
    """声纹验证器。

    `extractor` 是 sherpa 的 SpeakerEmbeddingExtractor；测试里可以传替身。
    """

    def __init__(
        self,
        extractor: Any,
        path: str | Path | None = None,
        threshold: float = DEFAULT_THRESHOLD,
        *,
        sr: int = DEFAULT_SR,
        legacy_path: str | Path | None = None,
        auto_migrate: bool = False,
    ) -> None:
        self.extractor = extractor
        self.threshold = float(threshold)
        self.sr = int(sr)
        self.path = Path(path).expanduser() if path is not None else _default_path()
        self.ref: list[np.ndarray] = []
        # F04：**默认不迁移**。旧版声纹属于另一个应用的数据，
        # 新项目悄悄复制过来等于「从旧版静默恢复」，任务卡明令禁止。
        # 需要迁移的调用方显式传 auto_migrate=True 并自行告知用户。
        self.auto_migrate = bool(auto_migrate)
        self._load(legacy_path)

    # ---------------------------------------------------------------- 载入 / 保存

    def _load(self, legacy_path: str | Path | None) -> None:
        if self.auto_migrate:
            if not self.path.exists() and legacy_path is not None:
                self._migrate(Path(legacy_path).expanduser())
            if not self.path.exists():
                try:
                    installed = installed_voiceprint_path()
                except OSError as exc:
                    _log.warning("无法定位已安装声纹（%s），跳过", exc)
                else:
                    self._migrate(installed)
        if not self.path.exists():
            _log.info("还没有注册声纹（%s），当前只校验唤醒词", self.path)
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.ref = [np.asarray(e, dtype=np.float32) for e in data.get("embeddings") or []]
        except (OSError, ValueError, TypeError) as exc:
            # 文件坏了不能让网关起不来：当成未注册，用户可以重新 enroll
            _log.warning("声纹文件读取失败（%s），按未注册处理：%s", self.path, exc)
            self.ref = []
            return
        _log.info("已加载 %d 条注册声纹", len(self.ref))

    def _migrate(self, source: Path) -> None:
        """把旧位置的 voiceprint.json 复制过来。源文件没有、或就是自己，就跳过。"""
        try:
            source = Path(source).expanduser()
            if not source.is_file() or _same_path(source, self.path):
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, self.path)
            _log.info("已从旧版迁移声纹：%s → %s", source, self.path)
        except OSError as exc:
            # 桌面目录还没有声纹、旧目录也没有或不可读时，不能让进程起不来。
            _log.warning("迁移旧声纹失败（%s），忽略", exc)

    def save(self, embeddings: list[np.ndarray], recorded_at: str = "") -> Path:
        """写回注册结果。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "embeddings": [np.asarray(e, dtype=np.float32).tolist() for e in embeddings],
            "recorded_at": recorded_at,
        }
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        self.ref = list(embeddings)
        return self.path

    # ---------------------------------------------------------------- 判断

    @property
    def enrolled(self) -> bool:
        return bool(self.ref)

    def embed(self, samples: np.ndarray) -> np.ndarray | None:
        """算一段音频的声纹向量；样本不够长时返回 None。"""
        stream = self.extractor.create_stream()
        stream.accept_waveform(self.sr, samples)
        if not self.extractor.is_ready(stream):
            return None
        return np.asarray(self.extractor.compute(stream), dtype=np.float32)

    def verify(self, samples: np.ndarray) -> tuple[bool, float]:
        """(是否通过, 最高相似度)。未注册时放行并返回 (True, 0.0)。"""
        if not self.enrolled:
            return True, 0.0
        emb = self.embed(samples)
        if emb is None:
            return False, 0.0
        best = max(_cosine(emb, ref) for ref in self.ref)
        return best >= self.threshold, best

    def reset(self) -> None:
        """清空内存模板并删除磁盘文件（F04 删除声纹用）。

        早先 `SpeakerGate.remove()` 调用了不存在的 `reset()`，删除会 AttributeError。
        这里补上；同时把磁盘文件删掉，避免重启后从旧模板静默恢复。
        """
        self.ref = []
        try:
            Path(self.path).unlink(missing_ok=True)
        except OSError as exc:
            _log.warning("删除声纹文件失败：%s", exc)

    def enroll(self, samples_list: list[np.ndarray], recorded_at: str = "") -> list[np.ndarray]:
        """把多段录音算成声纹并保存；返回有效 embedding 列表。"""
        embeddings = []
        for samples in samples_list:
            emb = self.embed(samples)
            if emb is not None:
                embeddings.append(emb)
        if embeddings:
            self.save(embeddings, recorded_at)
        return embeddings

    def self_similarity(self, embeddings: list[np.ndarray] | None = None) -> dict[str, float]:
        """注册样本两两余弦相似度，用于校准阈值（enroll 结束时打印）。"""
        refs = embeddings if embeddings is not None else self.ref
        sims = []
        for i in range(len(refs)):
            for j in range(i + 1, len(refs)):
                sims.append(_cosine(refs[i], refs[j]))
        if not sims:
            return {}
        return {"min": min(sims), "max": max(sims), "mean": sum(sims) / len(sims)}


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    denominator = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denominator == 0.0:
        return 0.0
    return float(np.dot(a, b) / denominator)


def _default_path() -> Path:
    """默认放在 data_dir()/voiceprint.json。"""
    from ..platform import paths  # 局部导入：避免 import 期就去问平台目录

    return paths.data_dir() / "voiceprint.json"


def legacy_voiceprint_path() -> Path | None:
    candidate = Path(__file__).resolve().parents[2] / "legacy" / "voiceprint.json"
    return candidate if candidate.is_file() else None


def installed_voiceprint_path() -> Path:
    """命令行 / Hermes 版的声纹文件，不受 `XMG_DESKTOP_HOME` 影响。

    macOS 上是 ~/Library/Application Support/xmg-audio/voiceprint.json。
    桌面版数据目录是另一份（XMG-Audio Desktop），启动时从这里复制。
    """
    import platformdirs

    return Path(platformdirs.user_data_dir("xmg-audio", appauthor=False)) / "voiceprint.json"


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.expanduser().resolve() == right.expanduser().resolve()
    except OSError:
        return False
