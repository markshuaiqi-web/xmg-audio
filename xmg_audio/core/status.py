"""状态总线：面板与 SSE 的唯一数据源。

从 `legacy/voice_bot.py` L161-L205 抽出，字段与语义保持一致——`plugin.js`（T09 已合入）
和 T17 的 Web UI 都按这套字段名读，改名字等于把已有集成打断。

为什么用"快照 + 订阅队列"而不是直接暴露字典：
面板每 400ms 拉一次、SSE 又要推，如果共用同一个可变字典，读的一方会在
`set_status` 改到一半时读到半新半旧的状态。所有读都返回深拷贝。
"""
from __future__ import annotations

import copy
import logging
import queue
import threading
import time
from collections.abc import Iterator
from typing import Any

_log = logging.getLogger("xmg.core.status")

__all__ = ["SUBSCRIBER_QUEUE_SIZE", "StatusStore"]

# 订阅者队列上限：SSE 客户端断网后没人消费，不设上限会把内存吃光
SUBSCRIBER_QUEUE_SIZE = 64
# 与 legacy 一致：对话记录留 8 条，任务留 12 条
_LINES_MAX = 8
_TASKS_MAX = 12

# 初始字段。与 legacy `_status` 逐项对齐
_INITIAL: dict[str, Any] = {
    "phase": "启动中",
    "detail": "",
    "heard": "",
    "saying": "",
    "voice": "",
    "engine": "",
    "stopped_at": "",
    "lines": [],
    "tasks": [],
}


class StatusStore:
    """线程安全的状态容器。

    `set_status(**kw)` 接受任意字段（与 legacy 一致，调用方想加什么就加什么），
    但会特殊处理三件事：`phase == "已停"` 记时间、`heard`/`saying` 追加对话记录、
    每次变更通知订阅者。
    """

    def __init__(self, initial: dict[str, Any] | None = None) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, Any] = copy.deepcopy(_INITIAL)
        # T08 新增：当前 Agent profile 名与显示名
        self._state["agent"] = ""
        self._state["agent_label"] = ""
        if initial:
            self._state.update(copy.deepcopy(initial))
        self._subscribers: list[queue.Queue[dict[str, Any]]] = []

    # ---------------------------------------------------------------- 写入

    def set_status(self, **kw: Any) -> dict[str, Any]:
        """更新状态并通知订阅者；返回更新后的快照。"""
        with self._lock:
            self._state.update(kw)
            if kw.get("phase") == "已停":
                self._state["stopped_at"] = time.strftime("%H:%M:%S")
            # heard / saying 非空时追加到对话记录（legacy 行为）
            if kw.get("heard"):
                self._append_line("你", kw["heard"])
            if kw.get("saying"):
                self._append_line("马维斯", kw["saying"])
            snapshot = copy.deepcopy(self._state)
            subscribers = list(self._subscribers)
        self._notify(subscribers, snapshot)
        return snapshot

    def _append_line(self, who: str, text: str) -> None:
        """追加一条对话记录，只留最近 8 条。调用方须持有 self._lock。"""
        lines = list(self._state.get("lines") or [])
        lines.append({"who": who, "text": text})
        self._state["lines"] = lines[-_LINES_MAX:]

    def task_add(self, text: str, bot: str = "computer", label: str = "") -> int:
        """记一条派出去的活，插到最前面，只留 12 条。

        `label` 是 T08 新增的显示名（"电脑Bot"/"浏览器Bot"），
        任务卡要求"bot 名用 task 自带的 label"，所以前端优先读 label、回落 bot。
        """
        task = {
            "task": text,
            "bot": bot,
            "label": label or _default_label(bot),
            "state": "进行中",
            "result": "",
            "at": time.strftime("%H:%M:%S"),
        }
        with self._lock:
            self._state["tasks"] = ([task] + list(self._state.get("tasks") or []))[:_TASKS_MAX]
            snapshot = copy.deepcopy(self._state)
            subscribers = list(self._subscribers)
        self._notify(subscribers, snapshot)
        return 0

    def task_done(self, result: str) -> None:
        """把最近一条任务标成完成。"""
        with self._lock:
            tasks = list(self._state.get("tasks") or [])
            if not tasks:
                return
            tasks[0] = {**tasks[0], "state": "完成", "result": result}
            self._state["tasks"] = tasks
            snapshot = copy.deepcopy(self._state)
            subscribers = list(self._subscribers)
        self._notify(subscribers, snapshot)

    def task_cancel(self) -> None:
        """把最近一条还在进行中的任务标成已取消；已完成的不动。"""
        with self._lock:
            tasks = list(self._state.get("tasks") or [])
            if not tasks or tasks[0].get("state") != "进行中":
                return
            tasks[0] = {**tasks[0], "state": "已取消"}
            self._state["tasks"] = tasks
            snapshot = copy.deepcopy(self._state)
            subscribers = list(self._subscribers)
        self._notify(subscribers, snapshot)

    # ---------------------------------------------------------------- 读取

    def snapshot(self) -> dict[str, Any]:
        """当前状态深拷贝。调用方随便改，不影响存储。"""
        with self._lock:
            return copy.deepcopy(self._state)

    @property
    def phase(self) -> str:
        with self._lock:
            return str(self._state.get("phase") or "")

    # ---------------------------------------------------------------- 订阅

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        """返回一个队列，之后每次状态变更都会收到一份快照（用于 SSE）。

        队列满了就丢**最旧的**：慢客户端看到的是稍晚的状态，但不会拖住 set_status，
        也不会让内存无限增长。
        """
        channel: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=SUBSCRIBER_QUEUE_SIZE)
        with self._lock:
            self._subscribers.append(channel)
        return channel

    def unsubscribe(self, channel: queue.Queue[dict[str, Any]]) -> None:
        """退订；重复退订不报错。"""
        with self._lock:
            try:
                self._subscribers.remove(channel)
            except ValueError:
                return

    def _notify(self, subscribers: list[queue.Queue[dict[str, Any]]], snapshot: dict[str, Any]) -> None:
        """在锁外投递：订阅者可能反过来读状态，锁内投递容易死锁。"""
        for channel in subscribers:
            try:
                channel.put_nowait(snapshot)
            except queue.Full:
                # 丢掉最旧的一条再放新的
                try:
                    channel.get_nowait()
                    channel.put_nowait(snapshot)
                except (queue.Empty, queue.Full):
                    _log.debug("订阅队列已满且无法腾位，跳过本次推送")

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)


def _default_label(bot: str) -> str:
    return "浏览器Bot" if bot == "browser" else "电脑Bot"


# 供测试与调用方迭代用的类型别名（SSE 端会用到）
Subscriber = Iterator[dict[str, Any]]
