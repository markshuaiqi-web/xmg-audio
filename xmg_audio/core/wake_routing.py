"""多唤醒词路由与用户声纹（W05）。

任务卡要求：
> 从已登记身份构建多词唤醒表。每个可唤醒身份至少一个专属词，可增加别名。
> 保存时处理空值、规范化、重复和跨身份同音冲突，近音给出提示与试听测试。
> 新增、修改、禁用和撤销时原子更新实际关键词识别器与路由映射。
> 重建失败保留旧版本并提示。通话中修改绑定或词表从下一次生效。
> 提供灵敏度和实际麦克风命中测试。声纹用于验证说话人，音色用于区分 Agent。

三条设计底线：

1. **唤醒词决定拨给谁**，不读任何全局「当前 Agent」。词 → 唯一身份 → 该身份的通道。
2. **未知词、歧义词、未就绪目标一律不拨号**——宁可没反应，也不能拨错。
3. 词表与路由**一起构建、一起生效**；任一步失败就保留上一份，不留下半套。
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..audio.wakeword_tool import (
    PhraseError,
    apply_keywords_atomic,
    conflicts_block_save,
    find_conflicts,
    phrase_key,
    warn_short,
)
from .identity import CALLABLE, IdentityStore

_log = logging.getLogger("xmg.core.wake_routing")

__all__ = [
    "WakePlan",
    "WakeRouter",
    "WakeTestResult",
    "build_wake_table",
    "validate_wake_words",
]

#: 最少字符数。少于这个数误唤醒率高，只提示不阻止（用户可能就是要短词）。
MIN_WORDS_CHARS = 4


@dataclass
class WakePlan:
    """一次「构建新词表」的结果。

    `ok=False` 时 `problems` 说明原因，且**旧词表未被改动**。
    """

    ok: bool = False
    words: list[str] = field(default_factory=list)
    routes: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    problems: dict[str, list[str]] = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "words": list(self.words),
            "routes": dict(self.routes),
            "warnings": list(self.warnings),
            "problems": {k: list(v) for k, v in self.problems.items()},
            "error": self.error,
        }


@dataclass
class WakeTestResult:
    """命中测试结果（不拨号）。"""

    matched: bool = False
    word: str = ""
    agent_id: str = ""
    agent_name: str = ""
    reason: str = ""
    candidates: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "matched": self.matched,
            "word": self.word,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "reason": self.reason,
            "candidates": list(self.candidates),
        }


def build_wake_table(
    identities: list[dict[str, Any]],
    *,
    channels: list[dict[str, Any]] | None = None,
    tokens_file: str | Path | None = None,
) -> WakePlan:
    """从身份列表构建「词 → 身份」路由表。

    只收**可唤醒**的身份：
    - `stage == 可通话` 且 `enabled`；
    - 不是 `tool_only`（仅工具的身份不能语音唤醒）；
    - 至少有一个非空唤醒词。

    检查项：空值、规范化后重复、跨身份同音、近音提示。
    """
    plan = WakePlan()
    routes: dict[str, str] = {}
    all_words: list[str] = []

    # `tool_only` 是**通道**属性（同一个通道可能被多个身份共用），
    # 所以要按 channel_id 去查，不能只看身份记录——身份上没有这个字段。
    channel_tool_only = {
        c.get("channel_id"): bool(c.get("tool_only")) for c in channels
    }
    for item in identities:
        agent_id = str(item.get("agent_id") or "")
        if not agent_id:
            continue
        if item.get("stage") != CALLABLE or not item.get("enabled", True):
            continue
        if item.get("tool_only") or channel_tool_only.get(item.get("channel_id") or "", False):
            continue
        words = [str(w).strip() for w in (item.get("wake_words") or []) if str(w).strip()]
        if not words:
            plan.warnings.append(
                f"「{item.get('name') or agent_id}」没有专属唤醒词，只能从 WebUI 拨号。"
            )
            continue
        for word in words:
            key = phrase_key(word)
            if not key:
                continue
            if key in routes and routes[key] != agent_id:
                plan.problems.setdefault("duplicate", []).append(
                    f"「{word}」同时属于「{routes[key]}」和「{agent_id}」"
                )
                continue
            routes[key] = agent_id
            all_words.append(word)
            hint = warn_short(word)
            if hint:
                plan.warnings.append(hint)

    plan.words = all_words
    plan.routes = routes

    if not routes:
        plan.error = "没有可唤醒的身份：先完成登记并验证，再设置唤醒词。"
        return plan

    # 拼音层面的同音/近音检查（识别器分不开的必须先拦）
    conflicts = find_conflicts(all_words, known=None)
    plan.problems.setdefault("duplicate", []).extend(conflicts.get("duplicate", []))
    plan.problems.setdefault("homophone", []).extend(conflicts.get("homophone", []))
    similar = list(conflicts.get("similar", []))

    if tokens_file is not None:
        checked = find_conflicts(all_words, known=_load_tokens(tokens_file))
        plan.problems.setdefault("token", []).extend(checked.get("token", []))
        similar.extend(checked.get("similar", []))

    plan.warnings.extend(similar)
    if conflicts_block_save(plan.problems):
        plan.error = "唤醒词冲突，未保存（旧词表保持不变）。"
        return plan

    plan.ok = True
    return plan


def _load_tokens(tokens_file: str | Path) -> set[str]:
    from ..audio.wakeword_tool import load_tokens

    try:
        return load_tokens(tokens_file)
    except OSError:
        _log.warning("读不到 tokens.txt：%s", tokens_file)
        return set()


def validate_wake_words(words: list[str], *, agent_id: str = "") -> dict[str, Any]:
    """校验一份候选词表（用于 WebUI 保存前的即时反馈）。"""
    cleaned = [str(w).strip() for w in words if str(w).strip()]
    problems = find_conflicts(cleaned)
    warnings = [warn_short(w) for w in cleaned]
    payload = {
        "ok": not conflicts_block_save(problems),
        "words": cleaned,
        "problems": problems,
        "warnings": [w for w in warnings if w],
        "agent_id": agent_id,
    }
    if not payload["ok"]:
        payload["error"] = "有重复或同音词，识别器无法区分。"
    return payload


class WakeRouter:
    """唤醒词路由 + 词表热更新。

    **不持有识别器本身**（识别器由音频前端持有），只负责：
    - 把命中词解析成身份（`resolve`）；
    - 构建并原子应用词表（`apply`）；
    - 命中测试（`test`，不拨号）。
    """

    def __init__(self, *, keywords_file: str | Path | None = None) -> None:
        self._lock = threading.Lock()
        self._routes: dict[str, str] = {}
        self._words: list[str] = []
        self._generation = 0
        self.keywords_file = Path(keywords_file).expanduser() if keywords_file else None

    # ---------------------------------------------------------------- 解析

    def resolve(self, word: str, cfg: Any = None) -> WakeTestResult:
        """命中词 → 身份。未知、歧义、未就绪都返回 `matched=False` 并说明原因。"""
        target = phrase_key(word)
        if not target:
            return WakeTestResult(reason="没有识别到唤醒词")

        store = IdentityStore()
        identities = store.identities(cfg)
        callable_ids = {
            i["agent_id"] for i in store.callable_identities(cfg)
        }

        hits = [
            i for i in identities
            if target in {phrase_key(w) for w in (i.get("wake_words") or [])}
        ]
        if not hits:
            return WakeTestResult(reason=f"「{word}」不是任何助手的唤醒词")
        if len(hits) > 1:
            return WakeTestResult(
                reason=f"「{word}」同时是 {len(hits)} 个助手的唤醒词，无法区分",
                candidates=[i["agent_id"] for i in hits],
            )
        identity = hits[0]
        if identity["agent_id"] not in callable_ids:
            return WakeTestResult(
                word=word,
                agent_id=identity["agent_id"],
                agent_name=identity.get("name", ""),
                reason=f"「{identity.get('name') or identity['agent_id']}」当前不可通话"
                       f"（{identity.get('stage')}）",
            )
        return WakeTestResult(
            matched=True,
            word=word,
            agent_id=identity["agent_id"],
            agent_name=identity.get("name", ""),
        )

    # ---------------------------------------------------------------- 应用

    def apply(self, cfg: Any = None, *, tokens_file: str | Path | None = None) -> WakePlan:
        """构建并应用新词表。

        顺序（任务卡「先构建新词表和路由，再一起生效，失败保留上一份」）：
        1. 构建 plan（纯内存，可能失败）；
        2. plan 失败 → 直接返回，**不动旧词表、不动旧路由**；
        3. 写词表文件（`apply_keywords_atomic` 内部先渲染再原子替换）；
        4. 只有文件写成功才切换内存路由。
        """
        store = IdentityStore()
        plan = build_wake_table(
            store.identities(cfg), channels=store.channels(cfg), tokens_file=tokens_file
        )
        if not plan.ok:
            return plan

        if self.keywords_file is not None:
            try:
                apply_keywords_atomic(plan.words, self.keywords_file, tokens_file=tokens_file)
            except (PhraseError, OSError) as exc:
                # 写文件失败：内存路由保持原样，旧词表也没变（原子写）
                plan.ok = False
                plan.error = f"写入词表失败，已保留旧版本：{exc}"
                return plan

        with self._lock:
            self._routes = dict(plan.routes)
            self._words = list(plan.words)
            self._generation += 1
        _log.info("唤醒表已更新（第 %d 版）：%d 个词", self._generation, len(plan.words))
        return plan

    @property
    def generation(self) -> int:
        """词表版本号。通话建立时记下它，用来判断「通话中改了词」。"""
        with self._lock:
            return self._generation

    @property
    def words(self) -> list[str]:
        with self._lock:
            return list(self._words)

    @property
    def routes(self) -> dict[str, str]:
        with self._lock:
            return dict(self._routes)

    # ---------------------------------------------------------------- 测试

    def test(self, word: str, cfg: Any = None) -> WakeTestResult:
        """试听测试：只解析路由，**绝不拨号**。"""
        return self.resolve(word, cfg)

    def conflicts_for(self, identity: dict[str, Any], cfg: Any = None) -> dict[str, Any]:
        """检查某个身份的词是否与别人冲突（保存前用）。"""
        store = IdentityStore()
        mine = [phrase_key(w) for w in (identity.get("wake_words") or [])]
        clashes: list[str] = []
        for other in store.identities(cfg):
            if other["agent_id"] == identity["agent_id"]:
                continue
            theirs = {phrase_key(w) for w in (other.get("wake_words") or [])}
            for word in mine:
                if word and word in theirs:
                    clashes.append(
                        f"「{word}」已属于「{other.get('name') or other['agent_id']}」"
                    )
        problems = find_conflicts(list(identity.get("wake_words") or []))
        return {
            "ok": not clashes and not conflicts_block_save(problems),
            "cross_agent": clashes,
            "problems": problems,
            "warnings": [warn_short(w) for w in (identity.get("wake_words") or []) if warn_short(w)],
        }
