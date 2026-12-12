"""配置系统：`config.yaml` + `.env`。

设计要点（为什么这样做）：
- 用 pydantic v2 校验公共字段，`agent.profiles.*` / `tts.providers.*` 允许额外字段，
  因为各适配器/Provider 的参数由它们自己解释，配置层不该抢着校验。
- `${VAR}` 插值缺失时降级为空字符串而不是抛异常：没配 Key 属于常见状态，
  应由 Provider 的 `available()` 报“不可用”，而不是让整个网关起不来。
- 写回 YAML 走 ruamel 往返模式，保住用户手写的注释与键顺序，Web UI 改一项不会把文件洗一遍。
"""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import tempfile
import threading
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from typing import Any, Literal

import platformdirs
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, model_validator
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from .interfaces import split_voice_id

_log = logging.getLogger("xmg.config")

__all__ = [
    "Config",
    "ConfigError",
    "delete_partial",
    "get",
    "load",
    "migrate_legacy",
    "redacted",
    "reload",
    "reset",
    "save_partial",
    "set_secret",
    "subscribe",
]

# ${VAR}：只认标准环境变量名，避免把 shell 的花括号语法误吞
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
# 键名命中即视为敏感值（redacted 用）
_SECRET_KEY_RE = re.compile(r"(key|token|secret|password)", re.IGNORECASE)
_SECRET_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# legacy tts.json 里 MiMo 音色存的是裸中文名
_LEGACY_MIMO_VOICES = ("冰糖", "茉莉", "苏打", "白桦")


class ConfigError(ValueError):
    """配置错误。message 为中文，并尽量带上 YAML 路径。"""

    def __init__(self, message: str, details: list[str] | None = None):
        super().__init__(message)
        self.details = details or []


# ---------------------------------------------------------------- 路径与环境


def _user_config_dir() -> Path:
    """每次现算：测试可 monkeypatch，也跟随平台目录约定（macOS 为 Application Support）。

    **必须用 `paths.APP_NAME`**（`xmg-audio-webui`）。早先这里硬编码了旧名
    `xmg-audio`，后果是新应用读写**旧应用的配置目录**：
    - 读：真实运行时读到旧配置，界面上看不到自己的身份；
    - 写：`save_partial` 会改到旧应用的配置文件，违反「旧版只读」。
    这个 bug 在所有测试里都被 `XMG_CONFIG` 掩盖了，只有按普通用户方式启动才暴露。
    """
    if root := os.environ.get("XMG_DESKTOP_HOME"):
        return Path(root)
    from .platform.paths import APP_NAME

    return Path(platformdirs.user_config_dir(APP_NAME, appauthor=False))


def _example_path() -> Path:
    """仓库自带的配置样例；用户目录还没有配置时以它为初始值。"""
    return Path(__file__).resolve().parent.parent / "config.example.yaml"


def _resolve_path(path: str | os.PathLike[str] | None) -> Path:
    """按 参数 → XMG_CONFIG → 用户目录 → 复制样例 的顺序定位配置文件。"""
    if path:
        # 统一成绝对路径：source 用于判断“是否还是仓库样例”，相对路径会让比较失效
        return Path(path).expanduser().resolve()
    env_path = os.environ.get("XMG_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve()
    user_file = _user_config_dir() / "config.yaml"
    if user_file.exists():
        return user_file
    example = _example_path()
    if not example.exists():
        raise ConfigError(f"找不到配置文件，仓库里也没有样例：{example}（YAML 路径 <root>）")
    try:
        user_file.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(user_file, example.read_text(encoding="utf-8"), mode=0o600)
        _log.info("首次启动，已把配置样例复制到 %s", user_file)
        return user_file
    except OSError as exc:
        # 目录不可写（沙箱/权限）时退化为只读样例，至少能跑起来
        _log.warning("无法创建 %s（%s），本次直接读仓库样例", user_file, exc)
        return example


# ---------------------------------------------------------------- 读取与归一化


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = YAML(typ="safe").load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"配置文件不存在：{path}（YAML 路径 <root>）") from exc
    except OSError as exc:
        raise ConfigError(f"配置文件读不出来：{path}（{exc}）") from exc
    except Exception as exc:  # ruamel 的解析异常类型不稳定，统一包一层
        raise ConfigError(f"配置文件不是合法的 YAML：{path}（{exc}）") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件顶层必须是映射：{path}（YAML 路径 <root>）")
    return data


