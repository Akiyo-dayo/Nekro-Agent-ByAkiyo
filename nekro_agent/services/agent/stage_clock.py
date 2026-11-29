"""一轮提示词组装的分段计时

首个 LLM 请求发出前要先组装提示词：读配置、酒馆、适配器信息、插件注入、好感、世界书、
历史与记忆。实测时这段空等 7 ~ 9 秒，但 INFO 日志里看不出花在哪一段。

用法：`build_round_prompt` 开头 `start()`，各段结束时 `mark("名字")`，结束时取
`summary()` 打一行 INFO。深处的代码（例如记忆召回）不需要把计时器一路传下去，直接
`mark(...)` 即可：没有 `start()` 过的上下文里 `mark` 是空操作，预览、测试替身都不受影响。

计时器放在 contextvar 里，每个 asyncio 任务各有一份，并发的几轮互不串。
"""

import time
from contextvars import ContextVar
from typing import List, Optional, Set, Tuple

# 短于这个值的段不写进日志：一行里全是 0.00s 反而看不出重点
_MIN_SHOWN_SECONDS = 0.05


class StageClock:
    def __init__(self) -> None:
        self._started = time.perf_counter()
        self._last = self._started
        self.stages: List[Tuple[str, float]] = []
        # 段内明细（例如某个插件的注入单独花了多久）：只展示，不移动分段的起点
        self.details: List[Tuple[str, float]] = []
        # 再短也要写进日志的段名（例如「用上了记忆预取」：等得越短越说明省下了，不能被过滤掉）
        self._always_shown: Set[str] = set()

    def mark(self, name: str, *, always_show: bool = False) -> None:
        now = time.perf_counter()
        self.stages.append((name, now - self._last))
        self._last = now
        if always_show:
            self._always_shown.add(name)

    def note(self, name: str, seconds: float) -> None:
        self.details.append((name, seconds))

    @property
    def total(self) -> float:
        return self._last - self._started

    def summary(self) -> str:
        shown = [
            f"{name} {seconds:.2f}s"
            for name, seconds in self.stages
            if seconds >= _MIN_SHOWN_SECONDS or name in self._always_shown
        ]
        detail = "，".join(shown) if shown else "各段都很快"
        slow_details = [f"{name} {seconds:.2f}s" for name, seconds in self.details if seconds >= _MIN_SHOWN_SECONDS]
        if slow_details:
            detail += f"（其中 {'，'.join(slow_details)}）"
        return f"共 {self.total:.2f}s：{detail}"


_current: ContextVar[Optional[StageClock]] = ContextVar("round_prompt_stage_clock", default=None)


def start() -> StageClock:
    """开始一轮计时，返回计时器本身（调用方结束时取 `summary()`）"""
    clock = StageClock()
    _current.set(clock)
    return clock


def mark(name: str, *, always_show: bool = False) -> None:
    """记下「从上一个点到现在」这一段；当前上下文没有在计时就什么都不做

    `always_show=True` 时这一段再短也写进 `summary()`。
    """
    clock = _current.get()
    if clock is not None:
        clock.mark(name, always_show=always_show)


def note(name: str, seconds: float) -> None:
    """记一条段内明细；当前上下文没有在计时就什么都不做"""
    clock = _current.get()
    if clock is not None:
        clock.note(name, seconds)


def stop() -> None:
    _current.set(None)
