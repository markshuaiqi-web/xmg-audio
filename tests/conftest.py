"""测试全局隔离：不碰真实用户目录、不碰真实设备。

W00 要求所有测试用临时数据目录，所以这里把 platformdirs 的四个目录
重定向到每条用例独立的 tmp 目录，并复位配置单例。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import platformdirs
import pytest

from xmg_audio import config as cfg_mod

_REAL_HOME = os.environ.get("HOME", "")
ROOT = Path(__file__).resolve().parents[1]

# 测试里绝不碰声卡：PortAudio 的初始化/关闭不是线程安全的，
# 每个用例都建 GatewayService 会在多线程下 segfault。
# 需要真实出声的 manual 用例自己显式设回 "1"。
os.environ.setdefault("XMG_AUDIO_OUTPUT", "0")


@pytest.fixture(autouse=True)
def _isolate_app_dirs(request, tmp_path_factory, monkeypatch):
    # host/manual 用例需要真实宿主或设备，不隔离
    if request.node.get_closest_marker("host") or request.node.get_closest_marker("manual"):
        yield
        return

    base = tmp_path_factory.mktemp("xmg-webui")
    for kind in ("config", "data", "log", "cache"):
        attr = f"user_{kind}_dir"
        orig = getattr(platformdirs, attr)

        def _make(fn: Any, sub: str):
            def _wrapped(appname=None, *args, **kwargs):
                if os.environ.get("HOME", "") != _REAL_HOME:
                    return str(fn(appname, *args, **kwargs))
                return str(base / sub / (appname or "xmg-audio-webui"))

            return _wrapped

        monkeypatch.setattr(platformdirs, attr, _make(orig, kind))

    cfg_mod.reset()
    try:
        yield
    finally:
        cfg_mod.reset()


@pytest.fixture
def cfg_dir(tmp_path, monkeypatch):
    """独立配置目录，已绑定 XMG_CONFIG 并写入样例配置。

    必须先把样例落盘：`save_partial` 要求目标文件存在，
    否则读-改-写会拿不到原始文档。
    """
    import shutil

    d = tmp_path / "cfg"
    d.mkdir(parents=True, exist_ok=True)
    target = d / "config.yaml"
    example = ROOT / "config.example.yaml"
    if not example.is_file():
        raise RuntimeError(f"缺少配置样例：{example}")
    shutil.copyfile(example, target)
    monkeypatch.setenv("XMG_CONFIG", str(target))
    cfg_mod.reset()
    cfg_mod.get()
    return d


@pytest.fixture
def free_port():
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
