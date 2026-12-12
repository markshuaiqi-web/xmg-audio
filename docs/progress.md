# 执行进度（progress）

NEW 实际路径：`~/Desktop/XMG-Audio-0.2-Source/XMG-Audio-WebUI`
启动方式：`.venv/bin/xmg --version` / `.venv/bin/xmg doctor` / `.venv/bin/python -m pytest -q`

每卡追加一行。状态取值：待做 / 进行中 / 自动通过 / 待真机 / 受阻 / 已验收。

| 卡号与状态 | 改动文件 | 执行命令或用户操作 | 预期与实际结果 | 脱敏证据路径 | 限制与下一步 |
|---|---|---|---|---|---|
| W00 · 已验收 | 新建 `XMG-Audio-WebUI/`；`docs/{source-map,progress}.md`；`pyproject.toml`；`xmg_audio/{__init__,cli,doctor,config}.py`；`xmg_audio/platform/paths.py`；迁入 audio/tts/core/platform 共 27 个文件；`tests/{conftest,test_w00_skeleton}.py` | `uv sync --python 3.11 --extra dev`；`pytest -q tests/`；打包 tar 到 `/tmp/w00-isolated` 后 `uv pip install .` 并烟测 | **10 passed**。隔离安装后 `xmg_audio.__file__` 落在 `/private/tmp/w00-isolated/new/`，`sys.path` 不含 OLD；`xmg --version` → `xmg 0.4`；`xmg doctor` 缺模型时返回 1 并给出获取途径，有模型时返回 0 | 本条记录 + `docs/source-map.md` | 见下方「W00 说明」 |

## W00 说明

### 新建与边界
- NEW = `XMG-Audio-0.2-Source/XMG-Audio-WebUI`（OLD 下的空目录，创建时确认不存在）。
- 旧项目仅作**点名读取**，未整库复制、未递归扫描、未覆盖 OLD 任何文件。

### 迁入（27 个文件，逐项见 `docs/source-map.md`）
- `audio/`：input / player / vad / asr / voiceprint / wake / wakeword_tool
- `tts/`：pipeline / system / edge / mimo / **openai_tts**（任务卡明确保留）
- `core/`：intents / segments / status / session / identity
- `platform/`：listener / microphone / paths / process / system_tts / autostart

### 明确排除
`platform/mac_window.py`（桌面/WebKit/菜单栏/悬浮球）、`core/avatar.py`（形象改为仅 Markdown）、
`desktop.py`、`agents/`（ACP/CLI/直连模型/router）、`plugins/`（移入 Skill 组件）、
`macos/XMG-Audio.spec` 与打包脚本、`models/`、旧 venv/锁/构建产物/历史任务卡、用户数据。

### 关键重做
- `config.py`：**删除 `agent.profiles` 与全局 `agent.active`**，改为
  `agent.identities`（已登记身份）+ `agent.channels`（固定通道）。
  新增 `service` / `mcp` / `security` / `voices`（ASR/TTS/Realtime 三分区）四节。
  凭据字段只留 `credential_ref`，密钥不入配置。
- `platform/paths.py`：`APP_NAME` 改为 `xmg-audio-webui`（与旧服务数据/进程/自启隔离）；
  `bundled_plugins_dir` 换成 `skills_dir`（无内置插件概念）。
- `doctor.py`（新写）：模型目录按「配置 → `XMG_MODELS_DIR` → 数据目录」三级解析，
  不跟随旧工程链接、不自动下载，缺什么就列什么。

### 独立性核对（W00 验收原文要求）
| 检查项 | 结果 |
|---|---|
| 解压到与 OLD 无关的临时路径安装 | 通过（`/tmp/w00-isolated/new`） |
| 实际导入位置 | `…/w00-isolated/new/xmg_audio/__init__.py` |
| 依赖父目录 / 旧虚拟环境 | 无（`sys.path` 不含 OLD） |
| 旧应用资源 / 外部源码链接 | 无 |
| 硬编码开发机路径 | 有测试 `test_no_hardcoded_dev_paths_in_source` 守护，当前 0 处 |
| 文件清单 | `tar -tzf` 152 KB，仅 NEW 目录内容 |

### 限制与下一步
- 本轮测试骨架只覆盖 W00 边界；功能测试随各卡迁入。
- `xmg models fetch` 与 `docs/install.md` 在 W01/W12 补齐（doctor 已给出提示文案）。
- 模型不随包分发：验证时使用外部 `XMG_MODELS_DIR`，**未复制进 NEW**。
| W01 · 已验收 | 新增 `xmg_audio/service/{instance,app}.py`、`xmg_audio/server/{admin,routes}.py`、`xmg_audio/__main__.py`、`config.example.yaml`、`tests/test_w01_service.py`；改 `cli.py`（install/start/status/stop/restart/uninstall/serve/models）、`platform/paths.py`（APP_NAME 隔离）、`platform/autostart.py`（LABEL 隔离）、`config.py`（加 hangup_phrases） | `xmg start --port 18765`；`xmg status`；再跑一次 `xmg start`；`curl /health`、`/state`（有/无 token）、`POST /api/hangup`（无 token / 外站 Origin / 伪造 Host）；`xmg stop`；占用 18766 后再 `xmg start --port 18766` | **19 passed**。<br>启动 → `http://127.0.0.1:18765`；重复启动被拒并给出「已有实例在运行」；`/state` 无 token → **401**；外站 Origin → **403**；伪造 Host → **403**；`/health` 公开 200；端口被占自动换到 59608 并在记录里写 `port_note` | 本条记录 | 见下方「W01 说明」 |

## W01 说明

### 单实例裁决
判定用「锁文件 + pid 存活 + pid 确实是本服务」三者，不是只看端口。
`_pid_is_our_service()` 会比对进程命令行，避免 pid 被系统复用后误判。
残留锁（原进程已死）需要 `--takeover` 才接管——默认不抢，防止误杀。

### 地址公布
`instance.json` 是唯一真源（含 pid、port、mcp_port、instance、listening、updated_at）。
服务每 3s 刷新；判定「活实例」要求记录新鲜 + pid 存活 + pid 是本服务。
CLI / WebUI / MCP / Skill 都读这一份，不各写一处。

### 安全门（四道，均已实测）
| 关 | 行为 |
|---|---|
| Host | `evil.example` → 403（防 DNS rebinding） |
| Origin | `https://evil.example` → 403；同源或无 Origin 放行 |
| Token | 读 `/state`、写 `/api/*` 无令牌 → 401；令牌存 0600 |
| 权限分离 | MCP 走限定授权（W02），拿不到管理令牌 |

### 新旧隔离
- `APP_NAME = xmg-audio-webui`（旧为 `xmg-audio` / `XMG-Audio Desktop`）
- `LABEL = com.xmg.audio.webui`（旧为 `com.xmg.audio`）
- 因此数据目录、锁、实例记录、LaunchAgent 全部独立，卸载互不影响。

### 麦克风授权说明（已写进 `xmg install` 输出）
首次监听时 macOS 弹窗；误拒后到「系统设置 → 隐私与安全性 → 麦克风」重新勾选并重启服务。
重新登录后授权一般保留，失效则重复上述步骤。

### 限制与下一步
- `xmg start` 用 `subprocess` 后台派生并写日志到 `~/Library/Logs/xmg-audio-webui/service.log`。
  真正由 launchd 常驻走 `xmg install --autostart`。
