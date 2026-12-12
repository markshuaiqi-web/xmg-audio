"""后台服务生命周期与单实例（W01）。

职责边界（任务卡原文）：
> 统一管理单实例、麦克风、扬声器、唤醒、通话、WebUI 和 MCP。
> 提供安装、启动、状态、停止、重启、卸载命令及登录自启选项。

设计要点：

- **单实例靠文件锁 + pid 校验**，不是靠端口。端口只能说明「有东西在听」，
  不能说明「是我们这个服务」。旧服务（`xmg-audio` / `XMG-Audio Desktop`）
  用的是**不同**的 App 名，所以数据、锁、自启项天然隔离。
- **端口发现要公开同一有效地址**：CLI / WebUI / MCP / Skill 都从
  `instance.json` 读，不各写一份。
- **浏览器只负责管理**：音频永远在服务进程里，Web 端只发指令。
"""
from __future__ import annotations

import json
import logging
import os
import signal
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..platform import paths

_log = logging.getLogger("xmg.service.instance")

__all__ = [
    "INSTANCE_FILE",
    "LOCK_FILE",
    "InstanceRecord",
    "acquire_lock",
    "clear_record",
    "find_live_instance",
    "pick_port",
    "port_available",
    "read_record",
    "release_lock",
    "write_record",
]

LOCK_FILE = "service.lock"
INSTANCE_FILE = "instance.json"
#: 记录多久算过期。服务每秒刷新一次，10s 足够宽松。
RECORD_TTL_SEC = 10.0


@dataclass
class InstanceRecord:
    """对外公布的实例信息。CLI / WebUI / MCP / Skill 都读这份。"""

    pid: int = 0
    instance: str = ""
    host: str = "127.0.0.1"
    port: int = 0
    mcp_port: int = 0
    version: str = ""
    started_at: float = 0.0
    updated_at: float = 0.0
    listening: bool = False
    agents: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def mcp_url(self) -> str:
        return f"http://{self.host}:{self.mcp_port}/mcp" if self.mcp_port else ""

    def to_dict(self) -> dict[str, Any]:
        data = {
            "pid": self.pid,
            "instance": self.instance,
            "host": self.host,
            "port": self.port,
            "mcp_port": self.mcp_port,
            "version": self.version,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "listening": self.listening,
            "agents": self.agents,
            "base_url": self.base_url,
            "mcp_url": self.mcp_url,
        }
        data.update(self.extra)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InstanceRecord | None:
        if not isinstance(data, dict):
            return None
        pid = data.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return None
        known = {k: data.get(k) for k in (
            "pid", "instance", "host", "port", "mcp_port", "version",
            "started_at", "updated_at", "listening", "agents",
        )}
        record = cls(**_clean(known))
        record.extra = {
            k: v for k, v in data.items()
            if k not in {
                "pid", "instance", "host", "port", "mcp_port", "version",
                "started_at", "updated_at", "listening", "agents",
                "base_url", "mcp_url",
            }
        }
        return record


def _clean(data: dict[str, Any]) -> dict[str, Any]:
    """类型不对就退回默认值，避免一条脏记录把服务卡死。"""
    out: dict[str, Any] = {}
    for key, value in data.items():
        if key in ("pid",):
            out[key] = int(value) if isinstance(value, int) and not isinstance(value, bool) else 0
        elif key in ("port", "mcp_port", "agents"):
            out[key] = int(value) if isinstance(value, int) and not isinstance(value, bool) else 0
        elif key in ("started_at", "updated_at"):
            numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
            out[key] = float(value) if numeric else 0.0
        elif key == "listening":
            out[key] = bool(value)
        else:
            out[key] = str(value) if value is not None else ""
    return out


def _paths() -> tuple[Path, Path]:
    root = paths.data_dir()
    return root / LOCK_FILE, root / INSTANCE_FILE


# ---------------------------------------------------------------- pid 工具


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # 进程存在但不归我们管：当作活着，别去抢端口。
        return True
    except OSError:
        return False
    return True


def _pid_is_our_service(pid: int) -> bool:
    """确认 pid 确实是本服务的进程，而不是恰好复用了这个 pid 的别人。

    只读 pid 是不够的：异常退出后 pid 会被系统复用。
    这里比对进程命令行里是否出现本服务的标记。
    """
    if not pid_alive(pid):
        return False
    if pid == os.getpid():
        return True
    try:
        import psutil

        cmd = " ".join(psutil.Process(pid).cmdline())
    except Exception:  # noqa: BLE001 - 拿不到命令行就只信 pid 存活
        return True
    # 本服务的 CLI 或模块入口都带 "xmg" 与 "serve"
    lowered = cmd.lower()
    return "xmg" in lowered or "xmg_audio" in lowered


