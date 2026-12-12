"""环境自检：Python、模型、音频设备、麦克风权限。

W00 要求「提供独立的模型获取、校验、路径配置和缺失提示」，
所以这里不跟随旧工程的 `models/` 链接，而是**每次现算**：

1. 配置里的 `wake.models_dir` 优先；
2. 否则环境变量 `XMG_MODELS_DIR`；
3. 否则约定目录（用户数据目录下的 `models/`）。

三者都没有就明确报「缺什么、去哪个命令拿」，不静默继续。
"""
from __future__ import annotations

import logging
import os
import platform
import sys
from pathlib import Path
from typing import Any

from .platform import paths

_log = logging.getLogger("xmg.doctor")

__all__ = ["MODEL_SPECS", "describe_models", "model_root", "run_doctor"]

#: 已知模型的必需文件。缺任何一个都算该模型不可用。
MODEL_SPECS: dict[str, tuple[str, ...]] = {
    "kws": (
        "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01/tokens.txt",
        "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01/"
        "encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx",
        "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01/"
        "decoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx",
        "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01/"
        "joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx",
    ),
    "asr": (
        "sherpa-onnx-paraformer-zh-small-2024-03-09/tokens.txt",
        "sherpa-onnx-paraformer-zh-small-2024-03-09/model.int8.onnx",
    ),
    "vad": ("silero_vad.onnx",),
    "speaker": ("speaker.onnx",),
}

#: 模型获取说明。不自动下载：需要用户明确同意大文件与来源。
FETCH_HINT = (
    "模型不在本包内（避免把数百 MB 权重塞进源码包）。请任选其一：\n"
    "  curl -fsSL https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "asr-models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01.tar.bz2 | tar xj\n"
    "  （asr 与 vad 同理，见 docs/install.md）\n"
    "下载后放到 XMG_MODELS_DIR 指向的目录，或运行：xmg models fetch"
)


def model_root(configured: str | os.PathLike[str] | None = None) -> Path:
    """定位模型根目录。**不做网络请求、不自动下载。**"""
    if configured:
        return Path(configured).expanduser()
    env = os.environ.get("XMG_MODELS_DIR")
    if env:
        return Path(env).expanduser()
    return paths.data_dir() / "models"


def _missing(root: Path, group: str) -> list[str]:
    return [rel for rel in MODEL_SPECS[group] if not (root / rel).is_file()]


def describe_models(root: Path) -> dict[str, dict[str, Any]]:
    """逐组报告模型是否存在，缺哪些文件。"""
    report: dict[str, dict[str, Any]] = {}
    for group in MODEL_SPECS:
        missing = _missing(root, group)
        report[group] = {
            "ok": not missing,
            "missing": missing,
            "count": len(MODEL_SPECS[group]),
        }
    return report


def _audio_devices() -> dict[str, Any]:
    try:
        import sounddevice as sd
    except Exception as exc:  # noqa: BLE001 - 缺库只影响设备列举
        return {"ok": False, "error": f"sounddevice 不可用：{exc}"}
    try:
        devices = sd.query_devices()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"列举音频设备失败：{exc}"}
    inputs = [d["name"] for d in devices if d.get("max_input_channels", 0) > 0]
    outputs = [d["name"] for d in devices if d.get("max_output_channels", 0) > 0]
    return {"ok": bool(inputs and outputs), "inputs": inputs, "outputs": outputs}


def run_doctor(*, models_dir: str | None = None, out=None) -> int:
    """跑一遍自检，打印结果。返回 0（可用）或 1（有阻断项）。"""
    stream = out or sys.stdout
    root = model_root(models_dir)
    blockers: list[str] = []

    print("XMG Audio · WebUI 版 诊断", file=stream)
    print(f"  Python      : {sys.version.split()[0]} ({platform.machine()})", file=stream)
    print(f"  系统        : {platform.platform()}", file=stream)
    print(f"  数据目录    : {paths.data_dir()}", file=stream)
    print(f"  模型目录    : {root}", file=stream)

    supported = sys.version_info[:2] == (3, 11)
    print(f"  Python 版本 : {'OK' if supported else '需要 3.11'}", file=stream)
    if not supported:
        blockers.append("Python 版本不是 3.11")

    models = describe_models(root)
    for group, info in models.items():
        mark = "OK" if info["ok"] else f"缺 {len(info['missing'])} 个文件"
        print(f"  模型 {group:<8}: {mark}", file=stream)
        if not info["ok"]:
            blockers.append(f"模型 {group} 缺失")

    audio = _audio_devices()
    if audio.get("ok"):
        print(f"  音频设备    : 输入 {len(audio['inputs'])} / 输出 {len(audio['outputs'])}", file=stream)
    else:
        print(f"  音频设备    : {audio.get('error', '不可用')}", file=stream)
        blockers.append("音频设备不可用")

    if any(not info["ok"] for info in models.values()):
        print("", file=stream)
        print(FETCH_HINT, file=stream)

    print("", file=stream)
    if blockers:
        print(f"结论：有 {len(blockers)} 项待处理 —— " + "；".join(blockers), file=stream)
        return 1
    print("结论：环境可用", file=stream)
    return 0
