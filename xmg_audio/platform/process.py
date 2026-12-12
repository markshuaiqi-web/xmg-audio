"""子进程：非 shell 启动 + 整棵进程树终止。

为什么必须杀进程树：后台 Agent（dsh / hermes）自己还会拉子进程，
只 kill 父进程会留下孤儿继续占用麦克风或往日志里写东西，下一次唤醒就撞车。
legacy 用 `os.killpg(SIGKILL)` 一把梭（voice_bot.py L569-L585），这里改成
psutil 先 SIGTERM 让子进程有机会收尾（关日志、释放音频设备），超时才 SIGKILL。
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
from collections.abc import Sequence
from pathlib import Path

import psutil

from . import require_macos

_log = logging.getLogger("xmg.platform.process")

__all__ = ["kill_tree", "spawn"]


def spawn(
    cmd: Sequence[str],
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: dict[str, str] | None = None,
    stdin: int | None = None,
    stdout: int | None = None,
    stderr: int | None = None,
) -> subprocess.Popen[bytes]:
    """启动一个子进程并返回 Popen。

    - `shell=False`：命令以列表传入，绝不经 shell，避免任务文本里的引号/分号被当成语法。
    - `start_new_session=True`：子进程自成会话与进程组，`kill_tree` 才能连锅端，
      也让它脱离终端的 Ctrl-C，网关自己的退出流程说了算。
    - `env=None` 表示继承当前环境；传了就是**整体替换**（subprocess 的语义），
      调用方要自己带上 PATH，别指望我们悄悄合并。
    """
    require_macos("process.spawn")
    argv = [str(part) for part in cmd]
    if not argv:
        raise ValueError("cmd 不能为空")
    workdir = str(Path(cwd).expanduser()) if cwd is not None else None
    _log.debug("启动子进程 %r（cwd=%s）", argv, workdir)
    return subprocess.Popen(
        argv,
        cwd=workdir,
        env=env,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        shell=False,
        start_new_session=True,
    )


def kill_tree(proc: subprocess.Popen | None, timeout: float = 0.3) -> None:
    """终止 `proc` 及其所有后代；幂等，进程已退出时静默返回。

    顺序：快照后代 → SIGTERM 整棵树 → 等 `timeout` → 还活着的 SIGKILL。
    快照必须**先**做：父进程一死，子进程被 init 收养，psutil 就再也顺着树找不到它们了。
    """
    require_macos("process.kill_tree")
    if proc is None:
        return
    pid = proc.pid
    if pid is None or proc.poll() is not None:
        _close_pipes(proc)
        return

    victims: list[psutil.Process] = []
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        _log.debug("进程 %s 已退出，无需终止", pid)
        _close_pipes(proc)
        return
    except psutil.Error as exc:  # AccessDenied 等：连句柄都拿不到，只能按进程组兜底
        _log.warning("拿不到进程 %s 的句柄（%s），改为按进程组终止", pid, exc)
        parent = None

    if parent is not None:
        try:
            # children(recursive=True) 是快照；之后新 fork 的由进程组兜底
            victims = parent.children(recursive=True)
            victims.append(parent)
        except psutil.Error as exc:
            # 枚举失败不能把父进程一起漏掉——那等于什么都没杀
            _log.warning("枚举进程 %s 的子树失败（%s），至少终止它本身", pid, exc)
            victims = [parent]

    for victim in victims:
        try:
            victim.terminate()
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as exc:
            _log.debug("SIGTERM 发给 %s 失败：%s", victim.pid, exc)

    _gone, alive = psutil.wait_procs(victims, timeout=timeout)

    for victim in alive:
        try:
            victim.kill()
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as exc:
            _log.debug("SIGKILL 发给 %s 失败：%s", victim.pid, exc)

    # 兜底：SIGTERM 之后才 fork 出来的、或已被 init 收养的孙进程不在上面的快照里，
    # 但它们仍在同一个进程组（start_new_session 让子进程当组长），按组补一刀。
    # 只在父进程还活着时补：父进程已退出意味着 pid 可能被复用，那时按组杀太危险。
    if proc.poll() is None:
        _killpg(pid)

    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _log.warning("进程 %s 在 %.1fs 内未退出", pid, timeout)
    _close_pipes(proc)


def _killpg(pid: int) -> None:
    """按进程组补刀。**绝不对本进程所在的组动手**：kill_tree 的 proc 未必都是本模块
    `spawn` 出来的（调用方可能传自己的 Popen），若那个进程没有 start_new_session，
    `getpgid` 会返回网关自己的组——killpg 一下就把网关本身杀了。
    """
    try:
        pgid = os.getpgid(pid)
        if pgid == os.getpgid(0):
            _log.debug("进程 %s 与网关同组，跳过 killpg 以免自杀", pid)
            return
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError) as exc:
        _log.debug("按进程组终止 %s 失败：%s", pid, exc)


def _close_pipes(proc: subprocess.Popen) -> None:
    """关掉我们自己给的管道：不关的话读端线程会一直等到 EOF，调用方以为还卡着。"""
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(proc, name, None)  # 测试替身不一定有这三个属性
        if stream is None:
            continue
        try:
            stream.close()
        except (OSError, ValueError) as exc:  # 已被对方关闭 / 已经关了
            _log.debug("关闭 %s 失败：%s", name, exc)
