#!/bin/sh
# XMG Agent 接入 —— 一份能直接跑的入口。
#
#   sh scripts/connect.sh --ticket <票> [--name 小禾] [--wake-word 小禾小禾] [--voice system:Tingting]
#
# 只有 --ticket 是必需的：它来自 WebUI「添加 Agent」给的指令。
# 平台与当前会话优先从**宿主环境变量**自动判断；判断不出来**只问一次**。
#
# 与上一版的差别（F02）：
# - 文档说无参可跑、脚本却强制三参 —— 已对齐，票据之外都能自动推导；
# - 原先领到令牌就丢掉 —— 现在由本地组件存到 0600 文件，支持续连；
# - 原先退出读 admin.token（管理令牌）—— 现在只用身份限定授权，管理令牌绝不下发。
set -eu

TICKET=""
AGENT_ID=""
PLATFORM=""
SESSION_REF=""
NAME=""
WAKE=""
VOICE=""
CHECK_ONLY=0

while [ $# -gt 0 ]; do
  case "$1" in
    --ticket) TICKET="${2:-}"; shift 2 ;;
    --agent-id) AGENT_ID="${2:-}"; shift 2 ;;
    --platform) PLATFORM="${2:-}"; shift 2 ;;
    --session-ref) SESSION_REF="${2:-}"; shift 2 ;;
    --name) NAME="${2:-}"; shift 2 ;;
    --wake-word) WAKE="${2:-}"; shift 2 ;;
    --voice) VOICE="${2:-}"; shift 2 ;;
    --check) CHECK_ONLY=1; shift ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

say() { printf '%s\n' "$*"; }
fail() { printf '错误：%s\n' "$*" >&2; exit 1; }

DATA_DIR="${XMG_DATA_DIR:-$HOME/Library/Application Support/xmg-audio-webui}"
INSTANCE="$DATA_DIR/instance.json"

# ---------------------------------------------------------------- 1. 找网关
[ -f "$INSTANCE" ] || fail "找不到网关实例记录。先在终端运行：xmg start"

read_field() {
  /usr/bin/python3 -c '
import json,sys
try: print(json.load(open(sys.argv[1])).get(sys.argv[2],""))
except Exception: print("")
' "$INSTANCE" "$1"
}

PORT="$(read_field port)"
MCP_PORT="$(read_field mcp_port)"
VERSION="$(read_field version)"
[ -n "$PORT" ] || fail "实例记录里没有端口，服务可能没正常启动"
[ -n "$MCP_PORT" ] || fail "网关没启用 MCP。检查配置里 mcp.enabled"

BASE="http://127.0.0.1:$PORT"
MCP="http://127.0.0.1:$MCP_PORT/mcp"
say "网关：${BASE}（v${VERSION}）"

curl -fsS --max-time 5 "${BASE}/health" >/dev/null 2>&1 \
  || fail "网关健康检查失败。运行 xmg status 看看服务是否在跑"
say "健康检查：通过"

# ---------------------------------------------------------------- 2. 判平台
detect_platform() {
  if [ -n "${HERMES_HOME:-}" ] || [ -n "${HERMES_SESSION_ID:-}" ]; then echo "hermes"; return; fi
  if [ -n "${DSH_PROFILE:-}" ] || [ -n "${DSH_HOME:-}" ]; then echo "dsh_next"; return; fi
  echo ""
}

if [ -z "$PLATFORM" ]; then
  PLATFORM="$(detect_platform)"
  [ -n "$PLATFORM" ] || { say ""; say "无法从环境判断平台。本轮只支持 hermes。"; }
  [ -n "$PLATFORM" ] || [ "$CHECK_ONLY" -eq 1 ] || fail "缺少 --platform（不猜平台是有意为之）"
fi
[ -n "$PLATFORM" ] && say "平台：${PLATFORM}"

# ---------------------------------------------------------------- 3. 当前会话
# 优先宿主环境变量；没有就**只问一次**，问不到才失败。
detect_session() {
  if [ "$PLATFORM" = "hermes" ] && [ -n "${HERMES_SESSION_ID:-}" ]; then
    printf '%s' "$HERMES_SESSION_ID"; return
  fi
  printf ''
}

