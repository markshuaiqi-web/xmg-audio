"""命令行入口。

W01 要求的完整命令面：
    xmg install     安装登录自启（可选）
    xmg start       后台启动
    xmg status      查看状态
    xmg stop        停止
    xmg restart     重启
    xmg uninstall   卸载自启项
    xmg doctor      环境自检
    xmg serve       前台运行（用于 launchd / 调试）
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time

from . import __version__


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="xmg", description="XMG Audio · WebUI 版")
    parser.add_argument("--version", action="version", version=f"xmg {__version__}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("doctor", help="检查运行环境、模型与设备")

    install = sub.add_parser("install", help="安装并可选开启登录自启")
    install.add_argument("--autostart", action="store_true", help="写入 LaunchAgent 并加载")
    install.add_argument("--no-autostart", action="store_true", help="只安装不自启")

    start = sub.add_parser("start", help="后台启动服务")
    start.add_argument("--port", type=int, default=None, help="覆盖监听端口")
    start.add_argument("--no-listen", action="store_true", help="启动后不自动开监听")
    start.add_argument("--takeover", action="store_true", help="接管残留锁")

    sub.add_parser("status", help="查看服务状态")
    sub.add_parser("stop", help="停止服务")
    restart = sub.add_parser("restart", help="重启服务")
    restart.add_argument("--port", type=int, default=None)
    restart.add_argument("--takeover", action="store_true")
    sub.add_parser("uninstall", help="卸载登录自启项并停止服务")

    serve = sub.add_parser("serve", help="前台运行（launchd / 调试用）")
    serve.add_argument("--port", type=int, default=None)
    serve.add_argument("--no-listen", action="store_true")
    serve.add_argument("--takeover", action="store_true")

    stdio = sub.add_parser("mcp-stdio", help="把 MCP stdio 转接到本机 HTTP 端点")
    stdio.add_argument("--url", default="", help="MCP 端点；缺省从实例记录读取")
    stdio.add_argument("--token", default="", help="端点要求的 Bearer 令牌")

    models = sub.add_parser("models", help="模型检查与获取说明")
    models.add_argument("action", nargs="?", default="list", choices=["list", "fetch"])
    return parser


def cmd_install(args: argparse.Namespace) -> int:
    """安装：说明麦克风授权步骤，按需写自启项。"""
    from . import config
    from .platform import autostart, paths

    config.get()
    paths.data_dir().mkdir(parents=True, exist_ok=True)
    paths.config_dir().mkdir(parents=True, exist_ok=True)

    print("已准备本机数据目录：")
    print(f"  配置：{paths.config_dir()}")
    print(f"  数据：{paths.data_dir()}")
    print()
    print("麦克风授权：首次启动监听时，macOS 会弹权限对话框。")
    print("  若误点拒绝：系统设置 → 隐私与安全性 → 麦克风 → 勾选终端/本服务，然后重启服务。")
    print("  重新登录后授权一般保留；若失效，按上面步骤重新勾选。")
    print()

    if args.no_autostart:
        print("已跳过登录自启（--no-autostart）。")
        return 0
    if not args.autostart:
        print("未开启登录自启。需要时重跑：xmg install --autostart")
        return 0

    try:
        autostart.enable([sys.executable, "-m", "xmg_audio", "serve"])
    except Exception as exc:  # noqa: BLE001
        print(f"写入登录自启失败：{exc}")
        return 1
    print("已开启登录自启（LaunchAgent: com.xmg.audio.webui）。")
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    from .service.instance import find_live_instance

    existing = find_live_instance()
    if existing is not None:
        print(f"已有实例在运行：{existing.base_url}（pid {existing.pid}）")
        return 0

    cmd = [sys.executable, "-m", "xmg_audio", "serve"]
    if getattr(args, "port", None) is not None:
        cmd += ["--port", str(args.port)]
    if getattr(args, "no_listen", False):
        cmd.append("--no-listen")
    if getattr(args, "takeover", False):
        cmd.append("--takeover")

    log_dir = _log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "service.log"
    with open(log_file, "ab") as handle:
        proc = subprocess.Popen(
            cmd,
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )

    from .service.instance import find_live_instance as find

    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        record = find()
        if record is not None:
            print(f"服务已启动：{record.base_url}")
            print(f"实例：{record.instance}（pid {record.pid}）")
            print(f"日志：{log_file}")
            return 0
        if proc.poll() is not None:
            print(f"启动失败（退出码 {proc.returncode}）。日志：{log_file}")
            return 1
        time.sleep(0.15)
    print(f"启动超时。日志：{log_file}")
    return 1


def cmd_status(_args: argparse.Namespace) -> int:
    from .service.app import status_text
    from .service.instance import find_live_instance

    print(status_text())
    return 0 if find_live_instance() is not None else 3


def cmd_stop(_args: argparse.Namespace) -> int:
    from .service.app import stop_service

    ok, detail = stop_service()
    print(detail)
    return 0 if ok else 1


def cmd_restart(args: argparse.Namespace) -> int:
    code = cmd_stop(args)
    if code != 0:
        print("（停止阶段未成功，继续尝试启动）")
    time.sleep(0.4)
    return cmd_start(args)


def cmd_uninstall(_args: argparse.Namespace) -> int:
    from .platform import autostart

    stopped = True
    try:
        from .service.app import stop_service

        ok, detail = stop_service()
        stopped = ok
        print(detail)
    except Exception as exc:  # noqa: BLE001
        print(f"停止服务失败：{exc}")
        stopped = False

    try:
        autostart.disable()
        print("已移除登录自启项。")
    except Exception as exc:  # noqa: BLE001
        print(f"移除自启项失败（可能本来就没装）：{exc}")

    print("数据与配置**未删除**：请在需要时手动清理数据目录。")
    return 0 if stopped else 1


def cmd_serve(args: argparse.Namespace) -> int:
    from .service.app import run_service

    return run_service(port=args.port, listen=not args.no_listen, take_over=args.takeover)


def cmd_mcp_stdio(args: argparse.Namespace) -> int:
    """stdio → HTTP 转接。供只支持子进程的 MCP 客户端使用。"""
    from .mcp.transport import run_stdio_bridge
    from .service.instance import find_live_instance

    url = args.url.strip()
    if not url:
        record = find_live_instance()
        if record is None or not record.mcp_url:
            print("找不到运行中的 MCP 端点。先 `xmg start`，或用 --url 指定。")
            return 1
        url = record.mcp_url
    return run_stdio_bridge(url, token=args.token)


def cmd_models(args: argparse.Namespace) -> int:
    from .doctor import FETCH_HINT, describe_models, model_root

    root = model_root()
    if args.action == "fetch":
        print(FETCH_HINT)
        return 0
    report = describe_models(root)
    print(f"模型目录：{root}")
    ok = True
    for group, info in report.items():
        mark = "OK" if info["ok"] else "缺"
        print(f"  {group:<8} {mark}" + ("" if info["ok"] else f"（{len(info['missing'])} 个文件）"))
        ok = ok and info["ok"]
    if not ok:
        print()
        print(FETCH_HINT)
    return 0 if ok else 1


def _log_dir():
    from .platform import paths

    return paths.log_dir()


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    handlers = {
        "doctor": lambda a: __import__("xmg_audio.doctor", fromlist=["run_doctor"]).run_doctor(),
        "install": cmd_install,
        "start": cmd_start,
        "status": cmd_status,
        "stop": cmd_stop,
        "restart": cmd_restart,
        "uninstall": cmd_uninstall,
        "serve": cmd_serve,
        "mcp-stdio": cmd_mcp_stdio,
        "models": cmd_models,
    }
    handler = handlers.get(args.command or "")
    if handler is None:
        parser.print_help()
        return 0
    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
