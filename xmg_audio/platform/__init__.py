"""平台差异收口：路径、进程、系统语音、自启动。当前只实现 macOS。

按 AGENTS.md 硬性规则 3，`say` / `afplay` / `osascript` / `launchctl` 这类 macOS 命令
只允许出现在本包里；Windows 版是 W 系列任务卡，届时整体替换本包实现即可。

为什么把平台判断放在每个公开函数入口、而不是在 import 时抛：
import 时报错会让 Windows 上连 `import xmg_audio.platform.paths` 都失败，
`xmg --help`、Web UI 这些不需要平台能力的入口也跟着挂掉。任务卡要求的语义是
“该能力在非 darwin 上不可用”，所以逐个函数入口检查，报错信息保持卡里那句话。
"""
from __future__ import annotations

import sys

__all__ = ["WINDOWS_HINT", "is_macos", "require_macos"]

WINDOWS_HINT = "Windows 版见 W 系列任务卡"


def is_macos() -> bool:
    """当前进程是否跑在 macOS 上。每次现算：测试可 monkeypatch `sys.platform`。"""
    return sys.platform == "darwin"


def require_macos(what: str = "") -> None:
    """非 macOS 平台直接抛 NotImplementedError；`what` 用来说清是哪个能力不可用。"""
    if is_macos():
        return
    where = f"（{what}）" if what else ""
    raise NotImplementedError(f"{WINDOWS_HINT}{where}；当前平台 {sys.platform!r} 不受支持")
