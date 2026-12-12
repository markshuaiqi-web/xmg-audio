"""W01：后台服务独立运行、单实例、端口与安全门。

验收要求：
- 旧服务占端口时新服务仍可独立启动
- 重复启动只有一个新实例
- 关闭浏览器后可继续唤醒，停止服务释放设备
- 未经授权的网页不能修改服务
"""
from __future__ import annotations

import json
import os
import socket
import time

import pytest

from xmg_audio.service import instance as inst
from xmg_audio.service.app import GatewayService


@pytest.fixture
def svc(tmp_path, monkeypatch):
    """在临时数据目录起一个真实 AdminServer（端口 0）。"""
    monkeypatch.setenv("XMG_MODEL_DIR", str(tmp_path))
    service = GatewayService(listen=True)
    ok, detail = service.boot(port=0)
    assert ok, detail
    try:
        yield service
    finally:
        service.shutdown()


def _token(service: GatewayService) -> str:
    return service.admin.token


def _req(service: GatewayService, path, *, method="GET", body=None, headers=None):
    import urllib.error
    import urllib.request

    url = f"http://{service.admin.host}:{service.admin.port}{path}"
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json"} if data else {}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


# ---------------------------------------------------------------- 生命周期


def test_service_starts_and_publishes_record(svc):
    """启动后必须公开同一有效地址，供 CLI/WebUI/MCP/Skill 读取。"""
    record = inst.read_record()
    assert record is not None
    assert record.pid != 0
    assert record.port == svc.admin.port
    assert record.version == "0.4"
    assert record.instance == svc.instance_id


def test_status_reports_running(svc):
    live = inst.find_live_instance()
    assert live is not None
    assert live.pid == os.getpid()


def test_second_instance_is_refused(svc):
    """重复启动只能有一个新实例。"""
    other = GatewayService(listen=True)
    ok, detail = other.boot(port=0)
    assert ok is False, "第二个实例必须被拒绝"
    assert "已有实例" in detail


def test_stale_record_is_not_a_live_instance(svc, tmp_path):
    """残留记录不能当成活实例，否则用户永远打不开面板。"""
    record = inst.InstanceRecord(pid=999_999_999, port=1234, updated_at=time.time())
    inst.write_record(record)
    assert inst.find_live_instance() is None
    # 恢复当前实例记录，避免影响 teardown
    inst.write_record(svc.record)


def test_stop_clears_lock_and_record(tmp_path, monkeypatch):
    service = GatewayService(listen=True)
    ok, _ = service.boot(port=0)
    assert ok
    service.shutdown()
    assert inst.read_record() is None or inst.find_live_instance() is None


# ---------------------------------------------------------------- 端口


def test_port_fallback_when_preferred_taken(svc):
    """首选端口被别的程序占住时要换端口，并写入记录。"""
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    taken = blocker.getsockname()[1]
    try:
        assert inst.port_available("127.0.0.1", taken) is False
        chosen, note = inst.pick_port("127.0.0.1", taken)
        assert chosen != taken
        assert "已被占用" in note
    finally:
        blocker.close()


def test_instances_are_isolated_from_old_service():
    """新旧服务用不同 App 名，数据/锁/自启项必须分开。"""
    from xmg_audio.platform import paths

    assert paths.APP_NAME == "xmg-audio-webui"
    assert "xmg-audio" != paths.APP_NAME


def test_autostart_label_differs_from_old():
    from xmg_audio.platform import autostart

    assert autostart.LABEL == "com.xmg.audio.webui"


# ---------------------------------------------------------------- 安全门


def test_health_is_public(svc):
    status, body = _req(svc, "/health")
    assert status == 200
    assert json.loads(body)["ok"] is True


def test_state_requires_token(svc):
    status, _ = _req(svc, "/state")
    assert status == 401


def test_state_with_token_works(svc):
    status, body = _req(svc, "/state", headers={"X-XMG-Token": _token(svc)})
    assert status == 200
    data = json.loads(body)
    assert data["ok"] is True
    assert data["listening"] is True
    assert data["version"] == "0.4"


def test_write_without_token_is_rejected(svc):
    status, _ = _req(svc, "/api/hangup", method="POST", body={})
    assert status == 401


def test_cross_site_origin_is_rejected(svc):
    status, _ = _req(
        svc, "/api/hangup", method="POST", body={},
        headers={"X-XMG-Token": _token(svc), "Origin": "https://evil.example"},
    )
    assert status == 403


def test_dns_rebinding_host_is_rejected(svc):
    status, _ = _req(
        svc, "/state",
        headers={"X-XMG-Token": _token(svc), "Host": "evil.example"},
    )
    assert status == 403


def test_same_origin_is_allowed(svc):
    status, _ = _req(
        svc, "/state",
        headers={
            "X-XMG-Token": _token(svc),
            "Origin": f"http://127.0.0.1:{svc.admin.port}",
        },
    )
    assert status == 200


def test_index_injects_token(svc):
    """页面必须拿到令牌才能做写操作。

    W09 起令牌注入点从 index.html 移到 app.js（页面外壳与脚本分离）。
    这里两处都验证：外壳不含明文占位符，脚本里是真实令牌。
    """
    status, body = _req(svc, "/")
    assert status == 200
    assert "__XMG_TOKEN__" not in body

    status, script = _req(svc, "/static/app.js")
    assert status == 200
    assert _token(svc) in script, "app.js 必须注入真实令牌"
    assert "__XMG_TOKEN__" not in script


# ---------------------------------------------------------------- 浏览器无关


def test_service_survives_without_browser(svc):
    """浏览器关掉不影响后台：状态与监听都在服务进程里。"""
    before = json.loads(_req(svc, "/state", headers={"X-XMG-Token": _token(svc)})[1])
    assert before["listening"] is True
    # 没有任何前端连接时，服务仍能应答
    status, _ = _req(svc, "/health")
    assert status == 200


def test_listen_toggle_does_not_kill_service(svc):
    status, body = _req(
        svc, "/api/listen", method="POST", body={"on": False},
        headers={"X-XMG-Token": _token(svc)},
    )
    assert status == 200
    assert json.loads(body)["listening"] is False
    assert _req(svc, "/health")[0] == 200, "暂停监听不等于停服务"


# ---------------------------------------------------------------- 命令面


def test_cli_exposes_required_commands():
    from xmg_audio.cli import _build_parser

    parser = _build_parser()
    actions = {
        a.dest for a in parser._actions if getattr(a, "choices", None)
    }
    # subparsers 藏在 _SubParsersAction 里
    sub = next(a for a in parser._actions if hasattr(a, "choices") and a.choices)
    names = set(sub.choices)
    for required in ("install", "start", "status", "stop", "restart", "uninstall"):
        assert required in names, f"缺命令：{required}"
    assert actions  # 至少有一个带 choices 的 action
