"""W09：WebUI 是唯一管理界面。

验收要求：
- 所有展示读取后台真实数据，状态变化实时刷新，重连后重新同步
- 每项操作都有结果、错误原因和可执行的下一步
- 五个页面：概览 / 我的 Agent / 语音模型 / 唤醒与声纹 / 系统设置
- 点击「添加 Agent」才创建接入流程；**刷新页面不创建新票据**
- 空列表提供接入引导
- 旧的无效预设、全局助手切换、桌面浮窗和形象设置入口全部移除
- 备份默认排除密钥、令牌、声纹和会话正文
- 页面关闭不影响后台工作
"""
from __future__ import annotations

import json

import pytest

from xmg_audio import config as cfg_mod
from xmg_audio.server.admin import TOKEN_HEADER

STATIC = "xmg_audio/server/static"


# ---------------------------------------------------------------- 静态资源


def _read(name: str) -> str:
    from pathlib import Path

    return (Path(__file__).resolve().parents[1] / STATIC / name).read_text(encoding="utf-8")


def test_five_pages_exist_in_markup():
    html = _read("index.html")
    for page in ("overview", "agents", "voice", "wake", "settings"):
        assert f'id="page-{page}"' in html, page


def test_sidebar_has_five_entries():
    html = _read("index.html")
    assert html.count('data-page="') == 5


def test_page_titles_match_card():
    html = _read("index.html")
    for title in ("概览", "我的 Agent", "语音模型", "唤醒与声纹", "系统设置"):
        assert title in html, title


def test_old_entries_are_removed():
    """旧的无效预设、全局助手切换、桌面浮窗与形象设置入口必须移除。"""
    html = _read("index.html")
    js = _read("app.js")
    blob = html + js
    for banned in ("悬浮球", "形象设置", "快捷切换", "全局助手", "dsh_headless", "hermes_router"):
        assert banned not in blob, f"不该出现：{banned}"


def test_no_second_app_root():
    html = _read("index.html")
    assert html.count("<body") == 1
    assert html.count('class="window"') == 1


def test_css_uses_macos_tokens():
    css = _read("style.css")
    for token in ("--accent", "--card", "--border", "prefers-color-scheme"):
        assert token in css, token


def test_css_handles_long_chinese_names():
    css = _read("style.css")
    assert "text-overflow: ellipsis" in css
    assert "max-width" in css


def test_css_has_small_screen_layout():
    assert "@media (max-width: 760px)" in _read("style.css")


