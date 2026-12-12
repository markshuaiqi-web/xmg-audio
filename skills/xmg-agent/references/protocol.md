# XMG 接入协议参考

只在需要自己实现连接组件、或排查协议细节时读这份。日常接入用 `scripts/connect.sh` 就够。

## 传输

- **Streamable HTTP**（推荐）：`POST <mcp_url>`，`Content-Type: application/json`。
- **stdio 转接**：客户端只支持子进程时，用 `xmg mcp-stdio` 把 stdio 转发到 HTTP。

端点地址从网关的 `instance.json` 读（字段 `mcp_port`），不要写死端口。

## JSON-RPC

标准 2.0。通知（无 `id`）返回 **202** 空体。

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call",
 "params":{"name":"xmg_register","arguments":{...}}}
```

响应里的业务结果在 `result.structuredContent`。

## 工具

| 工具 | 作用 | 需要 token |
|---|---|---|
| `xmg_capabilities` | 能力与协议版本 | 否 |
| `xmg_register` | 用票据换限定授权 | 否（凭票据） |
| `xmg_profile` | 读/改自己的资料 | 是 |
| `xmg_status` | 读自己通道状态与阶段 | 是 |
| `xmg_reply` | 回传本轮回复 | 是 |
| `xmg_speak` | 请求播报一句 | 是 |
| `xmg_detach` | 断开并撤销授权 | 是 |

**没有管理工具**：`xmg_dial`/`xmg_stop`/`xmg_config` 之类不存在，Agent 拿不到管理权限。

## 授权模型

1. 用户在 WebUI 点「添加 Agent」→ 网关签**一次性票据**（默认 600 秒）。
2. `xmg_register` 用票据换 **grant token**（有效期上限 3600 秒）。
3. token 的作用域：`profile:read` `profile:write` `status:read` `reply:write` `speak:write`。
4. **只能操作自己的 `agent_id`**；跨身份一律 `-32013`。
5. 票据只能用一次（重放 `-32002`），过期 `-32003`。

## 阶段机

```
待授权 → 待连接 → 待绑定 → 验证中 → 可通话
```

旁路终态：`仅工具 / 离线 / 停用 / 过期 / 失败`

**只有 `可通话` 才能语音唤醒。** `xmg_register` 成功不代表可通话。

## 回传规则

`xmg_reply` 必须带 `call_id` 与 `turn_id`：

| 情况 | 结果 |
|---|---|
| 当前通话 + 当前轮 | 接受 |
| 同一轮重复 | `duplicate_turn` |
| 旧 call_id | `stale_call` |
| 别的身份的通话 | `wrong_agent` |
| 挂断后 | `call_closed` |

`speech_text` 是播放的短句；不给就由网关清洗 Markdown/代码/链接。

## 错误码

| 码 | 含义 |
|---|---|
| `-32001` | 票据不存在 |
| `-32002` | 票据已用（重放） |
| `-32003` | 票据过期 |
| `-32005` | 票据与身份不符 |
| `-32010` | token 无效 |
| `-32011` | 授权过期或已撤销 |
| `-32012` | 缺作用域 |
| `-32013` | 跨身份操作 |
