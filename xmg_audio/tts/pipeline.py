"""SpeechPipeline：把 Agent 的流式回复变成声音。

取代 legacy 的 `Speaker` + `EdgePlayback`，但与具体 TTS 无关——只认
`interfaces.TTSProvider` 和 `interfaces.AudioPlayer`。T07 状态机只调这里的 API。

线程模型（一个队列 + 一个合成线程）：

    合成线程：取句子 → 按降级链合成 → 边收块边 player.feed → 取下一句

"预取下一句"是这条链路的自然结果，不需要额外的 look-ahead 线程：`player.feed()`
只是把样本塞进环形缓冲，声卡回调线程负责出声，所以第 N 句 feed 完就立刻开始
合成第 N+1 句，此时第 N 句还在播。legacy 靠 `EdgePlayback` 的队列达到同样效果。

打断靠两样东西：
1. `_generation` 代数：`stop()` 自增，之后所有在飞的合成/播放都作废；
2. 每句一个 `threading.Event`（cancel），传给 provider，能立刻停下网络请求。

与 legacy 的刻意差异：
- legacy 用 `ffplay` 子进程播 MP3、用 `afplay` 念提示，这里统一走 `AudioPlayer`；
  好处是打断语义只有一套（都是 `player.stop()`），也不用在 xmg_audio 里拼命令行；
- legacy 在合成失败且已经出过声时 `continue`（不重念本句），这里同样不重念，
  但会记住降级目标，让**后续**句子直接走备用 provider。
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from typing import Any

from ..core.segments import DEFAULT_OVERFLOW_HINT, SPEECH_LIMIT, SpeechSegments
from ..interfaces import AudioChunk, TTSProvider, split_voice_id

_log = logging.getLogger("xmg.tts.pipeline")

__all__ = ["MUTE_WINDOW", "SpeechPipeline"]

# stop() 之后的静音窗口：防止自己的尾音被麦克风当成用户说话（回声）
MUTE_WINDOW = 0.6
# last_spoken 只留最近这么多字，够回声过滤用，不必存全文
LAST_SPOKEN_MAX = 280
# 合成线程空转时的取队列超时：兼顾"退出及时"和"不忙等"
_QUEUE_TIMEOUT = 0.2
# wait_idle 的轮询间隔
_IDLE_POLL = 0.02


class _Sentence:
    """队列里的一句话。

    `generation` 用于丢弃 stop() 之后才轮到的句子；`cancel` 单独一个 Event，
    让 provider 能立刻停止（不用等整条链路醒过来）。
    """

    __slots__ = ("cancel", "generation", "text")

    def __init__(self, text: str, generation: int) -> None:
        self.text = text
        self.generation = generation
        self.cancel = threading.Event()


class _Interrupted(Exception):
    """内部用：这句被 stop() 作废了，不对外暴露。"""


class _PartialAudio(Exception):
    """内部用：这句已经出了一部分声，provider 才失败。

    这种句子不能再用备用 provider 重念一遍——用户会听到重复的半句。
    """


class SpeechPipeline:
    """一句话队列 + 一个合成线程。

    `providers`：provider 名 → TTSProvider（如 `{"mimo": MimoTTS(...), ...}`）。
    `status`：StatusStore 或任何有 `set_status(**kw)` 的对象；可为 None。
    `cfg`：读 `active_voice` / `fallback` / `speech_limit` / `overflow_hint`；
    每句都重读，配置改了热生效。
    """

    def __init__(
        self,
        player: Any,
        providers: dict[str, TTSProvider],
        status: Any = None,
        cfg: Any = None,
        *,
        on_first_audio: Callable[[], None] | None = None,
    ) -> None:
        self.player = player
        self.providers = dict(providers or {})
        self.status = status
        self.cfg = cfg
        self.on_first_audio = on_first_audio

        self._queue: queue.Queue[Any] = queue.Queue()
        self._lock = threading.Lock()
        self._generation = 0
        self._mute_until = 0.0
        self._last_spoken = ""
        self._synth_thread: threading.Thread | None = None
        # 正在合成的句子（stop 时要 set 它的 cancel）
        self._current: _Sentence | None = None
        # 本轮是否已经报过"在说"
        self._audio_seen = False
        # 本轮文本是否已经到齐（feed_text(done=True)）；到齐且队列空了才 finish()
        self._turn_done = False
        self._segments: SpeechSegments | None = None
        # 本轮降级到的 provider：某句失败后，后续句子直接用它
        self._degraded_to: str | None = None
        # 已入队但还没处理完的句子数（含正在合成的那句）。busy() 靠它判断。
        self._inflight = 0
        self._idle = threading.Event()
        self._idle.set()
        # T08：本次通话的音色。为空表示用全局 active_voice。
        # 只影响这一通，不写配置、不改别的 Agent。
        self._call_voice: str = ""

    # ---------------------------------------------------------------- 轮次

    def begin_turn(self, agent_label: str = "") -> None:
        """新一轮流式回复开始：新建切句器，清掉上一轮残留。"""
        cfg = self._cfg()
        with self._lock:
            self._segments = SpeechSegments(
                speech_limit=int(cfg.get("speech_limit") or SPEECH_LIMIT),
                overflow_hint=str(cfg.get("overflow_hint") or DEFAULT_OVERFLOW_HINT),
                agent_label=agent_label,
            )
            # 新一轮重新从首选 provider 开始试（legacy 行为：下一轮再试首选）
            self._degraded_to = None
            self._audio_seen = False
            self._turn_done = False

    def feed_text(self, full_text: str, done: bool = False) -> None:
        """喂累计全文；内部切句入队。没有新句子时什么也不做。"""
        with self._lock:
            segments = self._segments
            generation = self._generation
        if segments is None:
            # 没 begin_turn 就来文本：当成独立一句，别把内容丢了
            if (full_text or "").strip() and done:
                self.say(full_text)
            return
        pieces = segments.take(full_text, done=done)
        if pieces:
            with self._lock:
                self._last_spoken = (
                    (self._last_spoken + " " + " ".join(pieces)).strip()[-LAST_SPOKEN_MAX:]
                )
            for piece in pieces:
                self._enqueue(piece, generation)
        if done:
            with self._lock:
                self._turn_done = True
            self._maybe_finish()

    def say(self, text: str) -> None:
        """念一句独立的话（我在 / 转交提示 / 错误 / 结果），会先打断当前播报。"""
        content = _clean_say(text)
        if not content:
            return
        # 独立的话优先：掐掉正在念的流式回复（不设静音窗，否则会吞掉自己这句）
        self.stop(arm_mute=False)
        with self._lock:
            self._last_spoken = content
            generation = self._generation
            # 独立一句话自成一轮，念完就该 finish
            self._turn_done = True
        self._enqueue(content, generation)
        self._maybe_finish()

    def stop(self, arm_mute: bool = True) -> None:
        """作废在途合成与播放。幂等。"""
        with self._lock:
            self._generation += 1
            current = self._current
            self._segments = None
            self._audio_seen = False
            self._turn_done = False
            if arm_mute:
                self._mute_until = time.time() + MUTE_WINDOW
        if current is not None:
            current.cancel.set()
        dropped = self._drain_queue()
        with self._lock:
            # 排队的句子已经作废，不再计入 in-flight；正在合成的那句会在
            # 自己的 finally 里减（那里有 max(0, …) 兜底，不会减成负数）。
            self._inflight = max(0, self._inflight - dropped)
        try:
            self.player.stop()
        except Exception as exc:  # noqa: BLE001 - 停不下来也不能让状态机崩
            _log.warning("播放器停止失败：%s", exc)
        if arm_mute:
            self._status(phase="已停", saying="", detail="")
        self._idle.set()

    # ---------------------------------------------------------------- 查询

    def busy(self) -> bool:
        """在播 / 在合成 / 队列非空。这期间只认「停」，不当普通对话。

        用 `_inflight` 计数而不是"队列空 + _current 空"来判断：`queue.get()`
        一返回元素就从队列里消失了，而合成线程把它标成 `_current` 还要过一会儿，
        这中间 `busy()` 会误判空闲，`wait_idle()` 于是提前返回（实测踩过）。
        计数在入队时加、处理完减，没有这个窗口。
        """
        with self._lock:
            if self._inflight > 0:
                return True
        return self.speaking()

    def speaking(self) -> bool:
        """真的在出声（已 feed 且还没播完）。"""
        try:
            return bool(self.player.playing)
        except Exception:  # noqa: BLE001 - 播放器异常不该影响判定
            return False

    def muted(self) -> bool:
        """在出声或还在静音窗口内 —— 这期间麦克风听到的都是自己。"""
        return self.speaking() or time.time() < self._mute_until

    @property
    def last_spoken(self) -> str:
        with self._lock:
            return self._last_spoken

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """等这一轮念完；返回是否在超时前安静下来。"""
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            if not self.busy():
                return True
            time.sleep(_IDLE_POLL)
        return not self.busy()

    # ---------------------------------------------------------------- 内部

    def _enqueue(self, text: str, generation: int) -> None:
        self._idle.clear()
        with self._lock:
            self._inflight += 1
        self._queue.put(_Sentence(text, generation))
        self._ensure_thread()

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._synth_thread is not None and self._synth_thread.is_alive():
                return
            self._synth_thread = threading.Thread(
                target=self._run, name="xmg-tts-pipeline", daemon=True
            )
            self._synth_thread.start()

    def _drain_queue(self) -> int:
        """清空队列，返回丢掉了几句。"""
        dropped = 0
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return dropped
            dropped += 1

    def _maybe_finish(self) -> None:
        """本轮文本到齐且没有排队的句子了：告诉 player 不会再有数据。

        为什么不在每句后面都 finish：`SoundDevicePlayer.feed()` 在 `_finished`
        为真时会复位 `_started` / `_first_audio_fired`，于是 `on_first_audio`
        每句都触发一次，面板会反复在"在说"和"合成中"之间跳。
        """
        with self._lock:
            if not self._turn_done or not self._queue.empty() or self._current is not None:
                return
        try:
            self.player.finish()
        except Exception as exc:  # noqa: BLE001
            _log.debug("player.finish 失败：%s", exc)

    def _run(self) -> None:
        """合成线程主循环：串行合成，喂 player。"""
        while True:
            try:
                item = self._queue.get(timeout=_QUEUE_TIMEOUT)
            except queue.Empty:
                with self._lock:
                    if not self._queue.empty():
                        continue
                    self._synth_thread = None
                self._idle.set()
                return
            if not isinstance(item, _Sentence):
                continue
            # 出队后立刻登记为"正在处理"：`queue.get()` 一返回元素就从队列消失，
            # 而真正开始合成还要过一会儿；这段窗口里 busy() 会误判空闲，
            # wait_idle() 于是提前返回（实测踩过，_inflight 就是为它加的）。
            with self._lock:
                self._current = item
            try:
                self._speak(item)
            except Exception:  # noqa: BLE001 - 单句失败不能带崩合成线程
                _log.exception("合成句子失败：%r", item.text[:40])
            finally:
                self._queue.task_done()
                with self._lock:
                    self._current = None
                    self._inflight = max(0, self._inflight - 1)
                self._maybe_finish()

    def _speak(self, sentence: _Sentence) -> None:
        """合成并播放一句话，失败时按降级链换 provider。"""
        if not self._still_current(sentence):
            return
        chain = self._voice_chain()
        if not chain:
            self._status(phase="错误", detail="没有可用的语音引擎")
            _log.error("没有任何可用 TTS provider")
            return

        # 本轮已经降级过：从降级目标开始试，后面的还能继续往后降
        with self._lock:
            degraded = self._degraded_to
        if degraded is not None:
            names = [name for name, _ in chain]
            if degraded in names:
                chain = chain[names.index(degraded):]

        last_error: Exception | None = None
        for provider_name, voice_id in chain:
            if not self._still_current(sentence):
                return
            provider = self.providers.get(provider_name)
            if provider is None:
                last_error = LookupError(f"未注册的 TTS provider：{provider_name}")
                continue
            try:
                ok, reason = provider.available()
            except Exception as exc:  # noqa: BLE001 - available 不该抛，但别信
                ok, reason = False, str(exc)
            if not ok:
                _log.debug("跳过不可用的 TTS %s：%s", provider_name, reason)
                continue

            try:
                self._status(
                    phase="合成中",
                    engine=f"{provider_name} · {_voice_label(provider, voice_id)}",
                )
                with self._lock:
                    self._current = sentence
                self._stream(provider, provider_name, voice_id, sentence)
                return
            except _Interrupted:
                return
            except _PartialAudio as exc:
                # 已经出了半句声，重念会重复：这句就此结束，但后续句子走备用
                last_error = exc
                _log.warning("TTS %s 半途失败，本句不再重念：%s", provider_name, exc)
                self._degrade(chain, provider_name)
                return
            except Exception as exc:  # noqa: BLE001 - provider 异常一律降级
                last_error = exc
                _log.warning("TTS %s 合成失败，尝试下一个：%s", provider_name, exc)
                self._degrade(chain, provider_name)
                continue
            finally:
                with self._lock:
                    self._current = None

        _log.error("所有 TTS 都失败：%s", last_error)
        self._status(phase="错误", detail="语音合成失败")

    def _degrade(self, chain: list[tuple[str, str]], failed: str) -> None:
        """记下本轮降级目标：后续句子直接从下一个 provider 开始。"""
        with self._lock:
            self._degraded_to = _next_provider(chain, failed)

    def _stream(
        self, provider: TTSProvider, provider_name: str, voice_id: str, sentence: _Sentence
    ) -> None:
        """把一个 provider 的音频块喂给 player。

        中途失败时区分两种情况：一块都没喂过 → 交给调用方换 provider 重念
        （没有重复风险）；已经喂过 → 抛 `_PartialAudio`，本句不再重念。
        """
        _, raw_voice = split_voice_id(voice_id)
        fed = False
        try:
            for chunk in provider.synthesize(sentence.text, raw_voice, sentence.cancel):
                if not self._still_current(sentence):
                    # 迟到的音频一律丢，绝不 feed（否则"停了还在念"）
                    raise _Interrupted
                if not isinstance(chunk, AudioChunk):
                    continue
                if not fed:
                    fed = True
                    self._mark_audio(provider_name, provider, voice_id)
                self.player.feed(chunk)
        except _Interrupted:
            raise
        except Exception as exc:
            if fed:
                raise _PartialAudio(str(exc)) from exc
            raise
        if not fed:
            raise RuntimeError(f"{provider_name} 没有产出音频")

    def _mark_audio(self, provider_name: str, provider: TTSProvider, voice_id: str) -> None:
        """第一个音频块到了：报"在说"并触发一次回调。"""
        with self._lock:
            first = not self._audio_seen
            self._audio_seen = True
        if not first:
            return
        self._status(phase="在说", engine=f"{provider_name} · {_voice_label(provider, voice_id)}")
        if self.on_first_audio is not None:
            try:
                self.on_first_audio()
            except Exception:  # noqa: BLE001 - 外部回调不能带崩合成线程
                _log.exception("on_first_audio 回调失败")

    def _still_current(self, sentence: _Sentence) -> bool:
        """这句还该不该念：代数没变、没被 cancel。"""
        if sentence.cancel.is_set():
            return False
        with self._lock:
            return sentence.generation == self._generation

    def set_call_voice(self, voice_id: str) -> None:
        """指定本次通话的音色。空串表示回到全局 active_voice。"""
        with self._lock:
            self._call_voice = (voice_id or "").strip()

    @property
    def call_voice(self) -> str:
        with self._lock:
            return self._call_voice

    def _voice_chain(self) -> list[tuple[str, str]]:
        """按 active_voice + fallback 排出尝试顺序（每次调用都重读配置）。

        T08：本次通话指定了音色就优先用它，但仍保留降级链——
        音色不可用时要能退回，而不是整通电话没声音。
        """
        cfg = self._cfg()
        chain: list[tuple[str, str]] = []
        seen: set[str] = set()
        with self._lock:
            preferred = self._call_voice
        candidates = [preferred, cfg.get("active_voice"), *(cfg.get("fallback") or [])]
        for voice_id in candidates:
            if not voice_id or not isinstance(voice_id, str):
                continue
            try:
                provider_name, _ = split_voice_id(voice_id)
            except ValueError:
                _log.warning("音色 id 格式不对，跳过：%r", voice_id)
                continue
            if provider_name not in self.providers:
                _log.debug("音色的 provider 未注册，跳过：%s", voice_id)
                continue
            # 同一引擎的不同音色共用连接，超时后重试只会推迟播报。
            if provider_name not in seen:
                chain.append((provider_name, voice_id))
                seen.add(provider_name)
        return chain

    def _cfg(self) -> dict[str, Any]:
        """配置可能是 callable（如 config.get）、根 XmgConfig、子配置对象或 dict；统一成扁平 dict。"""
        cfg = self.cfg() if callable(self.cfg) else self.cfg
        if cfg is None:
            return {}
        if isinstance(cfg, dict):
            data = dict(cfg)
        else:
            dump = getattr(cfg, "model_dump", None)
            if callable(dump):
                try:
                    data = dict(dump())
                except Exception as exc:  # noqa: BLE001 - 拿不到就退回逐个取
                    _log.debug("配置 model_dump 失败，改为逐字段读取：%s", exc)
                    data = {}
            else:
                keys = ("active_voice", "fallback", "speech_limit", "overflow_hint", "tts", "dialog")
                data = {key: getattr(cfg, key) for key in keys if hasattr(cfg, key)}
        # 兼容传入根 XmgConfig：把 tts / dialog 子节点展平到顶层（不覆盖已有顶层字段）
        for section in ("tts", "dialog"):
            sub = data.get(section)
            if sub is None:
                continue
            if not isinstance(sub, dict):
                sub_dump = getattr(sub, "model_dump", None)
                sub = dict(sub_dump()) if callable(sub_dump) else {
                    k: getattr(sub, k)
                    for k in ("active_voice", "fallback", "speech_limit", "overflow_hint")
                    if hasattr(sub, k)
                }
            for k in ("active_voice", "fallback", "speech_limit", "overflow_hint"):
                if k in sub and k not in data:
                    data[k] = sub[k]
        return data

    def _status(self, **kw: Any) -> None:
        if self.status is None:
            return
        try:
            self.status.set_status(**kw)
        except Exception:  # noqa: BLE001 - 面板写失败不该影响播报
            _log.debug("写状态失败：%s", kw)


def _clean_say(text: str) -> str:
    """独立一句话的清洗：去掉 Markdown 记号，压成一行。"""
    return (text or "").replace("*", "").replace("#", "").replace("`", "").strip()


def _voice_label(provider: Any, voice_id: str) -> str:
    """面板显示的音色名；provider 没这个音色时退回原始 id。"""
    try:
        _, raw_voice = split_voice_id(voice_id)
    except ValueError:
        raw_voice = voice_id
    try:
        for voice in provider.voices():
            if voice.id in (voice_id, raw_voice):
                return voice.label
    except Exception as exc:  # noqa: BLE001 - 列音色失败不该影响合成
        _log.debug("列音色失败，退回原始 id：%s", exc)
    return voice_id


def _next_provider(chain: list[tuple[str, str]], failed: str) -> str | None:
    """降级链里 failed 之后的下一个 provider 名。"""
    names = [name for name, _ in chain]
    try:
        index = names.index(failed)
    except ValueError:
        return names[0] if names else None
    return next((name for name in names[index + 1:] if name != failed), None)