# ---------------------------------------------------------------- 锁


def acquire_lock(*, take_over: bool = False) -> tuple[bool, str]:
    """抢占单实例锁。返回 `(是否拿到, 说明)`。

    `take_over=True` 会接管「记录存在但 pid 已死」的残留锁。
    """
    lock_path, record_path = _paths()
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        owner = _read_owner(lock_path, record_path)
        if owner and _pid_is_our_service(owner) and owner != os.getpid():
            return False, f"已有实例在运行（pid {owner}）"
        if not take_over:
            return False, "锁文件残留（原进程已退出），需要 --takeover 才接管"
        _log.info("接管残留锁（原 pid %s 已退出）", owner)
        lock_path.unlink(missing_ok=True)
        try:
            handle = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False, "锁被抢占"
    except OSError as exc:
        _log.warning("创建锁失败，按无锁继续：%s", exc)
        return True, f"无锁模式：{exc}"

    try:
        os.write(handle, str(os.getpid()).encode())
    finally:
        os.close(handle)
    return True, ""


def _read_owner(lock_path: Path, record_path: Path) -> int:
    try:
        return int(lock_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        record = read_record(record_path)
        return record.pid if record else 0


def release_lock() -> None:
    """释放锁与实例记录。只删自己的，不覆盖新实例。"""
    lock_path, record_path = _paths()
    try:
        owner = int(lock_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        owner = 0
    if owner and owner != os.getpid():
        _log.debug("锁归 %s，不是本进程，保留", owner)
        return
    for path in (lock_path, record_path):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            _log.debug("清理 %s 失败：%s", path, exc)


# ---------------------------------------------------------------- 记录


def write_record(record: InstanceRecord) -> None:
    """原子写实例记录。写不成只告警，不影响服务运行。"""
    _lock_path, record_path = _paths()
    record.updated_at = time.time()
    try:
        record_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = record_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(record.to_dict(), ensure_ascii=False), encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, record_path)
    except OSError as exc:
        _log.warning("写实例记录失败：%s", exc)


def read_record(path: Path | None = None) -> InstanceRecord | None:
    target = path if path is not None else _paths()[1]
    try:
        data = json.loads(Path(target).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return InstanceRecord.from_dict(data)


def clear_record() -> None:
    try:
        _paths()[1].unlink(missing_ok=True)
    except OSError:
        pass


def find_live_instance(*, ttl: float = RECORD_TTL_SEC) -> InstanceRecord | None:
    """找**还活着**的实例。

    判定条件三条同时成立：记录新鲜、pid 存活、pid 确实是本服务。
    只看「记录存在」是不够的——异常退出会留下文件。
    """
    record = read_record()
    if record is None:
        return None
    if time.time() - record.updated_at > ttl:
        return None
    if not _pid_is_our_service(record.pid):
        return None
    return record


# ---------------------------------------------------------------- 端口


def port_available(host: str, port: int) -> bool:
    """端口能不能绑。`port=0` 视为可用（由系统分配）。"""
    if port == 0:
        return True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def pick_port(host: str, preferred: int) -> tuple[int, str]:
    """优先用首选端口；被占则让系统分配。返回 `(端口, 说明)`。

    只报告「端口被占」，**不推断是不是别的 XMG 实例**——
    要判断实例身份得看实例记录（见 `find_live_instance`）。
    """
    if preferred and port_available(host, preferred):
        return preferred, ""
    if preferred:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((host, 0))
            chosen = int(sock.getsockname()[1])
        return chosen, f"端口 {preferred} 已被占用，改用 {chosen}"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1]), ""


# ---------------------------------------------------------------- 心跳

class RecordHeartbeat:
    """定期刷新实例记录的 updated_at，让别的进程知道我们还活着。"""

    def __init__(self, record: InstanceRecord, interval: float = 3.0) -> None:
        self.record = record
        self.interval = float(interval)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        write_record(self.record)
        self._thread = threading.Thread(target=self._run, name="xmg-record-beat", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                write_record(self.record)
            except Exception as exc:  # noqa: BLE001
                _log.debug("刷新实例记录失败：%s", exc)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None


def terminate_pid(pid: int, *, timeout: float = 8.0) -> bool:
    """请对方进程优雅退出，超时再强杀。用于 stop / restart。"""
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError as exc:
        _log.warning("发送 SIGTERM 失败：%s", exc)
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass
    return not pid_alive(pid)
