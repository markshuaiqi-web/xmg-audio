# XMG Audio · WebUI 版 — 安装与卸载

适用于 macOS Apple Silicon（首验环境）。只装本机后台服务与 WebUI，不装桌面窗口。

## 一、需要什么

| 项 | 要求 | 检查命令 |
|---|---|---|
| Python | **3.11**（3.12 不行） | `python3.11 --version` |
| uv | 任意较新版本 | `uv --version` |
| 模型 | 约 260 MB，**不随包分发** | 见第三节 |
| 麦克风 | 系统权限 | 首次监听会弹窗 |

不需要 Xcode、不需要 Node.js、不需要任何云端 Key 才能跑本地路径。

## 二、安装

```sh
tar xzf xmg-audio-webui-0.4.tar.gz
cd XMG-Audio-WebUI
uv sync --python 3.11 --extra dev
xmg install                 # 准备数据目录 + 说明麦克风授权
xmg start                   # 后台启动
xmg status                  # 看地址与实例
```

打开 `xmg status` 给出的地址（默认 `http://127.0.0.1:8765/`）。

开启登录自启：`xmg install --autostart`

### 麦克风授权

首次点「开始监听」会弹窗。**误点拒绝后**：
系统设置 → 隐私与安全性 → 麦克风 → 勾选终端（或本服务）→ 重启服务。
重新登录后授权一般保留；失效则重复这一步。

## 三、模型（必须自己放）

模型是几百 MB 的权重，不进源码包。任选一种：

**A. 用现成的**（已有其他 XMG 安装）：

```sh
export XMG_MODELS_DIR="$HOME/path/to/models"
```

**B. 自己下**：

```sh
mkdir -p ~/xmg-models && cd ~/xmg-models
# 唤醒词（KWS）
curl -fLO https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01.tar.bz2
tar xjf sherpa-onnx-kws-*.tar.bz2
# 识别（Paraformer）
curl -fLO https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-paraformer-zh-small-2024-03-09.tar.bz2
tar xjf sherpa-onnx-paraformer-*.tar.bz2
# VAD 与声纹（单文件）
curl -fLo silero_vad.onnx https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx
```

声纹模型（`speaker.onnx`）来源不固定，缺了就只有「无声纹」模式，不影响基本通话。

放好后验证：

```sh
XMG_MODELS_DIR=~/xmg-models xmg doctor
```

四项都 `OK` 才算齐。**`xmg doctor` 与音频前端用同一套路径解析**（配置 → `XMG_MODELS_DIR` → 仓库 `models/`），不会出现「诊断说齐了、实际起不来」。

## 四、接 Agent

1. 打开 WebUI →「我的 Agent」→「添加 Agent」→ 生成一次性接入指令。
2. 把指令交给目标项目里的 Agent（它会读 Skill 并执行）。
3. 回到 WebUI 点「测试连接」。**状态变成「可通话」才能语音唤醒。**
4. 想用 Skill 自动化：WebUI 下载 `xmg-agent.zip`，解压到 Agent 的 Skill 目录。

**登记成功 ≠ 可通话。** 只有真实往返验证通过才升级为「可通话」。

## 五、卸载

```sh
xmg stop
xmg uninstall          # 移除自启项
```

数据目录**不会自动删**（默认 `~/Library/Application Support/xmg-audio-webui/`）。
确认不再需要后手动删除。

**移除绑定不删宿主历史**——网关只在自己的配置里记关联。

## 六、回退到旧版

本项目与旧版（0.2 / 0.3）**完全隔离**：

| 项 | 本项目 | 旧版 |
|---|---|---|
| 数据目录 | `xmg-audio-webui` | `xmg-audio` / `XMG-Audio Desktop` |
| LaunchAgent | `com.xmg.audio.webui` | `com.xmg.audio` |
| 端口 | 8765（占用则自动换） | 8765 |

所以**跑本项目不会动旧应用**。要回退：停掉本项目、恢复旧版源码快照即可。

## 七、常见问题

| 现象 | 原因 | 做法 |
|---|---|---|
| `xmg start` 报「已有实例在运行」 | 后台还在跑 | `xmg status` 看地址，或 `xmg stop` |
| 端口被占 | 别的程序在用 | 自动换端口；真实地址看 `xmg status` |
| `xmg doctor` 说缺模型 | 没放模型 | 见第三节 |
| 唤醒没反应 | 身份不是「可通话」/ 没设唤醒词 / 声纹没录入 | 见 `skills/xmg-agent/references/troubleshooting.md` |
| 页面 401 | 令牌没注入 | 刷新页面；仍不行看 `~/Library/Logs/xmg-audio-webui/service.log` |
| 外放时自己唤醒自己 | 没有 AEC | 用耳机；或依赖播报静音窗 |