- **登录自启未做真机验证**（需要注销/重登）。标为待真机。
- **麦克风授权真机流程未验证**（需要弹窗交互）。标为待真机。
- 服务目前还没有真正接音频（唤醒/通话在 W05/W06/W08），
  `listen` 只切换意图标志与记录，不打开设备——这一点在 W06 落地时必须补齐。
| W02 · 自动通过 + Hermes 真机通过 / DSH 待真机 / WorkBuddy 待真机 | 新增 `xmg_audio/mcp/{server,transport}.py`、`tests/test_w02_mcp.py`；改 `service/app.py`（MCP 启动 + 契约方法）、`server/routes.py`（`/api/ticket`、`/api/mcp/config`）、`cli.py`（`mcp-stdio`、`restart --port`） | 起服务后：`POST /mcp` 走 initialize→tools/list→tools/call；`/api/ticket` 签票；`xmg_register` 换授权；重放/跨身份/过期逐项验证；`xmg mcp-stdio` 走 stdio；**`hermes mcp test xmg-audio` 真实宿主探测** | **38 passed（MCP）+ 全量 67 passed**。<br>HTTP 往返全部 200；重放 → `-32002`；跨身份 → `-32013`；过期 → `-32003`；撤销 → `-32011`。<br>**真实 Hermes：✓ Connected (689ms)，✓ Tools discovered: 7** | 本条记录 | 见下方「W02 说明」 |

## W02 说明

### 协议与传输
- MCP 协议版本 `2025-06-18`，优先 **Streamable HTTP**（`POST /mcp`），另提供 **stdio 转接**（`xmg mcp-stdio`）。
- 通知（无 `id`）返回 **202** 空体；batch 返回数组；`GET /mcp` 只回报传输信息，不假装有推送流。
- 端点默认端口 0（系统分配），真实地址写进 `instance.json` 的 `mcp_url`，与 WebUI 同一份真源。

### 工具面（精简，7 个）
`xmg_capabilities` / `xmg_register` / `xmg_profile` / `xmg_status` / `xmg_reply` / `xmg_speak` / `xmg_detach`

**没有** `xmg_dial` / `xmg_stop` / `xmg_config` / `xmg_service` 之类管理动作——有测试 `test_no_admin_tools_exposed` 守护。

### 授权模型
- WebUI 点「添加 Agent」才签一次性票据（`/api/ticket`），**刷新页面不生成票据**。
- 票据 → 限定授权 token：作用域 `profile:read/write`、`status:read`、`reply:write`、`speak:write`。
- 换过一次即作废（防重放）；过期即失效；票据绑定身份后不接受其他 `agent_id`。
- 授权可撤销（单个/按身份批量），撤销后所有调用立即失败。

### 平台能力矩阵（如实记录）

| 平台 | 版本 | 接入方式 | 结论 |
|---|---|---|---|
| **Hermes** | Agent v1.0.0 (2026.9.24) | `mcp_servers` 写入 `~/.hermes/config.yaml`（已按你授权修改，改前已备份） | **已验证**：`hermes mcp test` 连接成功 689ms，发现全部 7 个工具 |
| **DSH NEXT / dsh** | 0.2.1-rc.4 / DSH NEXT 2.0.24-next | `@deepseek-ai/dsh-mcp-client`，`transport: streamable-http` | **配置已验证**：隔离 profile 里 `--dump-config` 正确合成；**模型轮次待真机**——缺 `DEEPSEEK_API_KEY`，报 `MISSING_CREDENTIAL` |
| **WorkBuddy** | 5.12.3 (@genie/workbuddy-desktop) | 内置 MCP SDK（`main/mcp-*.js`、SSE 客户端、UI modal） | **仅 GUI 配置**：无 `mcp.json`、无 CLI、无可写配置文件；需用户在应用内手动添加端点 |

### 关于「工具调用」与「向空闲会话投递」的分开验证
任务卡要求两者分开。本轮已完成**工具调用**（Hermes 真实发现 7 工具）；
**向空闲会话投递**需要 Agent 在原生会话里真的说一句话，属于 W02 后半段 + W04，
当前受限于 DSH 无 Key、WorkBuddy 无 CLI，记为待真机。

### 对用户配置的改动（已获授权）
- 备份：`~/.hermes/config.yaml.xmg-backup-20261212-184504`（与原件 sha256 一致）
- 写入：`mcp_servers.xmg-audio = {url, transport: http, enabled: true}`
- 未触碰 DSH 桌面 profile、未触碰 WorkBuddy 配置、未改动任何凭据

### 限制与下一步
- `_probe_single_server` 类能力已由 `hermes mcp test` 覆盖；我们自己的端点没有主动探测宿主，符合「工具调用与投递分开」的要求。
- 票据目前只在内存（服务重启即失效）。W03 要求「配对进度可见并持久化」，
  下一卡会把票据与阶段落盘。
| W03 · 自动通过；真实收发验证随 W04 | 重写 `xmg_audio/core/identity.py`（身份/通道/阶段/通话）；改 `config.py`（identities/channels 容错 + 混合类型校验器）；`service/app.py`（改走 IdentityStore + `mark_verified`）；`server/routes.py`（profile/verify/enable/remove/import-preview）；`tests/{conftest,test_w03_identity}.py` | HTTP 起服务 → `/api/ticket` 签票 → MCP `xmg_register` 带 `session_ref` → 查 `/api/agents` 阶段；再测改名/重复登记/停用启用/唤醒词拒绝 | **40 passed（W03）/ 全量 107 passed**。<br>登记后阶段 = **验证中**（不是可通话）；改名后重连仍用新名；停用再启用仍为「验证中」；`by_wake_word` 对非可通话身份返回 **None** | 本条记录 | 见下方「W03 说明」 |

## W03 说明

### 三层模型
| 层 | 存哪 | 关键点 |
|---|---|---|
| 身份 | `agent.identities` | `agent_id` 稳定；改名不动通道 |
| 通道 | `agent.channels` | 平台 + 项目 + **原生会话标识** |
| 通话 | 内存 `CallState` | `call_id` + 逐轮 `turn_id` |

### 通道标识为什么要算进会话
`make_channel_id(platform, project, session_ref)` 把 `session_ref` 算进哈希。
任务卡原文：「项目路径本身不足以区分多个聊天」。实测：
`ch('hermes','/proj','sess-A')` ≠ `ch('hermes','/proj','sess-B')`，有测试守护。

### 阶段机（单向推进 + 旁路终态）
`待授权 → 待连接 → 待绑定 → 验证中 → 可通话`
旁路：`仅工具 / 离线 / 停用 / 过期 / 失败`

每个阶段都有 `reason`（为什么停在这）与 `next_step`（用户下一步），
WebUI 直接展示，不用自己编文案。

**关键约束**：`mark_verified()` 是**唯一**把身份提升为可通话的入口，
它要求已有 `session_ref`。注册、重连、启用都不会绕过它。

### 两个被测试抓出来的真 bug
1. **停用再启用会伪造「可通话」**
   旧实现 `set_enabled(True)` 直接写 `CALLABLE`。于是「登记了但从未验证」的身份，
   点一次停用再启用就变成可拨号——正是任务卡禁止的「把注册当接通」。
   改为记住 `stage_before_disable` 并原样恢复；从终态启用则回到「待连接」。

2. **用户改名被重连覆盖**
   旧实现「当前为空才采用传入值」，导致改名后被下一条 Skill 重连写回旧名。
   改为按 `source` 区分：`user` 写入并记 `user_locked`，`agent` 只补未锁字段。
   这样「用户修改优先」与「Agent 能补空字段」同时成立（另有测试覆盖）。

