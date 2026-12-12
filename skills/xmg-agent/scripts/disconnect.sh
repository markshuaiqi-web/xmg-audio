#!/bin/sh
# 解除 XMG 绑定 —— 只撤销**本身份**，不碰其它身份，也不碰宿主会话历史。
#
#   sh scripts/disconnect.sh [--agent-id 小禾]
#
# 与上一版的差别（F02 第 4 条）：
# - 不再读取 admin.token（管理令牌绝不下发给 Skill）；
# - 改用登记时保存的身份限定授权，调 `xmg_detach` 撤销自己；
# - 不传 --agent-id 时，若只有一个授权文件就用它；多个则要求明确指定。
set -eu

AGENT_ID=""
while [ $# -gt 0 ]; do
  case "$1" in
    --agent-id) AGENT_ID="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

say() { printf '%s\n' "$*"; }
fail() { printf '错误：%s\n' "$*" >&2; exit 1; }

DATA_DIR="${XMG_DATA_DIR:-$HOME/Library/Application Support/xmg-audio-webui}"
INSTANCE="$DATA_DIR/instance.json"
GRANTS="$DATA_DIR/grants"

[ -f "$INSTANCE" ] || fail "找不到网关实例记录。先运行 xmg start"
[ -d "$GRANTS" ] || fail "没有已保存的授权。这个 Skill 还没接入过。"

# 没指定身份：只有一个授权就直接用，多个就要求明确
if [ -z "$AGENT_ID" ]; then
  COUNT=$(/usr/bin/python3 -c '
import pathlib,sys
files = [p for p in pathlib.Path(sys.argv[1]).glob("*.json")]
print(len(files))
' "$GRANTS")
  if [ "$COUNT" -eq 0 ]; then fail "没有已保存的授权"; fi
  if [ "$COUNT" -gt 1 ]; then
    say "有 ${COUNT} 个授权，请用 --agent-id 指定要撤销哪一个："
    /usr/bin/python3 -c '
import pathlib,sys
for p in sorted(pathlib.Path(sys.argv[1]).glob("*.json")):
    print("  -", p.stem)
' "$GRANTS"
    fail "需要明确指定身份"
  fi
  AGENT_ID=$(/usr/bin/python3 -c '
import pathlib,sys
print(next(pathlib.Path(sys.argv[1]).glob("*.json")).stem)
' "$GRANTS")
fi

GRANT_FILE="$GRANTS/${AGENT_ID}.json"
[ -f "$GRANT_FILE" ] || fail "找不到 ${AGENT_ID} 的授权记录（可能已撤销）"

PORT=$(/usr/bin/python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("port",""))' "$INSTANCE")
MCP_PORT=$(/usr/bin/python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("mcp_port",""))' "$INSTANCE")
MCP="http://127.0.0.1:${MCP_PORT}/mcp"

say "要解除：${AGENT_ID}"

REQ=$(/usr/bin/python3 - "$GRANT_FILE" <<'PY'
import json, sys
g = json.load(open(sys.argv[1]))
print(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "xmg_detach",
                             "arguments": {"token": g.get("token", "")}}}, ensure_ascii=False))
PY
)

RESP=$(curl -sS --max-time 20 -X POST "$MCP" -H 'Content-Type: application/json' -d "$REQ" 2>&1) \
  || fail "请求失败：${RESP}"

/usr/bin/python3 - "$RESP" "$GRANT_FILE" <<'PY'
import json, pathlib, sys
resp_raw, grant_file = sys.argv[1], sys.argv[2]
try:
    d = json.loads(resp_raw)
except ValueError:
    print("错误：网关返回的不是 JSON"); raise SystemExit(1)
if "error" in d:
    print(f"解除失败：{d['error'].get('message')}")
    print("下一步：让用户重新点「添加 Agent」拿新票据，或到 WebUI 手动移除")
    raise SystemExit(1)
sc = d.get("result", {}).get("structuredContent") or {}
if sc.get("error"):
    print(f"解除失败：{sc['error']}"); raise SystemExit(1)
pathlib.Path(grant_file).unlink(missing_ok=True)
print(f"已解除：{sc.get('agent_id')}")
print("本地授权记录已删除。宿主里的会话与历史**未改动**。")
PY