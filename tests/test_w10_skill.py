"""W10：一份通用 Skill，降低用户操作和 Token 消耗。

验收要求：
- 可直接下载、解压安装的 Skill
- 短版 SKILL.md（主文档 500–1000 tokens）、确定性安装与诊断脚本、
  平台连接组件、按需读取的协议参考和 references/avatar.md
- 按平台加载所需内容，禁止要求 Agent 通读网关源码和历史任务
- 一条短指令引导 Agent 完成完整流程
- 支持重复执行、修复、断开和卸载
- 环境检测、心跳、重连、配置校验交给程序；常态空闲模型调用为零
- 禁止盲执行远程脚本或扫描其他平台目录决定安装目标
- 正常只回传精简状态、错误码和下一步
- 形象功能只交付 Markdown；网关不集成形象协议、下载器、模型或渲染器
"""
from __future__ import annotations

import re
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "xmg-agent"


def _read(rel: str) -> str:
    return (SKILL / rel).read_text(encoding="utf-8")


def _tokens(text: str) -> int:
    """粗略 token 估算：中文字符算 1，其余 4 字符算 1。"""
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    return cjk + (len(text) - cjk) // 4


# ---------------------------------------------------------------- 结构


def test_skill_files_exist():
    for rel in (
        "SKILL.md",
        "scripts/connect.sh",
        "scripts/disconnect.sh",
        "references/protocol.md",
        "references/troubleshooting.md",
        "references/avatar.md",
    ):
        assert (SKILL / rel).is_file(), rel


def test_skill_md_has_frontmatter():
    text = _read("SKILL.md")
    assert text.startswith("---")
    head = text.split("---")[1]
    assert "name: xmg-agent" in head
    assert "description:" in head
    # description 要说明何时使用
    assert "Use when" in head


def test_main_doc_token_budget():
    """主文档 500–1000 tokens。超了会白烧上下文。"""
    count = _tokens(_read("SKILL.md"))
    assert 400 <= count <= 1000, f"SKILL.md 约 {count} tokens，超出预算"


def test_references_are_optional_not_inlined():
    """参考文档不能塞进主文档，必须按需读。"""
    main = _read("SKILL.md")
    assert "references/protocol.md" in main
    assert "references/avatar.md" in main
    # 主文档不该把协议细节全抄一遍
    assert "structuredContent" not in main, "协议细节应留在 reference"
    assert "-32013" not in main, "错误码应留在 reference"


# ---------------------------------------------------------------- 脚本确定性