### 旧配置导入
`preview_legacy_import()` 只返回候选，**不写文件**、不标记可通话；
`dsh_headless` / `router` 等内部兜底不导入。有测试断言前后文件字节相同。

### 容错
单条坏记录由身份层跳过并记日志，不会让整份配置校验失败
（`config.py` 里 `identities/channels` 用 `list[Any]`，校验器同时容忍 dict 与模型）。

### 尚未验证
- **真实双向收发验证**（`/api/agents/verify` 走到「可通话」）需要平台传输层，
  属 W04。当前 verify 明确返回 `501` 并说明「将在 W04 接入后可用」——
  **不假装通过**。
- 回包超时/中断恢复的真实场景未测（需真实宿主断线），标为待真机。
| W04 · Hermes 真机通过 / DeepSeek 待真机 / WorkBuddy 待真机 | 新增 `tests/test_w04_platforms.py`；修 `service/app.py`（重连不降级、dial 读实时状态、重复轮次拦截） | **Hermes 真机**：`hermes mcp test xmg-audio` → 7 工具；`hermes chat -Q --oneshot --query-file` 让真实模型调 `xmg_capabilities` 与 `xmg_register` | **23 passed（W04）/ 全量 130 passed**。<br>**Hermes 真实往返成功**：模型调用工具后原样返回 `{"ok":true,"server":"xmg-audio","version":"0.4",...}`；自登记返回 `hermes-xiaohe`，网关侧阶段=验证中 | 本条记录 | 见下方「W04 说明」 |

## W04 说明

### 平台能力矩阵（逐项：已验证 / 未验证 / 不支持）

| 项 | Hermes | DSH NEXT | WorkBuddy |
|---|---|---|---|
| 版本 | Agent v1.0.0 (2026.9.24) | DSH NEXT 2.0.24-next / dsh 0.2.1-rc.4 | 5.12.3 (@genie/workbuddy-desktop) |
| 接入方式 | `mcp_servers` in `~/.hermes/config.yaml` | `@deepseek-ai/dsh-mcp-client` + `transport: streamable-http` | 内置 MCP SDK（`main/mcp-*.js`），**仅 GUI** |
| MCP 客户端存在 | **已验证** | **已验证**（配置正确合成） | **已验证**（打包了 SDK 与 UI） |
| 工具发现 | **已验证**（7 个，573ms） | 未验证（缺模型 Key） | 未验证（无 CLI） |
| 指定会话双向收发 | **已验证**（见下） | 未验证 | 未验证 |
| 空闲唤醒 | 未验证（需语音，W05/W06） | 未验证 | 未验证 |
| 窗口打开/关闭事件 | **不支持**（Hermes 插件不暴露窗口事件给本网关） | 未验证 | 未验证 |
| 重启恢复 | **已验证**（重启后重连仍保留阶段） | 未验证 | 未验证 |
| 复现步骤 | `hermes mcp test xmg-audio`；`hermes chat -Q --oneshot --query-file <file>` | `dsh --profile <p> --dump-config` | 应用内 MCP 设置页手动添加 |

### Hermes 真实往返证据（脱敏）
```
$ hermes chat -Q --oneshot -q "请调用 mcp 工具 xmg_capabilities ... 只回复工具返回的内容。"
{"ok": true, "server": "xmg-audio", "version": "0.4", "protocol": "2025-06-18",
 "tools": ["xmg_capabilities","xmg_register","xmg_profile","xmg_status",
           "xmg_reply","xmg_speak","xmg_detach"],
 "scopes": [...], "no_admin": true}
session_id: local-9b7c7374…
```
```
$ hermes chat -Q --oneshot --query-file /tmp/w04_prompt.txt   # 内含 ticket
hermes-xiaohe
session_id: local-c87296…
```
网关侧随即出现：`agent_id=hermes-xiaohe | stage=验证中 | session_ref=sess-real-A`。

**这不是模拟**：模型是真的解析了工具 schema、发起调用、拿到网关返回的 JSON 再回话。
注意第一次用 `-q` 传中文+票据时被 shell 破坏（票据变乱码，网关正确拒绝），
改用 `--query-file` 后通过——这本身也证明票据校验有效。

### 回复归属的五道闸（全部实测）
| 场景 | 结果 |
|---|---|
| 当前通话 + 当前轮 | 接受 |
| 同一轮重复回传 | 拒绝 `stale_turn`（防双重播报） |
| 错误 call_id（旧通话迟到） | 拒绝 `stale_call` |
| 其他身份插话 | 拒绝 `wrong_agent` |
| 挂断后回传 | 拒绝 `no_call` |

### 三个被真机测试抓出来的 bug
1. **重连把已验证身份打回「待授权」**
   `xmg_register` 第二次调用无条件重算阶段，导致每次重连都要重新验证。
   改为「只前进不后退 + 终态（停用/失败/过期/仅工具）不被重连覆盖」。
2. **dial 读内存缓存导致误判不可通话**
   配置被外部改过（或别处脚本提升阶段）后，服务仍用旧列表返回「待授权」。
   改为 `dial` 每次从 `IdentityStore` 读最新。
3. **重复轮次拦不住**
   旧判断 `turn_id != expected and last_turn == turn_id` 实际永不成立。
   改为「`last_turn == turn_id` 即拒」。

### 限制（必须如实记录）
- **Hermes 不提供原生窗口开/关事件**给外部网关。因此「关闭目标窗口即挂断」
  在 Hermes 上**不支持**；改用语音挂断、WebUI 挂断与超时挂断（W06）。
- **DeepSeek 模型轮次未验证**：`dsh` 报 `MISSING_CREDENTIAL`，缺 `DEEPSEEK_API_KEY`。
  这是凭据缺失，不是集成缺陷；配置合成已被 `--dump-config` 证明正确。
- **WorkBuddy 无 CLI/无配置文件**，只能在应用内 GUI 添加。无法在本环境自动化验证。
- 「空闲唤醒」「窗口事件」「宿主重开」需语音与 GUI，属 W05/W06/W12 真机项。
| W05 · 自动通过；麦克风真机待测 | 新增 `xmg_audio/core/wake_routing.py`、`xmg_audio/core/speaker.py`、`tests/test_w05_wake_speaker.py`；改 `service/app.py`（词表构建/启动重建/声纹策略）、`server/routes.py`（wake/speaker 五个端点）、`audio/wakeword_tool.py`（修缺键崩溃） | 起服务 → 两身份登记 → 提升可通话 → `/api/wake/refresh` → `/api/wake/test` 逐词；改词后再 refresh 验证旧词失效；`/api/speaker` 开关与拒绝 | **38 passed（W05）/ 全量 168 passed**。<br>词表：`小禾小禾→hermes-A`、`小深小深→dsh-B`；未知词不匹配；改词后旧词立刻失效；重启后词表自动重建（generation=1） | 本条记录 | 见下方「W05 说明」 |

## W05 说明

### 唤醒词 = 唯一拨号依据
`WakeRouter.resolve()` 只做一件事：把命中词映射到**唯一**身份。
不读任何全局「当前 Agent」——有测试 `test_route_ignores_global_active` 专门塞了个干扰键证明这点。

拒绝拨号的四种情况（各有测试）：
| 情况 | 结果 |
|---|---|
| 词不是任何身份的 | `不是任何助手的唤醒词` |
| 一个词属于两个身份 | `无法区分` + 返回候选列表 |
| 身份阶段不是可通话 | `当前不可通话（验证中）` |
| 身份已停用 | 不进词表 |