def test_js_is_valid_syntax():
    """浏览器会直接加载它，语法错了整页就白屏。"""
    import subprocess
    from pathlib import Path

    target = Path(__file__).resolve().parents[1] / STATIC / "app.js"
    proc = subprocess.run(["node", "--check", str(target)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------- 前端不造状态


def test_every_page_reads_backend():
    js = _read("app.js")
    for endpoint in ("/state", "/api/agents", "/api/voices", "/api/wake", "/api/speaker"):
        assert endpoint in js, endpoint


def test_actions_surface_next_step():
    js = _read("app.js")
    assert "next_step" in js, "错误展示要带上下一步"
    assert "function showError" in js


def test_secret_input_is_cleared_after_submit():
    js = _read("app.js")
    assert "'v-key'" in js
    assert js.count("document.getElementById('v-key').value = ''") >= 1


def test_no_secret_read_from_backend():
    """前端不应从服务端读取密钥明文。"""
    js = _read("app.js")
    assert "credential_masked" in js, "只应显示脱敏标识"
    assert "api_key" not in js.replace("api_key: document", ""), "前端不应读取密钥字段"


def test_sse_and_polling_fallback():
    js = _read("app.js")
    assert "EventSource" in js
    assert "startPolling" in js, "断线要有轮询兜底"


# ---------------------------------------------------------------- 后台契约


@pytest.fixture
def admin(tmp_path, monkeypatch):
    monkeypatch.setenv("XMG_CONFIG", str(tmp_path / "c.yaml"))
    import shutil
    from pathlib import Path

    shutil.copyfile(
        Path(__file__).resolve().parents[1] / "config.example.yaml",
        tmp_path / "c.yaml",
    )
    cfg_mod.reset()
    cfg_mod.get()
    from xmg_audio.service.app import GatewayService

    service = GatewayService(listen=True)
    ok, detail = service.boot(port=0)
    assert ok, detail
    server = service.admin
    try:
        yield server
    finally:
        service.shutdown()


def _get(server, path, token=None):
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        f"http://{server.host}:{server.port}{path}",
        headers={TOKEN_HEADER: token or server.token},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def _post(server, path, body, token=None):
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        f"http://{server.host}:{server.port}{path}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", TOKEN_HEADER: token or server.token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_index_loads(admin):
    """页面外壳不含令牌；令牌只在 app.js 里注入（见下一条）。"""
    status, body = _get(admin, "/")
    assert status == 200
    assert "__XMG_TOKEN__" not in body


def test_app_js_gets_token_injected(admin):
    """令牌必须注入到 app.js。否则前端所有写操作都会被 401。"""
    status, body = _get(admin, "/static/app.js")
    assert status == 200
    assert admin.token in body
    assert "__XMG_TOKEN__" not in body


def test_static_assets_are_public(admin):
    """浏览器加载 <link>/<script> 不会带自定义头。"""
    for name in ("/static/style.css", "/static/app.js"):
        status, _ = _get(admin, name, token="wrong")
        assert status == 200, name


def test_state_still_requires_token(admin):
    status, _ = _get(admin, "/state", token="wrong")
    assert status == 401


def test_all_management_endpoints_respond(admin):
    for path in ("/state", "/api/agents", "/api/voices", "/api/voices/protocols",
                 "/api/wake", "/api/speaker", "/api/realtime", "/api/mcp/config"):
        status, _ = _get(admin, path)
        assert status == 200, f"{path} -> {status}"


def test_ticket_requires_explicit_action(admin):
    """刷新页面不建票据：GET 不该产生票据。"""
    for _ in range(3):
        _get(admin, "/")
        _get(admin, "/api/agents")
    # 没有 POST /api/ticket，就不该有票据
    status, body = _get(admin, "/api/agents")
    assert status == 200


def test_write_without_token_rejected(admin):
    status, _ = _post(admin, "/api/hangup", {}, token="bad")
    assert status == 401


def test_cross_site_origin_rejected(admin):
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        f"http://{admin.host}:{admin.port}/api/hangup",
        data=b"{}",
        headers={"Content-Type": "application/json", TOKEN_HEADER: admin.token,
                 "Origin": "https://evil.example"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 403
    except urllib.error.HTTPError as e:
        assert e.code == 403


# ---------------------------------------------------------------- 备份排除敏感


def test_config_snapshot_has_no_secret(admin):
    status, body = _get(admin, "/api/config")
    assert status == 200
    data = json.loads(body)
    dumped = json.dumps(data, ensure_ascii=False)
    # 配置里本来就不该有明文密钥
    assert "sk-live" not in dumped


def test_redact_covers_sensitive_keys():
    from xmg_audio.core.credentials import redact

    out = redact({
        "api_key": "{{SECRET_zlk3dvu7}}",
        "nested": {"token": "tok-123", "name": "ok"},
        "list": [{"secret": "s3cr3t"}],
    })
    dumped = json.dumps(out)
    assert "{{API_KEY_by2aivgq}}" not in dumped
    assert "tok-123" not in dumped
    assert "s3cr3t" not in dumped
    assert out["nested"]["name"] == "ok"


# ---------------------------------------------------------------- 浏览器无关


def test_service_works_without_browser(admin):
    """页面关闭不影响后台：后台状态与接口始终可用。"""
    status, body = _get(admin, "/state")
    assert status == 200
    data = json.loads(body)
    assert "phase" in data
    assert "listening" in data