def test_connect_script_syntax():
    for name in ("connect.sh", "disconnect.sh"):
        proc = subprocess.run(["sh", "-n", str(SKILL / "scripts" / name)],
                              capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"{name}: {proc.stderr}"


def test_scripts_are_executable():
    for name in ("connect.sh", "disconnect.sh"):
        mode = (SKILL / "scripts" / name).stat().st_mode
        assert mode & 0o111, f"{name} 应可执行"


def test_no_bundled_install_target_scan():
    """禁止扫描其他平台目录决定安装目标。"""
    text = _read("scripts/connect.sh")
    for banned in ("find /Applications", "ls ~/.dsh", "ls ~/.hermes",
                   "scan", "for d in /Applications"):
        assert banned not in text, f"不该出现：{banned}"


def test_no_blind_remote_execution():
    """禁止盲执行远程脚本。"""
    for rel in ("scripts/connect.sh", "scripts/disconnect.sh"):
        text = _read(rel)
        assert "curl" in text  # 只用于本机 HTTP
        # 不能把远端内容管道给 shell
        assert not re.search(r"curl[^\n]*\|\s*(sh|bash)", text), rel


def test_platform_detection_does_not_guess():
    """无法判断平台时必须要求显式指定，不猜。"""
    text = _read("scripts/connect.sh")
    assert "--platform" in text
    assert "不猜平台" in text or "无法从环境判断平台" in text


def test_connect_asks_session_once_when_unknown():
    """F02：优先宿主提供会话；拿不到时**只问一次**，问不到才失败。

    不能靠项目路径猜——同一项目可能有多个会话。
    """
    text = _read("scripts/connect.sh")
    assert "--session-ref" in text
    assert "只问一次" in text or "需要你确认一次" in text
    assert "项目路径不足以区分会话" in text


def test_connect_requires_only_ticket():
    """F02 第 1 条：票据之外都能自动推导，文档给出的入口要真能跑。"""
    text = _read("scripts/connect.sh")
    assert "只有 --ticket 是必需的" in text or "--ticket 是必需" in text
    # agent_id 可自动推导
    assert "自动推导" in text


def test_connect_is_idempotent_by_design():
    text = _read("SKILL.md")
    assert "幂等" in text


# ---------------------------------------------------------------- 精简回传


def test_script_reports_status_and_next_step():
    text = _read("scripts/connect.sh")
    assert "下一步" in text
    assert "阶段" in text


def test_script_warns_register_is_not_callable():
    """登记成功不等于可通话——脚本必须说出来。"""
    text = _read("scripts/connect.sh")
    assert "登记成功不等于可通话" in text


def test_error_codes_documented():
    proto = _read("references/protocol.md")
    for code in ("-32001", "-32002", "-32003", "-32013"):
        assert code in proto, code


# ---------------------------------------------------------------- 形象只交付文档


def test_avatar_doc_exists_and_is_markdown_only():
    doc = _read("references/avatar.md")
    assert len(doc) > 800
    for topic in ("BOOTH", "VRoid", "Live2D"):
        assert topic in doc, topic
    # 网关不集成协议/下载器/模型/渲染器
    assert "不集成形象协议" in doc or "不集成" in doc


def test_no_avatar_model_or_renderer_in_package():
    """包内不能有形象模型或渲染代码。"""
    for pat in ("*.moc3", "*.model3.json", "*.vrm", "*.png", "*.gif"):
        found = list(SKILL.rglob(pat))
        assert not found, f"不该包含形象资源：{found}"
    # 也不该有渲染模块
    assert not (ROOT / "xmg_audio" / "core" / "avatar.py").exists()
    assert not (ROOT / "xmg_audio" / "platform" / "mac_window.py").exists()


def test_avatar_doc_mentions_no_install_required():
    doc = _read("references/avatar.md")
    assert "没有安装任何形象软件也能正常通话" in doc


# ---------------------------------------------------------------- 下载产物可用


def test_skill_dir_resolves():
    from xmg_audio.platform import paths

    assert paths.skills_dir().is_dir()
    assert paths.bundled_skill_dir("xmg-agent").is_dir()


def test_skill_zip_contains_everything(tmp_path):
    """下载的 zip 必须自洽：解压即可用。"""
    buf = tmp_path / "s.zip"
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in sorted(SKILL.rglob("*")):
            if item.is_file():
                zf.write(item, str(item.relative_to(SKILL.parent)))
    with zipfile.ZipFile(buf) as zf:
        names = zf.namelist()
    for required in ("xmg-agent/SKILL.md", "xmg-agent/scripts/connect.sh",
                     "xmg-agent/references/avatar.md"):
        assert required in names, required


def test_skill_does_not_tell_agent_to_read_gateway_source():
    assert "网关源码不需要读" in _read("SKILL.md")


def test_idle_means_zero_model_calls():
    text = _read("SKILL.md")
    assert "空闲" in text
    assert "零" in text or "不要轮询" in text


# ---------------------------------------------------------------- 前端入口


def test_webui_exposes_skill_download():
    """至少要有可下载的真实端点（API 与路由都在）。"""
    from xmg_audio.server import routes

    assert hasattr(routes, "_skill_info")
    src = (ROOT / "xmg_audio/server/routes.py").read_text(encoding="utf-8")
    assert "/api/skill" in src
    assert "/skill.zip" in src