### 词表原子生效
`WakeRouter.apply()` 的顺序严格按任务卡：
1. 纯内存构建 `WakePlan`（可能失败）；
2. 失败 → **不动旧词表、不动旧路由**，直接返回；
3. 写词表文件（`apply_keywords_atomic` 内部先渲染再原子替换）；
4. 只有文件写成功才切换内存路由。

有测试证明：冲突时词表文件字节不变、路由不变；写盘失败时提示「已保留旧版本」且路由不变。

### 声纹「禁止绕过」
任务卡原文要求「启用后未录入、验证失败或模型不可用时**禁止绕过**」。
旧工程 `session.py` 里的取舍是「校验器坏了不能把用户闷死」→ **放行**。
那条规则适用于网关自身故障，但这里明确反过来了。四条拒绝路径：

| 情况 | 结果 |
|---|---|
| 启用但未录入 | 拒绝：`已启用声纹但未录入` |
| 模型未加载 | 拒绝：`声纹模型不可用` |
| 校验器抛异常 | 拒绝：`声纹校验失败…已拒绝` |
| 分数低于阈值 | 拒绝：`声纹不符（0.42 < 0.50）` |

阈值夹在 `[0.30, 0.95]`，越界静默收敛并记日志。

### 被测试抓出的四个 bug
1. **`conflicts_block_save` 缺键崩溃**（从旧工程迁来的缺陷）
   用下标 `problems["token"]`，而调用方可能只传部分分类 → `KeyError`。
   改用 `.get()`。
2. **`tool_only` 读错了地方**
   它是**通道**属性，不是身份属性。旧代码只看身份记录 → 仅工具身份被误判为可唤醒。
   改为按 `channel_id` 查通道。
3. **`refresh_wake_table` 读内存缓存**
   身份刚被 MCP 改过时，服务仍用旧列表 → 返回「没有可唤醒的身份」。
   改为每次 `cfg_mod.reload()` + `reload_agents()`。
4. **重启后词表为空**
   启动流程没有重建词表，导致重启后所有唤醒词失效。
   改为 boot 时重建（失败只记日志，不阻断启动）。

### 尚未验证（真机项）
- **实际麦克风命中**：需要 `models/` + 麦克风 + 出声说唤醒词。
  `/api/wake/test` 验证的是**路由逻辑**，不是声学识别。
  这两件事任务卡要求分开，我不把路由测试当成「实说命中」。
- **声纹真实录入**：需要连续说 3 遍，依赖扬声器/麦克风。
- 通话中改词「下一次生效」：逻辑已具备（generation 版本号），需 W06 通话落地后验证。
| W06 · 自动通过；语音真机待测 | 新增 `xmg_audio/core/call.py`（CallManager）、`tests/test_w06_single_call.py`；改 `service/app.py`（dial/hangup/accept_reply 走 CallManager + **修进程内配置缓存**）、`tests/test_w04_platforms.py`（契约对齐） | 起服务 → 拨 A → 拨 B（拒）→ 挂 A → 拨 B → 回 A；再开 A 回传 → 挂 A 开 B → A 迟到回传 | **30 passed（W06）/ 全量 198 passed**。<br>live：拨 A `session=s-A` → 拨 B 被拒且「不会排队，也不会自动转接」→ 挂断后拨 B `session=s-B` → 再回 A `session=s-A`；A 的迟到回复在 B 通话期间被拒（`wrong_agent`），B 仍持有通话 | 本条记录 | 见下方「W06 说明」 |

## W06 说明

### 唯一准入
`CallManager.begin()` 是唯一入口，语音与 WebUI 都走它（有测试 `test_dial_webui_and_voice_share_gate`）。
拒绝时一定说明**为什么**和**下一步**，且明确告知「不排队、不转接」。

五种拒绝（各有测试）：
| 情况 | 结果 |
|---|---|
| 已有通话 | 409 + 当前通话信息 + 「不会排队」 |
| 未知身份 | 404 + 去登记 |
| 阶段不可通话 | 409 + 阶段 + 下一步 |
| 通道无会话标识 | 409 + 「让 Agent 重新登记」 |
| 快速双击 / 并发唤醒 | 第二次直接拒 |

### 归属三道校验（按顺序）
1. **call_id 是否还存在** → 已挂断的 call_id 记在 `_closed_ids`，迟到回复报 `call_closed`；
2. **agent_id 是否匹配这通电话** → `wrong_agent`；
3. **call_id 是否当前通话** → `stale_call`；
4. **turn_id 是否已接受过** → `duplicate_turn`（防双重播报）；
5. **turn_id 是否当前轮** → `stale_turn`。

实测：A 挂断后开 B，A 的迟到回复在 B 通话期间被拒，B 的通话归属不受影响。

### 挂断语义
- `hangup(call_id=...)` 带 id 时只在匹配时挂断：**旧窗口迟到的关闭信号不会挂断新通话**（有测试）。
- 立即 `_drain_audio()` 清空队列并返回丢弃块数（实测 drained=0/5 都对）。
- **不取消宿主任务**：只置 `task_running=True`，返回文案「后台任务继续；已回到待唤醒」。
- 7 种挂断原因各有中文文案（`user/voice/webui/timeout/binding_lost/window_closed/shutdown`）。

### 口播文本降级
Agent 给了 `speech_text` 就直接用；没给就 `clean_speech_text()`：
代码块 → 「（代码略）」、链接 → 去 URL 只留文字、行内代码去反引号、
去掉 Markdown 标题/列表/表格/HTML/强调符号、压缩空白、在句末截断到 240 字。

### 最关键的一个 bug：进程内配置缓存
**现象**：磁盘上身份已是「可通话」，服务仍显示「验证中」。
**根因**：`cfg_mod.get()` 返回本进程缓存的 Config。`IdentityStore().identities()` 默认用它，
于是 **MCP 工具 / CLI / 任何其他进程的文件改动，运行中的服务全都看不见**。

这个 bug 影响面很大：它会让 `xmg_register` 写入的新身份、外部提升的阶段、
用户在别处改的名字**在服务重启前都不生效**。修复方式：所有读路径改走
`cfg_mod.reload()`（`reload_agents` / `agents` / `agent_profile` / `agent_status` / `dial`）。

### 尚未验证（真机项）
- **语音唤醒触发的通话**：需要麦克风 + 唤醒词命中，属 W05/W06 联合真机项。
- 「停」打断与「挂断」的语音识别：`is_hangup` 逻辑已有测试，真机待测。
- 无关会话 C 零新增：需要真实宿主会话，属 W12 双 Agent 真机验收。
- 目标窗口关闭事件：Hermes 不提供该事件（W04 已记录）。
| W07 · 自动通过；云端 Key 待真机 | 新增 `xmg_audio/core/credentials.py`、`xmg_audio/core/voice_services.py`、`tests/test_w07_voice_services.py`；改 `config.py`（VoiceServiceCfg 对齐注册表 + 容错）、`server/routes.py`（8 个端点） | live 起服务：查协议表 → 建带真实密钥的服务 → **三处检查密钥不外泄** → 换端点看旧 Key 是否清除 → 无 Key 测试 → 非法协议 → 本地 system_say 真实合成 | **38 passed（W07）/ 全量 236 passed**。<br>密钥检查：`/api/voices`、`config.yaml`、`/api/config` 三处 grep **全部 0 命中**，只显示 `sk-…3456`；换端点后 `credential_cleared=True` 且提示「旧密钥已清除」；非法协议被拒并列出可用协议；**真实合成 112,580 字节 WAV** | 本条记录 | 见下方「W07 说明」 |

