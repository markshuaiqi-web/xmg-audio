# 源码映射（source-map）

本轮工作目录：`XMG-Audio-WebUI/`（下称 **NEW**）
旧项目根：`XMG-Audio-0.2-Source/`（下称 **OLD**，只读）

规则：只从 OLD **点名读取**必要文件。没有整库复制、没有递归扫描进 NEW、没有覆盖 OLD 原文件。
每条记录：来源 → 去向、保留理由、依赖、处理方式。

## 一、已迁入（逐文件）

| 来源（OLD） | 去向（NEW） | 保留理由 | 处理方式 |
|---|---|---|---|
| `xmg_audio/audio/__init__.py` | 同路径 | 包标记 | 原样 |
| `xmg_audio/audio/input.py` | 同路径 | 麦克风采集（W01/W11 需要设备与权限） | 原样 |
| `xmg_audio/audio/player.py` | 同路径 | 播放与打断（W11 音频质量） | 原样 |
| `xmg_audio/audio/vad.py` | 同路径 | 静音检测（W11） | 原样 |
| `xmg_audio/audio/asr.py` | 同路径 | 本地识别（W07 默认路径） | 原样 |
| `xmg_audio/audio/voiceprint.py` | 同路径 | 说话人验证（W05） | 原样 |
| `xmg_audio/audio/wake.py` | 同路径 | 唤醒词识别（W05） | 原样 |
| `xmg_audio/audio/wakeword_tool.py` | 同路径 | 中文词→拼音 token、冲突检查（W05） | 原样 |
| `xmg_audio/tts/__init__.py` | 同路径 | 包标记 | 原样 |
| `xmg_audio/tts/pipeline.py` | 同路径 | 播报管线、降级链、流式（W07） | 原样 |
| `xmg_audio/tts/system.py` | 同路径 | 系统语音（离线兜底） | 原样 |
| `xmg_audio/tts/edge.py` | 同路径 | Edge TTS（联网，需明示） | 原样 |
| `xmg_audio/tts/mimo.py` | 同路径 | MiMo TTS（自带 Key） | 原样 |
| `xmg_audio/tts/openai_tts.py` | 同路径 | OpenAI 兼容 TTS（W07 明确保留） | 原样 |
| `xmg_audio/core/intents.py` | 同路径 | 停/退下/挂断/回声判定（W06） | 原样 |
| `xmg_audio/core/segments.py` | 同路径 | 切句与口播长度控制（W06） | 原样 |
| `xmg_audio/core/status.py` | 同路径 | 状态总线（W09 实时刷新） | 原样 |
| `xmg_audio/core/session.py` | 同路径 | 对话状态机、打断、挂断（W06） | 小改：去掉桌面耦合 |
| `xmg_audio/core/identity.py` | 同路径 | 身份/通道/单通话模型（W03/W06） | **重做固定通道路由** |
| `xmg_audio/interfaces.py` | 同路径 | 冻结契约 | 原样 |
| `xmg_audio/registry.py` | 同路径 | 按 type 注册（通用，非 Agent 专用） | 原样 |
| `xmg_audio/platform/__init__.py` | 同路径 | 平台守卫 | 原样 |
| `xmg_audio/platform/listener.py` | 同路径 | 端口独占 | 原样 |
| `xmg_audio/platform/microphone.py` | 同路径 | 麦克风授权（W01） | 原样 |
| `xmg_audio/platform/paths.py` | 同路径 | 数据/配置/日志/模型路径 | 小改：去掉 App 名耦合 |
| `xmg_audio/platform/process.py` | 同路径 | 进程管理（MCP bridge 需要） | 原样 |
| `xmg_audio/platform/system_tts.py` | 同路径 | macOS `say` 封装 | 原样 |
| `xmg_audio/platform/autostart.py` | 同路径 | 登录自启（W01） | 小改：独立标签防冲突 |
| `xmg_audio/config.py` | 同路径 | 配置加载/校验/原子写（W03/W07 基础） | 重做：新 schema |

## 二、明确排除（附理由）

| OLD 中的东西 | 为何不迁 |
|---|---|
| `xmg_audio/platform/mac_window.py` | 桌面窗口/WebKit/菜单栏/悬浮球，本卡 W00 明确排除 |
| `xmg_audio/core/avatar.py` | 形象渲染与专用 API；本卡要求形象**只交付 Markdown**（W10） |
| `xmg_audio/desktop.py` | 桌面会话生命周期，被 NEW 的后台服务取代（W01） |
| `xmg_audio/agents/*` | ACP/CLI/openai/router 等通用路由与直连聊天模型，W00 明确排除 |
| `plugins/hermes-desktop/`、`plugins/dsh-desktop/` | 作为**平台桥接参考**：实现移入 Skill 的连接组件，核心服务只认统一通道 |
| `macos/XMG-Audio.spec`、`scripts/build_*.sh` | Mac 应用打包与 DMG，明确排除 |
| `models/` | 外部链接；禁止跟随复制。NEW 提供独立获取与校验 |
| `.venv/`、`uv.lock`、`__pycache__`、`build/`、`dist/` | 旧环境与产物 |
| `docs/XMG-Audio-0.3-DeepSeek.md`、`docs/XMG-Audio-0.4-DeepSeek.md` | 历史任务卡，旧文件只作历史记录 |
| 用户配置/凭据/声纹/会话 | 真实用户数据，禁止迁移 |

## 三、新增（NEW 独有）

| 路径 | 作用 |
|---|---|
| `xmg_audio/service/` | 后台服务：单实例、生命周期、端口发现（W01） |
| `xmg_audio/mcp/` | 本机 MCP Server（Streamable HTTP + stdio 转接）（W02） |
| `xmg_audio/channels/` | 统一固定通道抽象 + 平台连接组件（W03/W04） |
| `xmg_audio/server/` | 仅管理用途的 HTTP + WebUI 静态资源（W09） |
| `xmg_audio/asr/`、`xmg_audio/tts/` 扩展 | 三类语音服务配置与凭据（W07） |
| `xmg_audio/realtime/` | 实时语音通话协议（W08） |
| `skills/xmg-agent/` | 通用 Skill（W10） |

## 四、依赖与许可

- 运行时依赖见 `pyproject.toml`；与 OLD 一致的核心依赖（sherpa-onnx / sounddevice /
  edge-tts / pydantic / ruamel.yaml / platformdirs / psutil / miniaudio / pypinyin）。
- 新增依赖（MCP、凭据存储）在对应卡内单独引入并记录版本。
- 迁入代码均为本项目自有代码，许可沿用 OLD 的许可声明（见 `LICENSE`）。
- 第三方：sherpa-onnx（Apache-2.0）、sounddevice（MIT）、edge-tts（LGPL-3.0）、
  pypinyin（MIT）、ruamel.yaml（MIT）、pydantic（MIT）、platformdirs（MIT）、
  psutil（BSD-3-Clause）、miniaudio（MIT）。

## 五、独立性约束（每卡维持）

- NEW 不得依赖 OLD 目录、旧虚拟环境、旧应用资源或外部源码链接。
- 不得出现硬编码开发机绝对路径。
- 每卡完成后重跑：干净临时路径解包安装 + 烟测（见 `docs/progress.md` 中 W00 证据）。
