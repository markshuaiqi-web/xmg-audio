"""W00：独立项目骨架与源码边界。

验收要求：解压到与 OLD 无关的临时路径，在干净环境安装并运行烟测；
输出实际导入位置、依赖与文件清单；禁止依赖父目录、旧虚拟环境或硬编码路径。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_package_imports_from_new_project_only():
    """导入路径必须落在 NEW，不能在 OLD 或父目录。"""
    import xmg_audio

    pkg = Path(xmg_audio.__file__).resolve()
    assert pkg.parent == ROOT / "xmg_audio", f"从错误位置导入：{pkg}"
    # 只要求「从本工程导入」，不写死目录名——源码可能被复制成别的名字。
    # 上面那条 `pkg.parent == ROOT / "xmg_audio"` 已经足以排除旧工程
    # （旧工程的 xmg_audio 在上一级，父目录对不上）。
    assert str(pkg).startswith(str(ROOT)), f"导入了工程外的副本：{pkg}"


def test_no_import_of_excluded_desktop_modules():
    """排除项：桌面窗口、形象渲染、通用 Agent 路由。"""
    for mod in (
        "xmg_audio.platform.mac_window",
        "xmg_audio.core.avatar",
        "xmg_audio.desktop",
        "xmg_audio.agents",
    ):
        assert mod not in sys.modules, f"不该加载 {mod}"


def test_excluded_source_files_are_absent():
    """这些文件被明确排除，源码树里就不该存在。"""
    for rel in (
        "xmg_audio/platform/mac_window.py",
        "xmg_audio/core/avatar.py",
        "xmg_audio/desktop.py",
        "xmg_audio/agents",
        "plugins",
        "macos/XMG-Audio.spec",
    ):
        assert not (ROOT / rel).exists(), f"不该迁入 {rel}"


def test_no_old_environment_or_artifacts():
    """构建产物、模型、旧锁文件不该跟过来。

    `.venv` 不在检查范围内：它是 `.gitignore` 排除的正常工作环境，
    任何一份能跑的工作副本都会有；要防的是把**构建产物和模型**打进源码。
    """
    for rel in ("build", "dist", "models", "uv.lock.old"):
        assert not (ROOT / rel).exists(), f"不该带 {rel}"
    # models 必须是外部引用，不能是被复制进来的实体目录
    models = ROOT / "models"
    assert not (models.is_dir() and not models.is_symlink())


def test_version_is_0_4():
    import xmg_audio

    assert xmg_audio.__version__ == "0.4"


def test_config_schema_has_no_global_active_agent():
    """W00 排除「全局 active 切换」：schema 里不应再有 agent.active。"""
    from xmg_audio import config

    cfg = config.Config()
    dumped = cfg.model_dump()
    assert "active" not in dumped["agent"], "不该有全局 active"
    assert "profiles" not in dumped["agent"], "不该有 profile 枚举（改为 identities+channels）"


def test_config_has_new_service_and_mcp_sections():
    from xmg_audio import config

    cfg = config.Config()
    assert cfg.service.host == "127.0.0.1"
    assert cfg.mcp.enabled is True
    assert cfg.security.require_token is True
    assert cfg.voices.tts == []


def test_no_hardcoded_dev_paths_in_source():
    """禁止硬编码开发机绝对路径。"""
    import re

    offenders = []
    for path in (ROOT / "xmg_audio").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            if re.search(r"/Users/[a-z]", line) and "example" not in line.lower():
                # 注释里可以说明，但不能出现在实际逻辑里
                if not line.strip().startswith("#"):
                    offenders.append(f"{path.relative_to(ROOT)}: {line.strip()[:80]}")
    assert not offenders, "发现硬编码开发机路径：\n" + "\n".join(offenders)


def test_doctor_reports_missing_models_without_crashing(capsys):
    from xmg_audio.doctor import run_doctor

    code = run_doctor(models_dir=str(ROOT / "__no_such_models__"))
    out = capsys.readouterr().out
    assert code == 1, "缺模型必须返回非零"
    assert "模型 kws" in out and "缺" in out
    assert "结论" in out


def test_doctor_explains_where_to_get_models(capsys):
    from xmg_audio.doctor import run_doctor

    run_doctor(models_dir=str(ROOT / "__no_such_models__"))
    out = capsys.readouterr().out
    assert "sherpa-onnx" in out, "要给获取途径，不能只说缺"
    assert "XMG_MODELS_DIR" in out, "要说明路径配置方式"


def test_config_dir_uses_new_app_name():
    """回归：配置目录必须用 `xmg-audio-webui`，不能是旧版 `xmg-audio`。

    早先 `config._user_config_dir()` 硬编码旧名，导致真实运行时
    读写**旧应用的配置目录**：读不到自己的身份，还可能改到旧配置。
    所有测试都因设了 `XMG_CONFIG` 而掩盖了这个 bug。
    """
    import os

    from xmg_audio.platform import paths

    env = dict(os.environ)
    env.pop("XMG_CONFIG", None)
    env.pop("XMG_DESKTOP_HOME", None)
    proc = __import__("subprocess").run(
        [str(Path(__file__).resolve().parents[1] / ".venv/bin/python"), "-c",
         "from xmg_audio import config; print(config._user_config_dir())"],
        capture_output=True, text=True, env=env, timeout=60, check=False,
    )
    out = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    assert paths.APP_NAME in out, f"配置目录应为 {paths.APP_NAME}：{out}"
    assert not out.endswith("/xmg-audio"), f"不能指向旧版目录：{out}"