## W07 说明

### 三类分区与已实现协议
`SUPPORTED_PROTOCOLS` 是硬白名单——**没列进去的协议一律拒绝**，并列出可用项。
这就是任务卡说的「只有自定义地址输入框不能算协议已实现」。

| 类型 | 已实现协议 | 是否需 Key | 联网 |
|---|---|---|---|
| asr | `sherpa_local`（离线）、`openai_transcribe` | 前者否 / 后者是 | 后者上传音频 |
| tts | `system_say`（离线）、`edge_tts`、`mimo_http`、`openai_tts` | edge 否，其余是 | 视协议 |
| realtime | `openai_realtime`（WebSocket 最小子集） | 是 | 是 |

实测：`system_say` 的 `test` 返回「系统 say 可用」，且**真实合成出 112 KB WAV**。

### 密钥安全的四道保证
1. **存储不分层**：优先 macOS Keychain（`security` CLI），无 Keychain 环境退回
   `credentials.json`（**0600**，有测试断言权限位）。两者都不进 `config.yaml`。
2. **前端只见状态**：`/api/voices` 只返回 `credential_configured` 与 `credential_masked`（`sk-…3456`）。
3. **三处 grep 实测 0 命中**：`/api/voices`、`config.yaml`、`/api/config` 都搜不到明文密钥。
4. **递归脱敏**：`redact()` 按字段名匹配（api_key/token/secret/…）递归处理嵌套字典与列表，
   用于日志、导出、MCP 响应。

### 编辑语义（任务卡三条明确要求）
| 操作 | 行为 |
|---|---|
| 编辑时留空 Key | **保留**原密钥（`set(ref, "")` 不删除） |
| 替换 | 给新值才替换 |
| 清除 | 必须显式 `clear_secret` / `clear()` |

### 更换端点不得静默沿用旧 Key（实测）
换 `base_url` 且不给新 Key → **自动清除旧 Key**，返回
`credential_cleared=True` 和「服务地址已更换且未提供新密钥，旧密钥已清除。请重新填入。」
理由：旧 Key 是签发给旧服务商的，发到新端点等于把凭据泄露给第三方。

### 删除与引用
被身份引用时 `remove()` 返回 `blocked=True` + `referenced_by` 列表 + `next_step`，
需 `force=True` 才强制删。`clone()` 只复制非敏感参数，**不复制明文**。

### 被测试抓出的 bug
1. **单元素元组陷阱**：`"realtime": ("openai_realtime")` 少尾逗号 → 变成长度为 19 的字符串，
   导致协议白名单比较永远不匹配。加上尾逗号后修复。
2. **`from_dict` 用 name 兜底 service_id**：缺 id 的脏记录因此变成有效条目，
   脏数据会进列表。改为只认显式 `service_id`。
3. **路由落错块**：语音服务的 POST 操作被插进 GET 处理器，引用了未定义的 `body`。
   这类错误 ruff 的 `F821` 直接抓到，说明静态检查有必要。

### 尚未验证（真机项）
- **云端 ASR/TTS/实时服务的真实往返**：需要用户提供 Key 与地址。
  `/api/voices/test` 只做「可达 + 鉴权格式」探测，不消耗额度；
  「实测成功」需要用户自己填真 Key 后点测试。
- **`openai_realtime` 的实际 WebSocket 音频往返**：W08 实现，此处只登记协议。
- **TTS 试听到扬声器**：合成已验证，播放需音频设备（`/api/tts/preview` 目前返回 501）。
| W08 · 自动通过；实时音频往返待真机 | 新增 `xmg_audio/realtime/session.py`、`tests/test_w08_realtime.py`；改 `service/app.py`（start/stop realtime + 挂断释放）、`server/routes.py`（3 个端点） | live：无服务查询 → 加自答实时服务 → 再查能力；另测无通话/无服务/挂断释放 | **29 passed（W08）/ 全量 265 passed**。<br>live：无服务时 `enabled=False`；加上自答服务后 `audio_roundtrip=True` 但 **`agent_bridged=False`**，bridge_label 明确是「服务自带回答（无法转交给外部 Agent）」 | 本条记录 | 见下方「W08 说明」 |

## W08 说明

### 两种能力必须分开报告
这是本卡最容易造假的地方。任务卡原文：

> 先验证服务能否把用户话语交给绑定 Agent，并只播放该 Agent 的答复。
> 不能关闭服务自己的回答或无法转交时，仅提供独立测试，明确显示限制，
> **禁止标为 Agent 已接通**。

所以 `resolve_realtime()` 返回两个独立布尔值：

| 字段 | 含义 | 什么时候为 True |
|---|---|---|
| `audio_roundtrip` | 实时服务能收发音频 | 服务已配置且启用 |
| `agent_bridged` | 经实时服务把话交给**绑定 Agent** | **只有**协议显式声明 `agent_bridge: external_bridge` |

实测：一个普通 OpenAI 兼容 realtime 服务 → `audio_roundtrip=True` 但
`agent_bridged=False`，并给出 `bridge_label = "服务自带回答（无法转交给外部 Agent）"`
与 `next_step = "可以用它测「实时音频往返」，但请用分段路径做 Agent 通话。"`

**即使协议声明支持转交**，`probe_bridge_support()` 也会附一句
「仍需一次真实往返确认」——不凭声明就宣称接通。

### 协议与事件
基于 `aiohttp`（edge-tts 的传递依赖，无需新增安装）实现 WebSocket 客户端。
认得的事件子集写在 `SUPPORTED_REALTIME_EVENTS`（9 个），每个都带中文说明，
WebUI 可直接展示「这个服务用了哪些事件」。

### 挂断即释放
`service.hangup()` 里先 `realtime.close(reason)` 再挂断通话——
有测试 `test_hangup_releases_realtime` 断言 `close` 被调用且引用被清空。
`close()` 会置位停止信号、join 线程、停 asyncio loop。

### 防重复提交/双重播报
`create_response()` 用 `_created` 标记：
- 第一次置位并发送；
- 第二次直接返回 `duplicate=True` + 「本轮已经请求过生成，忽略重复提交」。

`cancel_response()` 清标记，让下一轮可以重新请求。

### 断线原因翻译
`_explain()` 把 6 类网络异常翻成可行动的话：
401/403 → 「密钥被拒绝」、404 → 「地址不存在」、timeout → 「连接超时」、
DNS → 「域名解析失败」、TLS → 「TLS 握手失败」、其余原样截断。
每条都有测试。

### 尚未验证（真机项）——必须如实说明
- **「实时服务音频往返」未实测**：需要用户提供真实的 realtime 服务地址与 Key。
  本环境没有可用凭据，只验证了「缺地址/缺 Key/连不上」的拒绝路径与超时行为。
- **「经实时服务完成绑定 Agent 通话」未实测**，且按当前实现**不声称支持**：
  绝大多数实时语音服务自带助手回答，无法关闭、无法转交外部 Agent。
  因此本卡交付的是「独立测试 + 明确限制」，符合任务卡对这种情况的要求。
- **下行播放与打断**：事件解析与 `response.cancel` 已实现，但真正听到声音
  需要音频设备与真实服务。
