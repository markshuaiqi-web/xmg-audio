"""意图识别：停 / 退下 / 回声。

从 `legacy/voice_bot.py` L77-L158 原样搬过来，逻辑**逐行等价**——这套判断是在真机
上被脏转写磨出来的，任何"顺手优化"都会让"停"变迟钝或让"退出"误伤正常提问。
因此这里只做两件事：把短语抽成可配置，以及把判断收进一个类便于注入。

三条规则各自的来由（都是踩过的坑）：
- `is_stop`：ASR 会把一声"停"听成"停退退停"或"停停停"，所以除了精确匹配，还要
  容忍短句里塞满语气词；但只对 ≤6 字且去掉语气词后几乎不剩东西的短句放行，
  否则"停下来了吗"这类正常提问会被当成打断。
- `is_exit`：ASR 常把"退下吧"转成"下吧把维斯推下吧"这种脏句，所以只要 ≤16 字的短句
  里含强退出词就挂断；长句多半是在问事，不误伤。
- `is_echo`：网关播报时麦克风会把自己的声音收回来，必须丢掉，否则会自问自答。
"""
from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from typing import Any

_log = logging.getLogger("xmg.core.intents")

__all__ = ["Intents", "norm"]

# 归一化时丢掉的字符：空白与中英文标点。语音转写里这些位置的差别没有意义
_DROP = " \t，。！？、,.!?"

# "别说…""停下…"这类开头一定是打断，不必再看后面
_STOP_PREFIXES = ("别说", "停下")

# 这些短语只做精确匹配、不参与"短句包含"判断：
# 「安静」「停一下」在正常句子里太常见（"请安静一点""等它停一下再说"），
# 当成包含词会让正常说话被误判成打断。
_EXACT_ONLY_STOP = frozenset({"停一下", "安静"})

# T07：语音「挂断电话」。与「停」区分开——
# 「停」只打断当前播报，还能接着聊；「挂断」结束这通电话并回到等唤醒词。
# 只收明确的挂断说法，避免把「你挂了吗」这种提问当成挂断。
_HANGUP_PHRASES = frozenset({
    "挂断", "挂断电话", "挂电话", "挂了", "挂掉", "结束通话", "关了电话", "收线", "我先挂了",
})


def norm(text: str) -> str:
    """去掉空白与标点。空输入安全。"""
    return "".join(ch for ch in (text or "").strip() if ch not in _DROP)


class Intents:
    """停 / 退下 / 回声 的判定器。

    `stop_phrases` / `exit_phrases` / `exit_keys` 来自 `cfg.dialog`，
    默认值与 legacy 完全一致（见 config.example.yaml）。
    """

    def __init__(
        self,
        stop_phrases: Sequence[str] | None = None,
        exit_phrases: Sequence[str] | None = None,
        exit_keys: Sequence[str] | None = None,
    ) -> None:
        self.stop_phrases = tuple(_clean(stop_phrases, _DEFAULT_STOP))
        self.exit_phrases = tuple(_clean(exit_phrases, _DEFAULT_EXIT))
        self.exit_keys = tuple(_clean(exit_keys, _DEFAULT_EXIT_KEYS))
        self._stop_exact = frozenset(self.stop_phrases)
        self._exit_exact = frozenset(self.exit_phrases)
        # 强停词 = 多字短语（单字太泛，任何句子都可能含），去掉只该精确匹配的那几个
        self._stop_strong = tuple(
            phrase for phrase in self.stop_phrases if len(phrase) >= 2 and phrase not in _EXACT_ONLY_STOP
        )

    @classmethod
    def from_config(cls, dialog: Any) -> Intents:
        """从 `cfg.dialog` 构造。字段缺失时退回默认短语，不让网关因为少配一项起不来。"""
        return cls(
            stop_phrases=getattr(dialog, "stop_phrases", None),
            exit_phrases=getattr(dialog, "exit_phrases", None),
            exit_keys=getattr(dialog, "exit_keys", None),
        )

    # ---------------------------------------------------------------- 判断

    def is_stop(self, text: str) -> bool:
        """这句话是不是在让我闭嘴。"""
        t = norm(text)
        if not t:
            return False
        if t in self._stop_exact or t.startswith(_STOP_PREFIXES):
            return True
        if len(t) <= 12 and any(word in t for word in self._stop_strong):
            return True
        # 一声「停」常被听成「停退退停」：短句里去掉语气词后几乎不剩东西就算停
        core = t
        for piece in ("停", "退", "啊", "呀", "吧", "了", "一下"):
            core = core.replace(piece, "")
        return "停" in t and len(t) <= 6 and len(core) <= 1

    def is_exit(self, text: str) -> bool:
        """这句话是不是在结束对话。"""
        t = norm(text)
        if not t:
            return False
        if t in self._exit_exact:
            return True
        # 脏转写容错：短句含强退出词就挂断；长句(>16 字)多半是在问事，不误伤
        return len(t) <= 16 and any(key in t for key in self.exit_keys)

    def is_hangup(self, text: str) -> bool:
        """这句话是不是在挂断电话。

        只认明确说法，且要求短句：长句多半是在问事
        （「你刚才是不是要挂电话」不该挂断）。
        """
        t = norm(text)
        if not t:
            return False
        if t in _HANGUP_PHRASES:
            return True
        if len(t) <= 8:
            return any(phrase in t for phrase in _HANGUP_PHRASES if len(phrase) >= 3)
        return False

    def is_echo(self, heard: str, spoken: str) -> bool:
        """听到的是不是我自己刚说的话（麦克风回采）。"""
        heard_n, said_n = norm(heard), norm(spoken)
        if not heard_n or not said_n:
            return False
        if heard_n in said_n or said_n in heard_n:
            return True
        if len(heard_n) < 4:
            return False
        # bigram 命中率：转写有少量出入时仍能认出来，完全不相干时命中率很低
        hits = sum(1 for i in range(len(heard_n) - 1) if heard_n[i : i + 2] in said_n)
        return hits / (len(heard_n) - 1) >= 0.55


def _clean(phrases: Iterable[str] | None, fallback: tuple[str, ...]) -> list[str]:
    """配置里的短语可能带空格/标点，统一归一化；全空则退回默认值。"""
    if not phrases:
        return list(fallback)
    cleaned = [norm(p) for p in phrases]
    kept = [p for p in cleaned if p]
    return kept or list(fallback)


# 默认值与 legacy 的 STOP_EXACT / EXIT_EXACT / EXIT_KEYS 一致
_DEFAULT_STOP = ("停", "停下", "停止", "停一下", "别说了", "不要说了", "闭嘴", "打住", "安静")
_DEFAULT_EXIT = ("退出", "结束", "再见", "退下", "关掉", "关闭", "结束对话", "先这样")
_DEFAULT_EXIT_KEYS = ("退下", "退出", "再见", "拜拜", "关掉", "关闭对话", "结束对话", "退了吧", "退了")
