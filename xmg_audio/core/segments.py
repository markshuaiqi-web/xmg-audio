"""流式回复切句：把累计全文切成适合朗读的短句。

从 `legacy/streaming_speech.py` 移植，**切句规则一字未改**——那套规则是拿真
回复调出来的（42 字上限、18 字最小回退窗口、标点优先），改了会明显影响停顿节奏。
只做了两件事：

1. `SPEECH_LIMIT` 与尾句提示变成构造参数，不再写死（T16 要求与 Agent 无关）；
2. 尾句里的 Agent 名字按 `overflow_hint.format(agent=label)` 填。

`take()` 的语义与 legacy 一致：传入的是**累计全文**，不是增量；内部记住已经
念到哪（`spoken`），只返回新切出来的句子。调用方不需要自己记位置。
"""
from __future__ import annotations

import re

__all__ = [
    "DEFAULT_OVERFLOW_HINT",
    "SENTENCE_END",
    "SPEECH_LIMIT",
    "SpeechSegments",
    "plain_speech",
]

# 单轮最多念这么多字，超出就只念开头并提示"完整回复在 X"
SPEECH_LIMIT = 180
# 句末标点。英文句点要跟空白或结尾，避免把 3.14 / v1.2 切开
SENTENCE_END = re.compile(r"[。！？!?；;\n]|\.(?=\s|$)")
# 超过这个长度就找逗号断句，避免一口气念太长
_SOFT_LIMIT = 42
# 逗号回退时，往前找的最小位置（太靠前会把句子切碎）
_SOFT_MIN = 18
# 切句最小长度：句末标点离句首太近（如"好。"）时并到下一句
_MIN_PIECE = 5
_SOFT_CHARS = "，、, "

DEFAULT_OVERFLOW_HINT = "完整回复在 {agent}。"


def plain_speech(text: str) -> str:
    """去掉不该念出来的东西：代码块、链接、Markdown 记号。

    与 legacy 逐条对应，顺序也不能变：先去代码块，再把 `[文字](url)` 收成
    `文字`，再去裸 URL，最后删掉 ` ` * # 三种记号。反过来做会把代码块里的
    星号先删掉，导致后面的代码块正则匹配不上。
    """
    text = re.sub(r"```.*?(?:```|\Z)", "", text, flags=re.DOTALL)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", "", text)
    return text.translate(str.maketrans("", "", "`*#"))


class SpeechSegments:
    """把累计全文切成待朗读的句子。

    `speech_limit` / `overflow_hint` 从配置来；`agent_label` 用于填尾句里的
    Agent 名（如"完整回复在 DSH。"）。
    """

    def __init__(
        self,
        speech_limit: int = SPEECH_LIMIT,
        overflow_hint: str = DEFAULT_OVERFLOW_HINT,
        agent_label: str = "",
    ) -> None:
        self.speech_limit = int(speech_limit)
        self.overflow_hint = overflow_hint
        self.agent_label = agent_label
        self.spoken = ""
        self.limited = False

    def take(self, text: str, *, done: bool = False) -> list[str]:
        """返回这次新切出来的句子；没有新句子就返回空列表。

        `done=True` 表示全文已经到齐，此时把剩下的尾巴也切出来（否则半句话
        永远等不到句号，用户就听不到最后一段）。
        """
        if self.limited:
            return []
        text = plain_speech(text or "")
        # 累计全文必须以上次念到的内容开头；否则说明 Agent 改写了历史文本
        # （比如流式里把"我"改成"我想"），这时继续念会重复，直接放弃。
        if not text.startswith(self.spoken):
            return []
        self.limited = len(text) > self.speech_limit
        # 截断在 speech_limit：超出部分不念，尾句用 overflow_hint 代替
        pending = text[len(self.spoken):self.speech_limit]
        pieces: list[str] = []
        while pending:
            boundary = next(
                (m.end() for m in SENTENCE_END.finditer(pending) if m.end() >= _MIN_PIECE),
                None,
            )
            if len(pending) >= _SOFT_LIMIT and (boundary is None or boundary > _SOFT_LIMIT):
                split = max(pending.rfind(char, _SOFT_MIN, _SOFT_LIMIT) for char in _SOFT_CHARS)
                boundary = split + 1 if split >= 0 else _SOFT_LIMIT
            if boundary is None:
                # 还没到句末：除非全文已到齐或已截断，否则留着下次再说
                if not (done or self.limited):
                    break
                boundary = len(pending)
            piece, pending = pending[:boundary], pending[boundary:]
            self.spoken += piece
            if piece.strip():
                pieces.append(piece.strip())
        if self.limited:
            pieces.append(self._hint())
        return pieces

    def _hint(self) -> str:
        """尾句。配置里写错占位符时退回原文，不让一句提示把播报搞崩。"""
        try:
            return self.overflow_hint.format(agent=self.agent_label)
        except (KeyError, IndexError, ValueError):
            return self.overflow_hint
