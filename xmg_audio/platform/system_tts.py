"""macOS 系统语音（`say`）：列音色 + 合成 WAV 字节。

为什么合成到文件再读回，而不是直接播：
SpeechPipeline 需要统一的 `bytes` 音频，才能和 MiMo / Edge 走同一条播放与降级路径，
也能在播之前做音量归一。`say -o` 写 WAV 是系统自带、零依赖的路径。
"""
from __future__ import annotations

import logging
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import process as proc_mod
from . import require_macos

_log = logging.getLogger("xmg.platform.system_tts")

__all__ = ["DEFAULT_VOICE", "list_voices", "synthesize_wav"]

DEFAULT_VOICE = "Tingting"

# 合成用采样率：22050 与 legacy 一致，播放器按 16bit/单声道解码即可
_SAMPLE_RATE = 22050
_DATA_FORMAT = f"LEI16@{_SAMPLE_RATE}"
# 单句合成的兜底超时（秒）。say 是本地合成，正常一两秒；卡住就是引擎出了问题
_SYNTH_TIMEOUT = 60.0

# `say -v ?` 每行形如：
#   Tingting (中文（中国大陆）) zh_CN    # 你好！我叫婷婷。
#   Meijia              zh_TW    # 你好，我叫美佳。
# 名字里可能有空格和括号，所以不按列切，只认“最后一个词是 locale，前面整段是名字”。
# 只认 `语言_地区` / `语言-地区` 形状，避免把名字里的普通词误当 locale。
_LOCALE_RE = re.compile(r"^[A-Za-z]{2,3}[_-][A-Za-z0-9]{2,4}$")


def list_voices() -> list[str]:
    """列出系统可用音色名（去重，保持 `say -v ?` 的顺序）。

    名字取 `say -v <name>` 能吃下的形式：纯音色名，不带 locale 后缀。
    同名音色（如 Tingting 出现两次）只留一条，否则下拉框里会有重复项。
    """
    require_macos("system_tts.list_voices")
    try:
        completed = subprocess.run(
            ["say", "-v", "?"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _log.warning("执行 `say -v ?` 失败：%s", exc)
        return []
    if completed.returncode != 0:
        _log.warning("`say -v ?` 返回 %d：%s", completed.returncode, completed.stderr.strip())
        return []

    names: list[str] = []
    seen: set[str] = set()
    for line in completed.stdout.splitlines():
        # 去掉 "# 示例句" 注释，再按空白切成 [名字..., locale]。
        # 名字里可能有空格（"Bad News"）和括号（"Eddy (中文（中国大陆）)"），
        # 所以只认最后一段是 locale，前面整段都算名字。
        body = line.split("#", 1)[0].rstrip()
        if not body.strip():
            continue
        head, _, last = body.rpartition(" ")
        if not head.strip() or not _LOCALE_RE.match(last.strip()):
            continue
        name = head.strip()
        if name in seen:
            continue
        seen.add(name)
        names.append(name)
    _log.debug("系统音色 %d 个", len(names))
    return names


def synthesize_wav(
    text: str,
    voice: str = DEFAULT_VOICE,
    cancel: threading.Event | None = None,
) -> bytes:
    """把一句话合成为 WAV 字节（16bit / 22050Hz / 单声道）。

    `cancel` 被 set 时立刻杀掉 say 进程并抛 `InterruptedError`，与 TTSProvider
    “cancel 后尽快停止”的契约一致。空文本返回 b""，不白起一个进程。

    **已知限制**：`say` 遇到不存在的音色名**不报错**，会静默退回系统默认音色
    （实测 `say -v NoSuchVoice -o x.wav` 返回 0，且输出与 Tingting 逐字节相同）。
    所以这里无法凭返回码判断音色名写错，只能保证“有声音”。
    调用方（T15 system Provider）应先用 `list_voices()` 校验配置里的音色名，
    否则用户配错音色只会听到默认嗓音，却没有任何提示。
    校验不放在本函数里：每句话都起一次 `say -v ?` 太贵。
    """
    require_macos("system_tts.synthesize_wav")
    content = (text or "").strip()
    if not content:
        return b""
    if cancel is not None and cancel.is_set():
        raise InterruptedError("合成已取消")

    tmp_dir = Path(tempfile.mkdtemp(prefix="xmg-say-"))
    wav_path = tmp_dir / "say.wav"
    proc: subprocess.Popen | None = None
    try:
        # `--` 分隔符必须留着：文本以 `-` 开头时会被 say 当成选项（实测会报
        # "unrecognized option"）。另外整个句子作为**一个**参数传入，不做分词。
        cmd = ["say", "-v", voice, "-o", str(wav_path), f"--data-format={_DATA_FORMAT}", "--", content]
        proc = proc_mod.spawn(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        _wait_cancellable(proc, cancel)

        if cancel is not None and cancel.is_set():
            raise InterruptedError("合成已取消")
        if proc.poll() is None:
            # 超时：进程还活着。这时绝不能读 stderr——管道没有 EOF，read() 会一直阻塞
            raise RuntimeError(f"系统语音合成超时（{_SYNTH_TIMEOUT:.0f}s，voice={voice}）")

        stderr = _read_stderr(proc)
        if proc.returncode != 0:
            # 真正会失败的是“输出文件写不进去”（目录不存在/无权限/磁盘满），
            # say 只吐一句 "Opening output file failed: fmt?"。原话带上去，别让用户猜。
            # 注意：音色名写错**不会**走这里（见上方“已知限制”）。
            detail = stderr.strip() or "未知错误"
            raise RuntimeError(f"系统语音合成失败（voice={voice}）：{detail}")

        data = wav_path.read_bytes()
        if len(data) < 44 or data[:4] != b"RIFF":
            raise RuntimeError(f"系统语音返回的不是合法 WAV（{len(data)} 字节）")
        return data
    finally:
        # 先杀进程再删目录：进程可能还在往 wav 里写，先删目录会让它报错。
        # 临时目录整个删掉：一次唤醒可能合成十几句，攒下来很快就几十 MB。
        if proc is not None:
            proc_mod.kill_tree(proc, timeout=0.2)
        _rmtree(tmp_dir)


def _wait_cancellable(proc: subprocess.Popen, cancel: threading.Event | None) -> None:
    """等 say 结束，同时轮询 cancel；cancel 或超时都提前返回（由调用方杀进程）。

    为什么不用 `proc.wait(timeout=...)` 一次等完：那样子进程运行期间没人看 cancel，
    “说停”要等这一句合成完才生效。50ms 一次的轮询足够灵敏，开销可忽略。
    """
    deadline = time.monotonic() + _SYNTH_TIMEOUT
    step = 0.05
    while True:
        if cancel is not None and cancel.is_set():
            _log.debug("合成被取消，终止 say 进程 %s", proc.pid)
            return
        try:
            proc.wait(timeout=step)
            return
        except subprocess.TimeoutExpired:
            # 用墙钟而不是累加 step：wait() 提前返回时累加会把 60s 的额度瞬间用光
            if time.monotonic() >= deadline:
                _log.warning("系统语音合成超时（%.0fs），终止", _SYNTH_TIMEOUT)
                return


def _read_stderr(proc: subprocess.Popen) -> str:
    stream = proc.stderr
    if stream is None:
        return ""
    try:
        raw = stream.read()
    except (OSError, ValueError):
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return str(raw)


def _rmtree(path: Path) -> None:
    try:
        for child in path.iterdir():
            child.unlink(missing_ok=True)
        path.rmdir()
    except OSError as exc:
        _log.debug("清理临时目录 %s 失败：%s", path, exc)