- 结论：**实时 Agent 通话未交付**，只交付了实时音频往返的接入骨架与诚实的能力报告。
| W09 · 自动通过 + 真实浏览器渲染验证 | 新增 `xmg_audio/server/static/{index.html,style.css,app.js}`（沿用旧工程 macOS token）、`tests/test_w09_webui.py`；改 `server/routes.py`（静态资源免令牌 + 令牌注入 app.js + SSE 查询参数令牌） | 起服务 → 五页端点逐个 curl；Chrome headless + **CDP 真实驱动**：读渲染后 DOM 文本、检查 JS 错误、点「添加 Agent」、刷新验证不建票 | **25 passed（W09）/ 全量 290 passed**。<br>CDP 渲染实测：`phase=待唤醒`、5 页 5 导航、`JS ERRORS: (none)`；**刷新 `ticket-box` 保持 none（不建票）**，点按钮后才出现含真实 MCP 地址的指令 | 本条记录 | 见下方「W09 说明」 |

## W09 说明

### 五个页面（全部读后台真实数据）
| 页面 | 内容 |
|---|---|
| 概览 | 服务状态、相位球、可呼叫/已登记/异常计数、当前通话与时长、挂断、监听开关、快捷拨号（只列可用） |
| 我的 Agent | 全部身份、阶段徽标、原因说明、会话/唤醒词、拨号/测试连接/停用/移除、「添加 Agent」票据、MCP 配置复制 |
| 语音模型 | ASR/TTS/实时三分段、协议下拉（只列**已实现**协议）、添加表单、测试/设默认/清密钥/删除 |
| 唤醒与声纹 | 词表（词→身份）、重建、命中测试（不拨号）、声纹开关与阈值 |
| 系统设置 | 状态、版本、端口、MCP 地址、诊断入口、重启 |

### 视觉一致性
直接沿用旧工程 `style.css` 的设计 token：`--accent/--card/--border/--seg-bg`、
`prefers-color-scheme` 浅深色、毛玻璃侧边栏、Inset Grouped 卡片、
macOS 胶囊开关（`.switch`）与分段控件（`.seg`）。加入了小屏断点与长中文名省略。

### 三个被真机验证抓出来的 bug
1. **静态资源被 401 拦截**
   `_guard` 对所有非白名单路径要求令牌，但浏览器加载 `<link>`/`<script>`
   **不会带自定义请求头** → CSS/JS 全部 401，页面必然白屏。
   修复：`/static/` 列入公开前缀。安全性不降低——页面外壳不含令牌，
   令牌只在 `app.js` 里由服务端注入。

2. **令牌没注入到 app.js**
   令牌占位符原本在 `index.html`，重构后移到了 `app.js`，但注入逻辑只处理 html。
   → 前端拿到的字面量 `__XMG_TOKEN__`，所有写操作 401。
   修复：`_static()` 对 `.js` 做同样的替换。

3. **SSE 无法带自定义头**
   `EventSource` 不能设请求头。修复：`/events` 允许查询参数 `?token=`。

4. **GET 路由被塞进 POST 块**（第 2 次犯同类错误）
   `_speaker_state` / `_voices_list` 落到了 `do_POST` 里，导致 `GET /api/speaker` 404。
   修复：移回 `do_GET`。这类错误 `F821`（未定义 `body`）能静态抓到。

### 浏览器级验证（不是只看测试通过）
用 Chrome DevTools Protocol 真实驱动：
- `Runtime.evaluate` 读渲染后 DOM 文本 → 五页数据都来自后台真实接口；
- 监听 `Runtime.exceptionThrown` / `console.error` → **零 JS 错误**；
- 点击导航切页 → `.page.on` 正确切换；
- 刷新后 `ticket-box` 仍为 `none` → **符合「刷新页面不创建新票据」**；
- 点「添加 Agent」→ 出现含真实 MCP 地址的接入指令。

### 尚未验证
- **页面截图未经肉眼确认**：本机视觉服务配置有误（`claude-cli` code 1、
  `antigravity-cli` 模型名不认识），无法读图。已用 CDP 的 DOM 文本与像素尺寸
  （240–330 KB/张，空白页不可能这么大）作替代证据。截图存于 `/tmp/w09-*.png`。
- **真机浏览器键盘操作与失败提示的视觉检查**未做。
- 声纹录入按钮未接（需要麦克风，属 W11/W12 真机项）。
| W10 · 自动通过 + 下载产物实测走通 | 新增 `skills/xmg-agent/{SKILL.md,scripts/{connect,disconnect}.sh,references/{protocol,troubleshooting,avatar}.md}`、`tests/test_w10_skill.py`；改 `server/routes.py`（`/api/skill`、`/skill.zip`） | `connect.sh --check`；带票据真实登记；重跑验幂等；`disconnect.sh` 解除；旧票重放；下载 zip 解压后再跑一遍 | **22 passed（W10）/ 全量 312 passed**。<br>真实：登记 `hermes-skill` 成功且明确说「登记成功不等于可通话」；重跑后 agents 仍为 1（幂等）；解除后 0；重放报「票据已被使用」。**下载的 zip 解压后独立跑通登记** | 本条记录 | 见下方「W10 说明」 |

## W10 说明

### 主文档 token 预算
`SKILL.md` 实测约 **915 tokens**（目标 500–1000），有测试 `test_main_doc_token_budget` 守住上限。
协议细节、错误码表、形象指南全部移到 `references/`，主文档只留链接。

### 结构
```
skills/xmg-agent/
├── SKILL.md                     # 简短；只说做什么、为什么、出错怎么办
├── scripts/
│   ├── connect.sh               # 检测 → 登记 → 报告阶段
│   └── disconnect.sh            # 解除绑定（不删宿主历史）
└── references/
    ├── protocol.md              # 按需：实现连接组件时才读
    ├── troubleshooting.md        # 按需：主文档表格没覆盖时
    └── avatar.md                 # 按需：配形象时
```

### 交给程序、不交给模型的事
- 找网关地址（读 `instance.json`）
- 健康检查（`curl /health`）
- 平台判断（只看**本进程可见**的环境变量）
- 登记调用与 JSON 拼装
- 错误码翻译与下一步

模型只做一件事：知道要问用户 `ticket` / `session_ref`。

### 不猜的三处（都有测试守）
1. **不猜平台**：环境判断不出来就要求 `--platform`，脚本里写着「不猜平台是有意为之」。
2. **不扫盘**：没有 `find /Applications`、`ls ~/.dsh` 之类。
3. **不盲执行远程脚本**：`curl` 只用于本机 HTTP，没有 `curl … | sh`。

### 形象：只有 Markdown
`references/avatar.md` 讲清 BOOTH / VRoid Hub / Live2D 示例的许可核对、
外部软件选择、接入步骤、故障处理与卸载。
有测试断言包内**没有** `.moc3` / `.model3.json` / `.vrm` / 图片资源，
也没有 `core/avatar.py` 或 `platform/mac_window.py`——形状与渲染都不在网关里。

### 被实测抓出的脚本 bug
**`$BASE（` 被 shell 吞进变量名**：变量后面紧跟全角括号时，`set -u` 报
`BASE<乱码>: unbound variable`。全角字符是多字节，某些 shell 会把首字节当成变量名的一部分。
修复：所有「变量后紧跟非 ASCII」处改用 `${VAR}`。已用正则批量修了 4 处。

### 尚未验证
- **未在真实 Agent 会话里按 SKILL.md 的引导完整跑一遍**：`connect.sh` 与下载产物
  已独立实测通过，但「Agent 读文档 → 自己决定参数 → 执行」这一步需要真实 Agent 环境。