def _load_dotenv(path: Path) -> dict[str, str]:
    """读 KEY=VALUE 形式的 .env；不引入第三方解析器，格式够用即可。"""
    env: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return env
    for lineno, line in enumerate(lines, 1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if text.startswith("export "):
            text = text[len("export ") :].lstrip()
        name, sep, value = text.partition("=")
        name = name.strip()
        if not sep or not name:
            _log.warning(".env 第 %d 行格式不对，已跳过：%s", lineno, line)
            continue
        env[name] = _unquote_env(value.strip())
    return env


def _unquote_env(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
        if value[0] == '"':
            return inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner
    return value


def _interpolate(
    data: Any,
    dotenv: dict[str, str],
    missing: set[str],
    path: str = "",
) -> Any:
    """递归替换 `${VAR}`：环境变量优先，其次 .env，缺失记 warning 并按空串处理。"""
    if isinstance(data, dict):
        return {k: _interpolate(v, dotenv, missing, f"{path}.{k}" if path else str(k)) for k, v in data.items()}
    if isinstance(data, list):
        return [_interpolate(v, dotenv, missing, f"{path}[{i}]") for i, v in enumerate(data)]
    if not isinstance(data, str):
        return data

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in os.environ:
            return os.environ[name]
        if name in dotenv:
            return dotenv[name]
        if name not in missing:  # 同一个变量只提醒一次，别刷屏
            missing.add(name)
            _log.warning("配置插值缺少变量 %s（YAML 路径 %s），已按空字符串处理", name, path or "<root>")
        return ""

    return _ENV_RE.sub(replace, data)


def _expand_paths(data: Any) -> Any:
    """`~` 开头的字符串一律展开成绝对路径；适配器的 cwd/bridge_dir 等都靠这条规则。"""
    if isinstance(data, dict):
        return {k: _expand_paths(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_expand_paths(v) for v in data]
    if isinstance(data, str) and data.startswith("~"):
        return os.path.abspath(os.path.expanduser(data))
    return data


# ---------------------------------------------------------------- 默认值
# 只保留「成块的集合」默认值：标量默认值直接写在字段上，避免同一个数字维护两份。
# 与 config.example.yaml 的一致性由 tests/test_config.py 的对齐测试兜底；
# 不能运行时读样例，因为安装成包后仓库文件不一定在，配置层要能独立工作。
_DEFAULT_PROVIDERS: dict[str, Any] = {
    "mimo": {
        "type": "mimo",
        "legacy_hermes_env": False,
        # 0.4：密钥不进配置，只留凭据引用（见 VoiceServiceCfg.credential_ref）
        "base_url": "https://api.xiaomimimo.com/v1",
        "model": "mimo-v2.5-tts",
        "stream": True,
        "style_prompt": "语速自然，像在屋里说话，不要播音腔。",
        "timeout_sec": 25,
        "credential_ref": "xmg:tts:mimo",
    },
    "edge": {"type": "edge"},
    "system": {"type": "system"},
}

_DEFAULT_VOICES: list[dict[str, str]] = [
    {"id": "mimo:冰糖", "label": "冰糖·MiMo"},
    {"id": "mimo:茉莉", "label": "茉莉·MiMo"},
    {"id": "mimo:苏打", "label": "苏打·MiMo"},
    {"id": "mimo:白桦", "label": "白桦·MiMo"},
    {"id": "edge:zh-CN-XiaoxiaoNeural", "label": "晓晓·暖女"},
    {"id": "edge:zh-CN-YunxiNeural", "label": "云希·阳光男"},
    {"id": "edge:zh-CN-YunyangNeural", "label": "云扬·播报男"},
    {"id": "system:Tingting", "label": "婷婷·系统"},
]

_DEFAULT_FALLBACK = ["edge:zh-CN-YunxiNeural", "system:Tingting"]

# 集合里的 `~` 也要展开，否则 Config() 与 load() 的结果不一致
_DEFAULT_PROVIDERS = _expand_paths(_DEFAULT_PROVIDERS)
_DEFAULT_VOICES = _expand_paths(_DEFAULT_VOICES)

_MODEL_CONFIG = ConfigDict(extra="allow", validate_default=True)


# ---------------------------------------------------------------- schema


class PersonaCfg(BaseModel):
    model_config = _MODEL_CONFIG
    name: str = "马维斯"
    greeting: str = "我在"
    goodbye: str = "好，退下了"
    idle_goodbye: str = "先挂了，叫我再说。"


class AudioCfg(BaseModel):
    model_config = _MODEL_CONFIG
    input_device: str | int | None = None  # null = 系统默认
    output_device: str | int | None = None


class VoiceprintCfg(BaseModel):
    model_config = _MODEL_CONFIG
    enabled: bool = True
    threshold: float = 0.50


class WakeCfg(BaseModel):
    model_config = _MODEL_CONFIG
    keywords: list[str] = Field(default_factory=lambda: ["马维斯马维斯"])
    threshold: float = 0.35
    voiceprint: VoiceprintCfg = Field(default_factory=VoiceprintCfg)


class AsrCfg(BaseModel):
    model_config = _MODEL_CONFIG
    provider: str = "sherpa_paraformer"


class DialogCfg(BaseModel):
    model_config = _MODEL_CONFIG
    idle_hangup_sec: float = 25
    speech_limit: int = 180
    overflow_hint: str = "完整回复在 {agent}。"
    stop_phrases: list[str] = Field(
        default_factory=lambda: ["停", "停下", "停止", "停一下", "别说了", "不要说了", "闭嘴", "打住", "安静"]
    )
    exit_phrases: list[str] = Field(
        default_factory=lambda: ["退出", "结束", "再见", "退下", "关掉", "关闭", "结束对话", "先这样"]
    )
    exit_keys: list[str] = Field(
        default_factory=lambda: ["退下", "退出", "再见", "拜拜", "关掉", "关闭对话", "结束对话", "退了吧", "退了"]
    )
    # W06：语音「挂断电话」。与「停」区分——停只打断播报，挂断结束这通电话。
    hangup_phrases: list[str] = Field(
        default_factory=lambda: ["挂断", "挂断电话", "挂电话", "我先挂了", "结束通话"]
    )


class ProviderCfg(BaseModel):
    """语音服务条目：只有 type 是硬约束，其余透传给 provider。"""

    model_config = _MODEL_CONFIG
    type: str = Field(min_length=1)
    label: str = ""


class VoiceCfg(BaseModel):
    model_config = _MODEL_CONFIG
    id: str
    label: str = ""


class VoiceServiceCfg(BaseModel):
    """W07：语音服务条目（ASR / TTS / Realtime 三类共用形状）。

    凭据**不写在这里**：只留 `credential_ref` 指向系统凭据库或受限本地存储。
    用 `extra="allow"` 是为了让注册表能自由扩展字段而不必每次改 schema。
    """

    model_config = _MODEL_CONFIG
    service_id: str = ""
    name: str = ""
    kind: Literal["asr", "tts", "realtime"] = "tts"
    # 协议标识。空表示尚未选择协议（注册表会拒绝这类条目）。
    protocol: str = ""
    base_url: str = ""
    model: str = ""
    voice: str = ""
    sample_rate: int = 0
    streaming: bool = False
    enabled: bool = True
    default: bool = False
    # 凭据引用名；密钥实体在凭据库里，不进配置、不进导出
    credential_ref: str = ""
    fallback: list[str] = Field(default_factory=list)
    options: dict[str, Any] = Field(default_factory=dict)
    created_at: float = 0.0


class AsrServiceCfg(VoiceServiceCfg):
    kind: Literal["asr"] = "asr"


class TtsServiceCfg(VoiceServiceCfg):
    kind: Literal["tts"] = "tts"


class RealtimeServiceCfg(VoiceServiceCfg):
    kind: Literal["realtime"] = "realtime"


class VoiceServicesCfg(BaseModel):
    """三类语音服务分区管理（W07/W08）。

    用 `Any` 而不是具体模型：单条坏记录由 `core/voice_services.py` 跳过并记日志，
    不能让一条脏数据把整份配置卡死。
    """

    model_config = _MODEL_CONFIG
    asr: list[Any] = Field(default_factory=list)
    tts: list[Any] = Field(default_factory=list)
    realtime: list[Any] = Field(default_factory=list)


class ChannelCfg(BaseModel):
    """固定通道：一个身份固定一个目标（W03）。

    与 0.3 的区别：不再有「全局 active」和「profile 复用」。
    每个通道自带平台、项目、原生会话标识与能力声明。
    """

    model_config = _MODEL_CONFIG
    channel_id: str = Field(default="", max_length=64)
    platform: str = ""  # hermes / dsh_next / workbuddy
    project: str = ""  # 工作区或项目标识
    session_ref: str = ""  # 宿主原生会话标识（脱敏展示）
    bridge: str = ""  # 桥目录或连接名（由 Skill 组件填写）
    capabilities: list[str] = Field(default_factory=list)
    # 仅工具：只能被动调用，不能语音唤醒
    tool_only: bool = False


class AgentIdentityCfg(BaseModel):
    """已登记身份（W03）。"""

    model_config = _MODEL_CONFIG
    agent_id: str = Field(min_length=1, max_length=64)
    name: str = ""
    platform: str = ""
    channel_id: str = ""
    # 配对进度：见 core/identity.py 的 STAGES
    stage: str = "待授权"
    wake_words: list[str] = Field(default_factory=list)
    voice_id: str = ""
    voice_service: str = ""
    enabled: bool = True
    # 最近心跳与失败原因（由服务写入，用户不可编辑）
    last_seen: float = 0.0
    note: str = ""


class AgentCfg(BaseModel):
    model_config = _MODEL_CONFIG

    # 用 Any 而不是具体模型：单条坏记录由 core/identity.py 跳过并记日志，
    # 不能让一条脏数据把整份配置卡死（用户就再也打不开 WebUI 了）。
    identities: list[Any] = Field(default_factory=list)
    channels: list[Any] = Field(default_factory=list)


class McpCfg(BaseModel):
    """本机 MCP Server（W02）。"""

    model_config = _MODEL_CONFIG
    enabled: bool = True
    # Streamable HTTP 绑定；stdio 由 CLI 转接
    host: str = "127.0.0.1"
    port: int = Field(default=0, ge=0, le=65535)
    path: str = "/mcp"
    # 一次性接入凭证有效期（秒）
    ticket_ttl: int = Field(default=600, ge=30, le=86400)


class ServerCfg(BaseModel):
    """旧的 HTTP 面板地址。0.4 起由 service/mcp 分别管理，保留字段兼容旧样例。"""

    model_config = _MODEL_CONFIG
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=0, le=65535)


class ServiceCfg(BaseModel):
    """后台服务生命周期（W01）。"""

    model_config = _MODEL_CONFIG
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=0, le=65535)
    autostart: bool = False
    listen_on_start: bool = True


class SecurityCfg(BaseModel):
    model_config = _MODEL_CONFIG
    # 管理接口允许的来源（Host/Origin 校验）
    allowed_hosts: list[str] = Field(default_factory=lambda: ["127.0.0.1", "localhost", "[::1]"])
    # 写操作要求自定义头 + 令牌
    require_token: bool = True


class TtsCfg(BaseModel):
    model_config = _MODEL_CONFIG
    active_voice: str = "mimo:冰糖"
    fallback: list[str] = Field(default_factory=lambda: list(_DEFAULT_FALLBACK))
    providers: dict[str, ProviderCfg] = Field(
        default_factory=lambda: _copy_default(_DEFAULT_PROVIDERS)
    )
    voices: list[VoiceCfg] = Field(default_factory=lambda: _copy_default(_DEFAULT_VOICES))


def _copy_default(value: Any) -> Any:
    """默认值深拷贝，避免多个 Config 实例共享同一个可变对象。"""
    if isinstance(value, dict):
        return {k: _copy_default(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_copy_default(v) for v in value]
    return value


class Config(BaseModel):
    model_config = _MODEL_CONFIG

    persona: PersonaCfg = Field(default_factory=PersonaCfg)
    audio: AudioCfg = Field(default_factory=AudioCfg)
    wake: WakeCfg = Field(default_factory=WakeCfg)
    asr: AsrCfg = Field(default_factory=AsrCfg)
    dialog: DialogCfg = Field(default_factory=DialogCfg)
    agent: AgentCfg = Field(default_factory=AgentCfg)
    tts: TtsCfg = Field(default_factory=TtsCfg)
    server: ServerCfg = Field(default_factory=ServerCfg)
    # 0.4 新增
    service: ServiceCfg = Field(default_factory=ServiceCfg)
    mcp: McpCfg = Field(default_factory=McpCfg)
    security: SecurityCfg = Field(default_factory=SecurityCfg)
    voices: VoiceServicesCfg = Field(default_factory=VoiceServicesCfg)

    _source: Path | None = PrivateAttr(default=None)

    @property
    def source(self) -> Path | None:
        """本份配置来自哪个文件；直接构造的 Config 为 None。"""
        return self._source

    @model_validator(mode="after")
    def _check_identities(self) -> Config:
        """身份与通道必须自洽：不引用不存在的通道，agent_id 不重复。

        容忍 dict 与模型两种形状：身份层会产生纯 dict，schema 校验也可能
        拿到模型实例。坏记录不在这里拦——由身份层跳过并记日志。
        """
        def _get(item: Any, key: str) -> Any:
            if isinstance(item, dict):
                return item.get(key)
            return getattr(item, key, None)

        channels = {
            _get(c, "channel_id") for c in self.agent.channels if _get(c, "channel_id")
        }
        seen: set[str] = set()
        for item in self.agent.identities:
            agent_id = _get(item, "agent_id")
            if not agent_id:
                continue  # 坏记录交给身份层处理
            if agent_id in seen:
                raise ValueError(f"agent_id 重复：{agent_id!r}（YAML 路径 agent.identities）")
            seen.add(agent_id)
            cid = _get(item, "channel_id")
            if cid and channels and cid not in channels:
                raise ValueError(
                    f"身份 {agent_id!r} 引用了不存在的通道 {cid!r}"
                    f"（YAML 路径 agent.identities[].channel_id；已定义：{sorted(channels)}）"
                )
        return self

    @model_validator(mode="after")
    def _check_tts_voices(self) -> Config:
        _require_voice(self.tts.active_voice, "tts.active_voice", self.tts.providers)
        for index, voice in enumerate(self.tts.fallback):
            _require_voice(voice, f"tts.fallback[{index}]", self.tts.providers)
        return self


def _require_voice(voice_id: str, yaml_path: str, providers: dict[str, ProviderCfg]) -> None:
    try:
        provider, _ = split_voice_id(voice_id)
    except ValueError as exc:
        raise ValueError(f"{yaml_path}={voice_id!r} 格式不对，应为 'provider:voice'（{exc}）") from exc
    if provider not in providers:
        choices = ", ".join(sorted(providers)) or "无"
        raise ValueError(
            f"{yaml_path}={voice_id!r} 的 provider {provider!r} 未在 tts.providers 中定义"
            f"（YAML 路径 {yaml_path}；已定义：{choices}）"
        )


# ---------------------------------------------------------------- 载入


def _wrap_validation_error(err: ValidationError, src: Path) -> ConfigError:
    details = []
    for item in err.errors():
        loc = ".".join(str(x) for x in item["loc"]) or "<root>"
        details.append(f"{loc}: {item['msg']}")
    message = f"配置校验失败：{src}\n  - " + "\n  - ".join(details)
    return ConfigError(message, details)


def load(path: str | os.PathLike[str] | None = None) -> Config:
    """读配置并校验；不改动全局状态（要热生效用 reload()）。"""
    src = _resolve_path(path)
    raw = _read_yaml(src)
    dotenv = _load_dotenv(_user_config_dir() / ".env")
    data = _expand_paths(_interpolate(raw, dotenv, set()))
    try:
        cfg = Config.model_validate(data)
    except ValidationError as exc:
        raise _wrap_validation_error(exc, src) from exc
    cfg._source = src
    return cfg


# ---------------------------------------------------------------- 全局状态（线程安全）

_lock = threading.RLock()
_config: Config | None = None
_subscribers: list[Callable[[Config], None]] = []


def get() -> Config:
    """取全局配置，首次调用时按查找顺序加载。"""
    global _config
    with _lock:
        if _config is None:
            _config = load()
        return _config


def reload(path: str | os.PathLike[str] | None = None) -> Config:
    """重新读盘并通知订阅者；不传 path 时沿用上次的文件。"""
    global _config
    with _lock:
        target = path if path is not None else (_config.source if _config is not None else None)
        fresh = load(target)
        _config = fresh
        subscribers = list(_subscribers)
    _notify(fresh, subscribers)
    return fresh


def subscribe(callback: Callable[[Config], None]) -> Callable[[], None]:
    """订阅热生效；返回取消订阅的函数。"""
    with _lock:
        _subscribers.append(callback)

    def unsubscribe() -> None:
        with _lock:
            try:
                _subscribers.remove(callback)
            except ValueError:
                pass

    return unsubscribe


def _notify(cfg: Config, subscribers: list[Callable[[Config], None]]) -> None:
    # 在锁外回调：订阅者可能反过来调 get()/reload()，锁内会死锁
    for callback in subscribers:
        try:
            callback(cfg)
        except Exception:  # noqa: BLE001 - 订阅者是外部代码，一个失败不能拖垮其他人
            _log.exception("配置订阅者 %r 执行失败，已忽略", callback)


def reset() -> None:
    """清空全局缓存与订阅（测试用）。"""
    global _config
    with _lock:
        _config = None
        _subscribers.clear()


# ---------------------------------------------------------------- 写回


def _default_config_path() -> Path:
    """可写回的文件：用户目录的 config.yaml；还没有就先按查找顺序复制样例过去。"""
    cfg = get()
    src = cfg.source
    if src is not None and src != _example_path():
        return src
    target = _resolve_path(None)
    if target == _example_path():
        # 用户目录不可写时 _resolve_path 会退化成仓库样例，写进去会污染仓库
        raise ConfigError(f"用户配置目录不可写，无法保存配置：{target.parent}（YAML 路径 <root>）")
    return target


def _atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    """临时文件 + os.replace：写一半崩掉也不会留下半截配置。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None and path.exists():
        mode = stat.S_IMODE(path.stat().st_mode)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _plain(value: Any) -> Any:
    """把 pydantic 模型 / Path / 元组转成 ruamel 能直接 dump 的类型。"""
    if isinstance(value, BaseModel):
        return _plain(value.model_dump())
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    return value


def _assign(node: Any, parts: list[str], value: Any, dotted: str) -> None:
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if isinstance(node, list):
            if not part.isdigit():
                raise ConfigError(f"YAML 路径 {dotted} 里 {part!r} 指向列表，但下标不是数字")
            pos = int(part)
            if last:
                if pos > len(node):
                    raise ConfigError(f"YAML 路径 {dotted} 的列表下标 {pos} 越界（长度 {len(node)}）")
                if pos == len(node):
                    node.append(value)
                else:
                    node[pos] = value
            else:
                if pos >= len(node):
                    raise ConfigError(f"YAML 路径 {dotted} 的列表下标 {pos} 越界（长度 {len(node)}）")
                node = node[pos]
            continue
        if not isinstance(node, dict):
            raise ConfigError(f"YAML 路径 {dotted} 的父节点不是映射，无法写入")
        if last:
            node[part] = value
            continue
        child = node.get(part)
        if child is None:
            # 中间层缺失（或显式 null，如 session_id）就新建，省得用户先手写骨架
            child = [] if parts[index + 1].isdigit() else CommentedMap()
            node[part] = child
        elif not isinstance(child, (dict, list)):
            raise ConfigError(f"YAML 路径 {dotted} 的 {part!r} 是标量，无法继续往下写")
        node = child


def save_partial(
    dotted_path: str,
    value: Any,
    *,
    path: str | os.PathLike[str] | None = None,
) -> Path:
    """只改一个键：ruamel 往返保住注释与顺序，原子替换落盘。返回写入的文件。"""
    if not dotted_path or not dotted_path.strip():
        raise ConfigError("dotted_path 不能为空（YAML 路径 <root>）")
    return save_updates({dotted_path: value}, path=path, validate=False)


def save_updates(updates: dict[str, Any], *, path=None, validate=True) -> Path:
    """完整表单先校验再替换文件，避免端口等字段仅写入一半。"""
    with _lock:
        return _save_updates_locked(updates, path, validate)


def _save_updates_locked(updates, path, validate) -> Path:
    target = Path(path).expanduser() if path else _default_config_path()
    yaml = YAML()  # 默认 rt 模式：保留注释、锚点、键顺序
    yaml.preserve_quotes = True
    yaml.allow_unicode = True
    yaml.width = 4096  # 中文长句别被折行
    yaml.indent(mapping=2, sequence=4, offset=2)
    if target.exists():
        with open(target, encoding="utf-8") as fh:
            doc = yaml.load(fh)
        if doc is None:
            doc = CommentedMap()
        if not isinstance(doc, dict):
            raise ConfigError(f"配置文件顶层必须是映射：{target}（YAML 路径 <root>）")
    else:
        doc = CommentedMap()
    for dotted_path, value in updates.items():
        _assign(doc, dotted_path.split("."), _plain(value), dotted_path)
    if validate:
        dotenv = _load_dotenv(_user_config_dir() / ".env")
        try:
            Config.model_validate(_expand_paths(_interpolate(doc, dotenv, set())))
        except ValidationError as exc:
            raise _wrap_validation_error(exc, target) from exc
    buffer = StringIO()
    yaml.dump(doc, buffer)
    _atomic_write(target, buffer.getvalue())
    _log.info("配置已更新 %s（%s）", ", ".join(updates), target)
    return target


def delete_partial(
    dotted_path: str,
    *,
    path: str | os.PathLike[str] | None = None,
) -> bool:
    """删除一个键（如删除自定义 Agent profile）；保留注释与顺序，返回是否确实删除。"""
    if not dotted_path or not dotted_path.strip():
        raise ConfigError("dotted_path 不能为空（YAML 路径 <root>）")
    target = Path(path).expanduser() if path else _default_config_path()
    if not target.exists():
        return False
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.allow_unicode = True
    yaml.width = 4096
    yaml.indent(mapping=2, sequence=4, offset=2)
    with open(target, encoding="utf-8") as fh:
        doc = yaml.load(fh)
    if not isinstance(doc, dict):
        return False
    parts = dotted_path.split(".")
    node: Any = doc
    for part in parts[:-1]:
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    last = parts[-1]
    if not isinstance(node, dict) or last not in node:
        return False
    del node[last]
    buffer = StringIO()
    yaml.dump(doc, buffer)
    _atomic_write(target, buffer.getvalue())
    _log.info("配置已删除 %s（%s）", dotted_path, target)
    return True


def set_secret(name: str, value: str) -> Path:
    """密钥只进 .env（权限 600），不落 YAML，避免被提交/被 redacted 之外的路径泄漏。"""
    if not _SECRET_NAME_RE.match(name or ""):
        raise ConfigError(f"密钥名不合法：{name!r}（只允许字母、数字、下划线，且不以数字开头）")
    if "\n" in value or "\r" in value:
        raise ConfigError(f"密钥 {name} 的值不能包含换行")
    env_file = _user_config_dir() / ".env"
    lines: list[str] = []
    if env_file.exists():
        try:
            lines = env_file.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise ConfigError(f".env 读不出来：{env_file}（{exc}）") from exc
    rendered = f"{name}={_quote_env(value)}"
    output: list[str] = []
    replaced = False
    for line in lines:
        stripped = line.strip()
        candidate = stripped[len("export ") :].lstrip() if stripped.startswith("export ") else stripped
        if "=" in candidate and candidate.partition("=")[0].strip() == name:
            output.append(rendered)
            replaced = True
        else:
            output.append(line)
    if not replaced:
        output.append(rendered)
    _atomic_write(env_file, "\n".join(output) + "\n", mode=0o600)
    os.chmod(env_file, 0o600)  # 双保险：某些挂载点会忽略临时文件的权限
    os.environ[name] = value  # 当前进程立即生效，reload() 时不必重启
    _log.info("已写入密钥 %s → %s", name, env_file)
    return env_file


def _quote_env(value: str) -> str:
    if value == "" or any(ch in value for ch in ' \t#\'"'):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return value


# ---------------------------------------------------------------- 展示与迁移


def redacted(cfg: Config | None = None) -> dict[str, Any]:
    """给 Web UI 看的配置快照：敏感值只留末 4 位。"""
    return _redact((cfg or get()).model_dump())


def _redact(data: Any) -> Any:
    if isinstance(data, dict):
        out: dict[str, Any] = {}
        for key, value in data.items():
            if _SECRET_KEY_RE.search(str(key)) and isinstance(value, str) and value:
                out[key] = "••••" + value[-4:]
            else:
                out[key] = _redact(value)
        return out
    if isinstance(data, list):
        return [_redact(v) for v in data]
    return data


def _map_legacy_voice(raw: str) -> str:
    """legacy tts.json 存的是裸 voice id，这里补上 provider 前缀。"""
    voice = (raw or "").strip()
    if not voice:
        return ""
    if ":" in voice:  # 已经是 provider:voice
        return voice
    if voice in _LEGACY_MIMO_VOICES:
        return f"mimo:{voice}"
    if "-" in voice:  # zh-CN-YunyangNeural 这类是 Edge 音色
        return f"edge:{voice}"
    return f"system:{voice}"  # Tingting 之类是系统语音


def migrate_legacy(
    legacy_dir: str | os.PathLike[str],
    *,
    path: str | os.PathLike[str] | None = None,
) -> str:
    """把旧版 tts.json 的选音迁移成 `tts.active_voice`，返回迁移后的音色 id。"""
    tts_file = Path(legacy_dir).expanduser() / "tts.json"
    try:
        payload = json.loads(tts_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        _log.warning("没有找到旧版 tts.json：%s，跳过音色迁移", tts_file)
        return ""
    except (OSError, ValueError) as exc:
        _log.warning("旧版 tts.json 读取失败（%s），跳过音色迁移", exc)
        return ""
    raw_voice = str(payload.get("voice") or "") if isinstance(payload, dict) else ""
    voice = _map_legacy_voice(raw_voice)
    if not voice:
        _log.warning("旧版 tts.json 里没有可用的 voice，跳过音色迁移")
        return ""
    save_partial("tts.active_voice", voice, path=path)
    _log.info("已把旧版音色 %r 迁移为 tts.active_voice=%s", raw_voice, voice)
    if path is None:
        reload()
    return voice
