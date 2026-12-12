"""开机自启（LaunchAgent）。

T20 会用：`xmg autostart on` 调用 `enable([sys.executable, "-m", "xmg_audio", "run"], log_path)`。

为什么用 LaunchAgent 而不是 `osascript` 登录项：
LaunchAgent 能配 KeepAlive 自动拉起、能重定向标准输出，而且 `launchctl bootout` 能干净地关掉；
登录项只能靠 AppleScript 操作 System Events，需要辅助功能授权，卸载还清不干净。

为什么 enable 里先 bootout 再 bootstrap：
`bootstrap` 遇到已加载的服务会直接失败（Bootstrap failed: 5: Input/output error），
先 bootout 让 enable 可以重复执行——用户手滑点两次不该报错。
"""
from __future__ import annotations

import logging
import os
import plistlib
import subprocess
from collections.abc import Sequence
from pathlib import Path

from . import require_macos

_log = logging.getLogger("xmg.platform.autostart")

__all__ = ["LABEL", "disable", "enable", "is_enabled", "launch_agent_path"]

# 与旧服务（com.xmg.audio / XMG-Audio Desktop）隔离：不同的 Label 不会互相覆盖卸载。
LABEL = "com.xmg.audio.webui"
# launchctl 是同步的，正常几十毫秒；卡住说明 launchd 那边有问题，别把 CLI 挂死
_LAUNCHCTL_TIMEOUT = 10.0


def launch_agent_path() -> Path:
    """`~/Library/LaunchAgents/com.xmg.audio.plist`。每次现算，测试可换 HOME。"""
    require_macos("autostart.launch_agent_path")
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def enable(cmd: Sequence[str], log_path: str | os.PathLike[str] | None = None) -> Path:
    """写 plist 并 bootstrap 进当前用户的 launchd；返回 plist 路径。可重复调用。"""
    require_macos("autostart.enable")
    argv = [str(part) for part in cmd]
    if not argv:
        raise ValueError("cmd 不能为空")

    plist_path = launch_agent_path()
    plist_path.parent.mkdir(parents=True, exist_ok=True)

    log_file = Path(log_path).expanduser() if log_path is not None else None
    if log_file is not None:
        # launchd 不会替你建目录：父目录不存在时服务直接起不来，而且错误只进系统日志
        log_file.parent.mkdir(parents=True, exist_ok=True)

    payload = _build_plist(argv, log_file)
    # plist 用二进制格式更紧凑，但用户会用文本编辑器看/改，这里坚持 XML
    plist_path.write_bytes(plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False))
    _log.info("已写入 %s", plist_path)

    # 先卸掉旧的，才能保证改过的 cmd/日志路径真正生效（bootstrap 不会热更新）
    _launchctl("bootout", _service_target(), check=False)
    result = _launchctl("bootstrap", _domain_target(), str(plist_path), check=False)
    if result is not None and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"launchctl bootstrap 失败：{detail or '未知错误'}（plist: {plist_path}）")
    return plist_path


def disable() -> bool:
    """卸载并删除 plist；返回是否真的删掉了文件。未启用时调用不报错。"""
    require_macos("autostart.disable")
    plist_path = launch_agent_path()
    _launchctl("bootout", _service_target(), check=False)
    if not plist_path.exists():
        _log.info("自启本来就没开（%s 不存在）", plist_path)
        return False
    plist_path.unlink()
    _log.info("已删除 %s", plist_path)
    return True


def is_enabled() -> bool:
    """是否已开机自启：plist 存在，且 launchd 认为它已加载。

    launchctl 查不了（权限/沙箱）时退回“plist 存在即视为已启用”并记一条 warning，
    免得 `xmg autostart status` 在受限终端里给出误导性的“未启用”。
    """
    require_macos("autostart.is_enabled")
    plist_path = launch_agent_path()
    if not plist_path.exists():
        return False
    result = _launchctl("print", _service_target(), check=False)
    if result is None:
        return True  # launchctl 没跑起来，只能看文件
    if result.returncode == 0:
        return True
    if "Could not find service" in (result.stderr or "") + (result.stdout or ""):
        return False
    _log.warning("查询 launchctl 状态失败，按 plist 是否存在判断：%s", (result.stderr or "").strip())
    return True


# ---------------------------------------------------------------- 内部


def _domain_target() -> str:
    return f"gui/{os.getuid()}"


def _service_target() -> str:
    return f"{_domain_target()}/{LABEL}"


def _build_plist(argv: list[str], log_file: Path | None) -> dict:
    """组装 plist 字典。

    KeepAlive 用 `SuccessfulExit=False` 而不是 `True`：网关正常退出（`xmg stop`、
    用户关掉）不该被 launchd 立刻拉回来，只有崩溃（非 0 退出）才重启。
    `ThrottleInterval` 给 10s，避免配置写坏时进入疯狂重启。
    """
    payload: dict[str, object] = {
        "Label": LABEL,
        "ProgramArguments": argv,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "ProcessType": "Interactive",  # 需要麦克风，别被当成后台低优先级任务
    }
    if log_file is not None:
        payload["StandardOutPath"] = str(log_file)
        payload["StandardErrorPath"] = str(log_file)
    return payload


def _launchctl(*args: str, check: bool = True) -> subprocess.CompletedProcess | None:
    """调用 launchctl。命令不存在时返回 None（让调用方决定怎么退化）。"""
    cmd = ["launchctl", *args]
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_LAUNCHCTL_TIMEOUT,
            check=False,
        )
    except FileNotFoundError:
        _log.warning("找不到 launchctl，跳过：%s", " ".join(cmd))
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        _log.warning("执行 %s 失败：%s", " ".join(cmd), exc)
        if check:
            raise RuntimeError(f"执行 launchctl 失败：{exc}") from exc
        return None