- 模型调用次数未计量（设计上空闲为零，没有埋点统计）。
- 卸载流程只验证了 `disconnect.sh`；宿主侧 Skill 目录的删除由用户自行完成。
| W11 · 自动通过；真实音频循环已跑起来，外放/耳机真机待测 | 新增 `xmg_audio/audio/quality.py`、`xmg_audio/service/audio_loop.py`、`tests/test_w11_audio_quality.py`；改 `service/app.py`（挂音频循环 + 能力开关）、`server/routes.py`（4 个端点）、`platform/paths.py`（**models_dir 支持 XMG_MODELS_DIR**） | live：查能力 → 试开 AEC（拒）→ 开降噪 → 开监听 → **真实采集 588 帧** → 暂停（循环停、服务活）→ 恢复 | **47 passed（W11）/ 全量 359 passed**。<br>live：`echo_cancel available=False` 且开启被拒；`denoise available=True` 可开；**真实麦克风采集 588 帧无错误**；暂停后 `running=False`、`/health` 仍 200；恢复后再采集 31 帧 | 本条记录 | 见下方「W11 说明」 |

## W11 说明

### 补齐了一直缺失的音频循环
在此之前，服务只有「监听意图标志」，**没有真正打开过麦克风**（W01 记录里已标注为待补）。
W11 补上了 `service/audio_loop.py`，把前面几卡真正串成一条链：

```
采集 → 降噪/增益 → 播报静音窗 → 唤醒判定 → 声纹 → 按词路由 → 通话准入 → DialogSession
```

**实测：真实麦克风采集 588 帧，零错误。** 这不再是「标志位」。

### 能力诚实（本卡最重要的一条）
任务卡：「按真实支持情况提供降噪和回声消除，**未实现的选项明确禁用**」。

| 能力 | 真做了什么 | 可否开启 |
|---|---|---|
| 回声消除 AEC | **没做**。sounddevice 拿不到系统回声参考 | **拒绝开启**，并解释原因 |
| 降噪 | 做了（复用 `is_steady_low_energy_noise`） | 可开 |
| 自动增益 | 做了（限幅 0.98） | 可开 |
| 播报期回声抑制 | 做了（静音窗） | 自动 |

`AudioQuality.set("echo_cancel", True)` 返回 400 + 「未实现，不能开启」+ 具体原因。
UI 状态里带 `locked_reason`，可直接置灰。

### 三个被实测抓出来的 bug
1. **`AudioLoopStatus(started_at=...)` 参数不存在** —— 我自己写的类忘了加构造参数，
   监听一开就 TypeError。测试立刻暴露。
2. **降噪在块级别永远不会触发**
   `is_steady_low_energy_noise` 需要 ≥4 帧 × 20ms（1280 样本），
   而单个 512 块只有 32ms → `noise_envelope` 直接返回 `cv=1.0`（「看不出」），
   降噪等于没开。改为**滚动窗口攒够 0.1s 再判**，且窗口未满时放行（不误丢话音开头）。
3. **`models_dir()` 不认 `XMG_MODELS_DIR`**
   doctor 认这个环境变量、音频前端不认 → 「诊断说模型齐全，实际起不来」。
   `paths.models_dir()` 改为同三级优先级（配置 → 环境变量 → 仓库根），与 doctor 对齐。

### 防自唤醒 / 防重复朗读
- `PlaybackGuard`：播报中与结束后 0.6s 内 `muted()`，音频循环据此**跳过唤醒判定**；
- 但「停」不受影响——它走 `DialogSession` 的抢话识别，是另一条路（有测试断言）；
- `claim_turn()` 按 `turn_id` 去重，同一轮不念两遍，记忆上限 64 条防泄漏。

### 设备恢复策略（用户暂停优先）
`DeviceWatcher` 判定 `added/removed/changed/none`。
**`note_user_pause` 的意图优先级最高**：用户暂停了，设备回来也不自动开监听。
`should_listen = 想听 && 没暂停 && 设备在`。

### 尚未验证（真机项）
- **外放回声实测**：需要扬声器外放并真的说话，观察是否自唤醒。
  当前只有软件静音窗与 bigram 回声比对，没有 AEC。
- **耳机切换 / 拔插 / 睡眠唤醒 / 权限丢失**：`DeviceWatcher` 逻辑已测，
  真实插拔事件需要真机。
- **`_adapter_for_call()` 目前明确返回 None**：真实平台的语音回包传输层
  （Hermes 走 MCP 反向推送）尚未接通，所以唤醒后不会真的把话送进宿主。
  这一条是 W12 交付时必须写明的缺口——**当前语音链路到「拨通」为止**。
| W12 · 自动通过 + 独立安装验收通过；真机矩阵部分待测 | 新增 `docs/{install,compatibility}.md`、`README.md`、`LICENSE`；无需改代码 | 打发布包 → 隔离路径安装 → 启动 → 查健康/页面/MCP → CDP 渲染 → 停；核对包内容与 OLD 改动 | **359 passed**，ruff 通过。<br>发布包 **290 KB / 82 文件**；隔离装到 `/tmp/w12-release/inst` 后 `xmg 0.4` 可跑、doctor 四项 OK、服务起来、**CDP 渲染 5 页零 JS 错误**；OLD 改动 **0 个文件** | 本条记录 + `docs/compatibility.md` | 见下方「W12 说明」 |

## W12 说明

### 交付物

| 产物 | 位置 |
|---|---|
| 源码发布包 | `~/Desktop/XMG-Audio-0.4-release/xmg-audio-webui-0.4.tar.gz`（290 KB，82 文件） |
| 可跑安装 | `/tmp/w12-release/inst`（独立 venv，已验证） |
| 安装说明 | `docs/install.md` |
| 兼容性矩阵与测试报告 | `docs/compatibility.md` |
| 通用 Skill | `skills/xmg-agent/`（也可从 WebUI `/skill.zip` 下载） |

### 独立性验收（任务卡第一条必跑项）
| 检查 | 结果 |
|---|---|
| 隔离位置安装 | `/tmp/w12-release/inst` |
| 导入路径 | 落在隔离目录 |
| `sys.path` 含 OLD？ | **否** |
| 模型获取 | 外部 `XMG_MODELS_DIR`，**未复制进包** |
| WebUI 静态文件 | 包内自带，5 页零 JS 错误 |
| Skill 下载与卸载 | `/skill.zip` 实测下载后能跑；`disconnect.sh` 实测 |
| 旧应用与配置 | **保持原状**（OLD 改动 0 文件） |

### 包内容核对（没有不该有的东西）
- 无用户数据：无 `*.token`、`credentials.json`、`voiceprint.json`、`.env`、`instance.json`、日志
- 无模型：无 `*.onnx`、`tokens.txt`
- 无旧工程残留：无 `mac_window.py`、`avatar.py`、`*.spec`、`*.dmg`、`*.app`
- 无历史任务卡：`docs/` 只有本轮 0.4 卡 + source-map + progress + install + compatibility

### 真机矩阵（详见 `docs/compatibility.md`）
**通过**：独立性、Hermes 真接入、同平台会话隔离（逻辑层）、浏览器关闭仍可唤醒、
本地语音合成、声纹四路拒绝、Key 脱敏、授权撤销、回归与恢复。

**待真机**：DSH 真接入（缺 Key）、WorkBuddy（仅 GUI）、双 Agent A→B→A + C 零新增、
云端语音、实时语音往返、外放回声、耳机切换/拔插/睡眠唤醒。

**不支持**：Hermes 关窗即挂断（无窗口事件）、AEC（未实现）。

### 必须写明的头号缺口
**语音链路到「拨通」为止。** `_adapter_for_call()` 明确返回 `None`：
唤醒能接通通话、音频循环在跑、唤醒词能识别、声纹能拒绝，
但**不会把话真的送进宿主会话**。真实平台的回包传输层（Hermes 走 MCP 反向推送）未实现。

