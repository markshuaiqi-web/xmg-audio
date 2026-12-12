---
name: xmg-agent
description: 把当前项目接入本机 XMG 语音网关，让用户用专属唤醒词和你的名字跟你语音对话。Use when the user asks to connect XMG, enable voice for this project, or set a wake word for this session.
---

# XMG Agent 接入

把**这个项目当前的原生会话**接进本机语音网关。接入后用户喊专属词就能直接跟你说话，
完整回复留在原会话，只有一句 `speech_text` 被朗读。

```sh
sh scripts/connect.sh --ticket <票据> [--name 小禾] [--wake-word 小禾小禾] [--voice system:Tingting]
```

**只有 `--ticket` 是必需的**。平台与当前会话优先从宿主环境变量自动判断；
判断不出来时脚本会**只问你一次**。身份名、唤醒词可以自动推导。
失败会打印阶段与下一步。重复执行幂等（不会重复建档）。

## 动手前先说明

1. **只写**网关配置与凭据库，不改本项目文件。
2. 只登记**一个**身份，绑当前会话；不扫其他平台目录。
3. 回退用 `disconnect.sh`；移除绑定**不删**会话与历史。

## 需要的信息

`ticket` **必需**（用户在 WebUI 点「添加 Agent」得到，一次性 10 分钟）。
`name` / `wake-word` / `voice` 可选；不给就自动推导，或继承全局音色。
`agent_id` / `platform` / `session_ref` 脚本自动推导，推导不出会问一次。

`session_ref` 不能靠项目路径猜——同一项目有多条会话，猜错会把语音发进别的聊天。

## 调用顺序

1. `xmg_capabilities` — 确认在线与协议版本
2. `xmg_register`（带 ticket）— 换回**限定授权 token**，只能操作你自己，无管理权限
3. `xmg_status` — 看阶段；停在 `验证中` 说明还差一次真实往返
4. `xmg_profile` — 可选，改名字/唤醒词/音色

脚本会把授权 token 存到 `~/Library/Application Support/xmg-audio-webui/grants/<身份>.json`（**0600**），
由本地组件持有，支持续连。**管理令牌与语音密钥都不会下发给你。**

## 必须说对

- **登记成功 ≠ 可通话**。只有真实往返验证通过才变 `可通话`。
- **Hermes 没有窗口事件**：用语音/WebUI 挂断或超时，别承诺「关窗即挂断」。
- 仅工具身份不可语音唤醒。

## 出错照 next_step 做

错误响应带 `reason` 和 `next_step`，照做，不要猜。

| 现象 | 下一步 |
|---|---|
| 票据已被使用 / 已过期 | 让用户重新点「添加 Agent」 |
| 授权过期 | 重跑 `connect.sh` 拿新票据续连 |
| 不能操作其他身份的通道 | 用你自己的 token |
| 卡在 `待绑定` | 没给 `session_ref`，从运行上下文取真标识重试 |
| 卡在 `待连接` | 让用户确认 `xmg status` 在运行 |

## 空闲不要轮询

**常态空闲模型调用为零。** 网关自己管心跳与重连。只在用户主动要求或收到网关事件时调用工具。

## 按需参考（不要通读）

| 文件 | 什么时候 |
|---|---|
| [`references/protocol.md`](references/protocol.md) | 自己实现连接组件、排查协议 |
| [`references/troubleshooting.md`](references/troubleshooting.md) | 上表没覆盖的错误 |
| [`references/avatar.md`](references/avatar.md) | 用户想配虚拟形象 |

网关源码不需要读。