if [ -z "$SESSION_REF" ]; then
  SESSION_REF="$(detect_session)"
fi

if [ -z "$SESSION_REF" ] && [ "$CHECK_ONLY" -eq 0 ]; then
  say ""
  say "需要你确认一次：这条接入要绑哪个原生会话？"
  say "  从宿主上下文拿不到会话标识。请粘贴当前会话 id，"
  say "  或在 Hermes 里打开目标对话后，用 --session-ref 指定。"
  printf '会话标识: '
  read -r SESSION_REF || SESSION_REF=""
  [ -n "$SESSION_REF" ] || fail "没有会话标识就不能绑定（项目路径不足以区分会话）"
fi

if [ "$CHECK_ONLY" -eq 1 ]; then
  say ""
  say "检测完成。要真正接入，带 --ticket 再跑一次。"
  exit 0
fi

# ---------------------------------------------------------------- 4. 登记
[ -n "$TICKET" ] || fail "缺少 --ticket。让用户在 WebUI 点「添加 Agent」复制接入指令"

# 没给名字/身份就自动推导：平台 + 会话前 8 位，稳定且不冲突
if [ -z "$AGENT_ID" ]; then
  SHORT="$(printf '%s' "$SESSION_REF" | tr -cd 'A-Za-z0-9' | cut -c1-8)"
  AGENT_ID="${PLATFORM}-${SHORT}"
  say "身份：${AGENT_ID}（自动推导）"
fi
[ -n "$NAME" ] || NAME="$AGENT_ID"
[ -n "$WAKE" ] || { say ""; say "提醒：没给 --wake-word，这个身份只能用 WebUI 拨号，不能语音唤醒。"; }

REQ=$(/usr/bin/python3 - "$TICKET" "$AGENT_ID" "$PLATFORM" "$SESSION_REF" "$NAME" "$WAKE" "$VOICE" <<'PY'
import json, sys
ticket, agent_id, platform, session_ref, name, wake, voice = sys.argv[1:8]
args = {"ticket": ticket, "agent_id": agent_id, "platform": platform,
        "session_ref": session_ref, "name": name}
if wake: args["wake_words"] = [wake]
if voice: args["voice_id"] = voice
print(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "xmg_register", "arguments": args}},
                 ensure_ascii=False))
PY
)

RESP=$(curl -fsS --max-time 20 -X POST "$MCP" -H 'Content-Type: application/json' -d "$REQ" 2>&1) \
  || fail "调用 xmg_register 失败：${RESP}"

# 解析并把授权 token 存进本地组件（0600），不打印
/usr/bin/python3 - "$RESP" "$DATA_DIR" "$AGENT_ID" <<'PY'
import json, os, pathlib, sys

resp_raw, data_dir, agent_id = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    d = json.loads(resp_raw)
except ValueError:
    print("错误：网关返回的不是 JSON"); raise SystemExit(1)

if "error" in d:
    print(f"登记失败：{d['error'].get('message')}")
    print("下一步：让用户重新点「添加 Agent」拿新票据")
    raise SystemExit(1)

sc = d.get("result", {}).get("structuredContent") or {}
if sc.get("error"):
    print(f"登记失败：{sc['error']}"); raise SystemExit(1)

token = sc.get("token") or ""
if token:
    grants = pathlib.Path(data_dir) / "grants"
    grants.mkdir(parents=True, exist_ok=True)
    target = grants / f"{agent_id}.json"
    payload = json.dumps({
        "agent_id": sc.get("agent_id", agent_id),
        "channel_id": sc.get("channel_id", ""),
        "token": token,
        "expires_at": sc.get("expires_at"),
    }, ensure_ascii=False)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)
    os.chmod(target, 0o600)
    print(f"授权：已保存到 {target}（0600，仅本身份可用）")
else:
    print("授权：网关没有返回 token（可能已续连）")

print(f"已登记：{sc.get('agent_id', agent_id)}")
print("阶段：待验证")
print("")
print("下一步：让用户在 WebUI「我的 Agent」点「测试连接」。")
print("通过后才变成「可通话」，才能语音唤醒。")
print("注意：登记成功不等于可通话。")
PY

say ""
say "管理令牌未下发；退出请用 scripts/disconnect.sh --agent-id <id>"