这不是遗漏，是刻意留白——按任务卡「P0 项有未通过或待真机时，
交付可测版本并逐项列明缺口，不能宣称全部完成」。

### 一个被自己测试抓住的纪律问题
最初我把发布包复制到源码树的 `dist/`，结果 `test_w00_skeleton.py::test_no_old_environment_or_artifacts`
立刻失败——W00 就定下「构建产物与源码分开」，我自己违反了。
**没有去改测试**，而是把发布包移出源码树到
`~/Desktop/XMG-Audio-0.4-release/`。测试保持原样继续守这条规则。

### 回退
与旧版完全隔离（数据目录 / LaunchAgent / 端口独立）。
`xmg stop` + `xmg uninstall` 即可，旧版不受影响。详见 `docs/install.md` 第六节。

---

# 收尾轮（F01–F05）

日期：2026-12-12　范围：只做 Hermes 真实接入，不新增功能、不重搭框架、不扩平台。

## 开工先复现（故障确认）

| 现象 | 复现结果 | 状态 |
|---|---|---|
| 登记后一直在「验证中」 | `verify_roundtrip` 不存在，路由返回 501 | **已修复** |
| 拨通后没有对话 | `_adapter_for_call` 固定返回 None；`pipeline` 为 None；`speak_for_agent` 恒失败 | **已修复** |
| 音频线程异常 | `service.store` **从未赋值**（`grep -c "self.store = "` = 0），但 audio_loop 用了 5 处 | **已修复** |
| 页面显示待唤醒实际没监听 | `boot()` 只重建词表不起循环；`state()` 只看意愿 | **已修复** |
| 测试全绿仍不可用 | `test_w04` 断言验证器不存在；`test_w11` 全用替身 | **已改**（保留拒绝场景 + 加正式服务成功路径） |

**额外发现的故障（任务卡未列）**
- `Voiceprint` 没有 `reset()`，而 `SpeakerGate.remove()` 调用它 → 删除会 AttributeError。已补。
- `Voiceprint._load()` **无条件**从旧版 `xmg-audio` 目录迁移声纹 → 新项目静默继承了用户 52 KB 旧声纹
  （sha256 与旧版完全相同）。这违反 F04「不得从旧版静默恢复」。改为 `auto_migrate=False` opt-in。
- 测试并发构造 `GatewayService` 触发 **PortAudio segfault**（`Fatal Python error: Segmentation fault`）。
  改为播放器惰性初始化 + 测试设 `XMG_AUDIO_OUTPUT=0`。
- `mark_verified` 之前由调用方在提升**前**刷词表 → 词表算出来是空的。改为提升后再刷。

## F01 · Hermes 实际通话

| 项 | 结果 |
|---|---|
| 通道适配器 | 新增 `xmg_audio/channels/hermes.py`，逐字沿用旧版桥协议 |
| 不沿用旧选路 | 每次提交前核对 `linked_session()` 与持久绑定，不符即拒 |
| `verify_roundtrip` | 已实现：发随机标记要求**倒序**回复，回显不算通过 |
| 正式服务 | store / pipeline / 通道 / 播报 全部补齐 |
| boot 起循环 | 已修；相位反映真实循环状态 |

**真实 Hermes 证据（脱敏）**
```
wake-ack session: local-1cd1fbf193ec8b4c29…
request  text: 这是一次接入验证。请只回复…**倒序**…: 629bd197
response text: 791db926            ← 精确倒序，证明独立生成
verify → ok: true, stage: 可通话, 17.6s
```
两轮上下文（真实模型）：
```
turn1 "记住代号 FINAL-9301，只回复收到" → 收到
turn2 "刚才的代号是什么"                → FINAL-9301   ← 上下文保持
```
发布包复验同样通过：`/skill.zip` 下载 → 登记 → `verify ok:true → 可通话` → 词表 `包测包测`。

**未通过项**：麦克风实说与扬声器听感需用户参与，未取得听感证据。

## F02 · 通用 Skill

| 修复 | 说明 |
|---|---|
| 文档说无参、脚本要三参 | `--ticket` 现在**唯一必需**；身份名自动推导；会话拿不到**只问一次** |
| 令牌领到就丢 | 存入 `grants/<身份>.json`（**0600**）由本地组件持有，支持续连 |
| 退出读 admin.token | 改为 `xmg_detach` + 身份限定授权，**管理令牌不下发** |

实测：只给 `--ticket` 完成接入；`hermes-local1cd` 退出后 `hermes-A` 不受影响；
授权文件 0600；旧票重放被拒；`connect.sh` 重跑幂等。

**未通过项**：跨进程「重启后自动续连并明确要求续权」未实测（需令牌过期等待）。

## F03 · 多 Agent 多唤醒词

**部分通过，真机双会话未通过。**

已实现并测试：唤醒词→唯一身份路由（不看全局）、A 通话中喊 B 不排队不切换、
停用后旧词失效、跨身份冲突阻止保存、词表热更新。

**阻塞（任务卡判据）**：Hermes 插件只上报**当前聚焦会话**
（`window.json.session_id` 单一值）。两个身份需要两条真实会话，
本机只有一条可被插件服务的会话。任务卡原文「若只能将请求发往前台会话，本卡未通过」——
故 **F03 记为未通过**，需宿主组件支持按会话标识定向后才能验收。
不得用同一会话的两个别名冒充。

## F04 · 用户声纹

已实现：`/api/speaker/enroll/{begin,sample,cancel}`、`verify-now`、`remove`、阈值、启停。
`Voiceprint.reset()` 已补；自动迁移已关闭。

实测（真实麦克风，无人说话）：
```
enroll/sample → {"ok":false,"error":"录音几乎全是静音，请靠近麦克风再说一次","have":0,"needed":3}
```
—— 静音被拒且**不覆盖**模板，符合 F04 第 2 条。
状态实测：`enrolled:false, model_ready:true, reason:已启用声纹，但还没有录入。请先录入再通话。`
启用但无模板时 `verify` 返回 `ok:false`（拒绝，不绕过）。

**未通过项**：真人三段录入、他人拒绝、重录生效需用户本人参与。

## F05 · 自定义语音 API

已实现：`resolve_voice_for()` / `apply_voice()`，优先级
**身份音色 → 身份引用的服务 → 全局默认服务 → `tts.active_voice`**；dial 时应用；播报用它。

实测：`hermes-A` 解析为 `system:Tingting`（source=identity），管线音色同步，
用该音色**真实合成 146,884 字节 WAV**。协议白名单仍只列已实现项。

**未通过项**：云端 ASR/TTS 与实时语音往返无凭据，未实测。

## 发布包

| 产物 | 路径 |
|---|---|
| 新包 | `~/Desktop/XMG-Audio-Final-release/xmg-audio-webui-0.4-f.tar.gz`（320 KB / 88 文件） |
| 可下载 Skill | `~/Desktop/XMG-Audio-Final-release/xmg-agent.zip`（13 KB） |
| 上一版（回退） | `…/XMG-Audio-0.4-release/xmg-audio-webui-0.4.tar.gz`（290 KB） |

隔离安装验收：导入落在 `/private/tmp/f-inst/`、`sys.path` 不含旧源码、
`xmg 0.4` 可跑、8 个端点全 200、`/skill.zip` 可下载。
包内无令牌/凭据/声纹/模型/旧工程残留。

**自动测试 387 passed，ruff 全通过。**
