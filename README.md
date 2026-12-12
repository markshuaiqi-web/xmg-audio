# XMG Audio · WebUI 版（0.4）

本机中文语音网关：唤醒、声纹、识别在本机完成；文字交给已登记的原生会话；
回复用你选的音色播报。**没有桌面窗口，管理走浏览器。**

每个 Agent 有自己的名字、专属唤醒词、音色和固定会话。全网关同时只接通一位。

## 快速开始

```sh
uv sync --python 3.11 --extra dev
xmg install          # 准备目录 + 说明麦克风授权
xmg start            # 后台启动
xmg status           # 看地址
```

完整步骤见 [docs/install.md](docs/install.md)。
模型不随包分发，必须自己放（同文档第三节）。

## 目录

| 路径 | 内容 |
|---|---|
| `xmg_audio/` | 音频、TTS、身份、通话、MCP、HTTP、WebUI 后端 |
| `xmg_audio/server/static/` | WebUI 五页（原生 CSS/JS，无构建） |
| `skills/xmg-agent/` | 通用 Agent Skill（含脚本与按需参考） |
| `tests/` | 自动测试（359 个） |
| `docs/` | 安装、兼容性矩阵、源码映射、执行记录 |

## 文档

- [安装与卸载](docs/install.md)
- [兼容性矩阵与测试报告](docs/compatibility.md)
- [源码映射（从旧工程迁入了什么、为什么）](docs/source-map.md)
- [逐卡执行记录](docs/progress.md)

## 命令

| 命令 | 作用 |
|---|---|
| `xmg install [--autostart]` | 准备目录、开/关登录自启 |
| `xmg start / stop / restart / status` | 服务生命周期 |
| `xmg serve` | 前台运行（launchd/调试） |
| `xmg doctor` | 检查 Python、模型、音频设备 |
| `xmg models list/fetch` | 模型状态与获取说明 |
| `xmg mcp-stdio` | 把 stdio 转接到本机 MCP |

## 与旧版的关系

完全隔离：数据目录 `xmg-audio-webui`、LaunchAgent `com.xmg.audio.webui`，
不读写旧版任何数据。跑本项目不会影响旧应用。

## 许可

自有代码沿用原项目许可，见 [LICENSE](LICENSE)。第三方依赖：
sherpa-onnx（Apache-2.0）、sounddevice（MIT）、edge-tts（LGPL-3.0）、
pypinyin（MIT）、ruamel.yaml（MIT）、pydantic（MIT）、platformdirs（MIT）、
psutil（BSD-3-Clause）、miniaudio（MIT）、aiohttp（Apache-2.0）。
