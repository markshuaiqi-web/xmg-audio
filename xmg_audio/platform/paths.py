"""应用目录：配置、数据、日志、缓存、模型。

只返回路径、不创建目录：调用方最清楚什么时候该建（例如日志目录由
`platform.autostart.enable` 建，因为 launchd 要求 StandardOutPath 的父目录已存在）。
这样单测可以在临时 HOME 里随便断言，不会因为 import 就产生副作用。
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import platformdirs

from . import require_macos

__all__ = [
    "APP_NAME",
    "bundled_skill_dir",
    "skills_dir",
    "cache_dir",
    "config_dir",
    "data_dir",
    "log_dir",
    "models_dir",
    "repo_root",
]

# 只接受单个目录名，避免调用方把路径拼出包外。
_PLUGIN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# 与旧服务（xmg-audio / XMG-Audio Desktop）隔离，避免数据、进程标识和自启项冲突。
APP_NAME = "xmg-audio-webui"

# xmg_audio/platform/paths.py → parents[2] 是仓库根；安装成 wheel 后这个相对位置同样成立
_REPO_ROOT = Path(__file__).resolve().parents[2]


def repo_root() -> Path:
    """仓库根目录（打包安装后是 site-packages 下的 xmg_audio 的上一级）。"""
    require_macos("paths.repo_root")
    return _REPO_ROOT


def config_dir() -> Path:
    """配置与 .env 所在目录（macOS：~/Library/Application Support/xmg-audio）。"""
    require_macos("paths.config_dir")
    if root := os.environ.get("XMG_DESKTOP_HOME"):
        return Path(root)
    return Path(platformdirs.user_config_dir(APP_NAME, appauthor=False))


def data_dir() -> Path:
    """持久数据目录（音色指纹、唤醒词模型等）。"""
    require_macos("paths.data_dir")
    if root := os.environ.get("XMG_DESKTOP_HOME"):
        return Path(root)
    return Path(platformdirs.user_data_dir(APP_NAME, appauthor=False))


def log_dir() -> Path:
    """日志目录（macOS：~/Library/Logs/xmg-audio）。"""
    require_macos("paths.log_dir")
    if root := os.environ.get("XMG_DESKTOP_HOME"):
        return Path(root) / "logs"
    return Path(platformdirs.user_log_dir(APP_NAME, appauthor=False))


def cache_dir() -> Path:
    """可丢弃的缓存（合成音频、下载中间文件）。"""
    require_macos("paths.cache_dir")
    if root := os.environ.get("XMG_DESKTOP_HOME"):
        return Path(root) / "cache"
    return Path(platformdirs.user_cache_dir(APP_NAME, appauthor=False))


def models_dir(override: str | os.PathLike[str] | None = None) -> Path:
    """模型目录。优先级：配置项 → `XMG_MODELS_DIR` 环境变量 → 仓库根 `models/`。

    三级顺序与 `doctor.model_root()` **必须一致**，否则会出现
    「诊断说模型齐全、实际音频起不来」这种自相矛盾。

    展开 `~` 但**不** resolve：worktree 里 `models` 是软链，
    resolve 会把路径指到主仓库，日志和用户预期对不上。
    """
    require_macos("paths.models_dir")
    if override is not None:
        return Path(override).expanduser()
    env = os.environ.get("XMG_MODELS_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return _REPO_ROOT / "models"


def skills_dir() -> Path:
    """随包分发的通用 Skill 目录。只返回路径，不创建。

    源码态在仓库根的 `skills/`；若将来打包，可在 `sys._MEIPASS/skills`。
    WebUI 的「下载 Skill」读这里，不读用户机器上的其他工程。
    """
    require_macos("paths.skills_dir")
    meipass = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and meipass:
        return Path(meipass) / "skills"
    return _REPO_ROOT / "skills"


def bundled_skill_dir(name: str) -> Path:
    """某个内置 Skill 目录，例如 `xmg-agent`。"""
    require_macos("paths.bundled_skill_dir")
    if not isinstance(name, str) or _PLUGIN_NAME.fullmatch(name) is None:
        raise ValueError("Skill 名必须是单个目录名")
    return skills_dir() / name
