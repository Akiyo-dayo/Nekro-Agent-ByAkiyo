"""提示词组装分段计时：只在真实一轮里计，深处直接 mark，不串轮"""

import asyncio
from typing import List

import pytest

from nekro_agent.services.agent import stage_clock


@pytest.fixture()
def fake_time(monkeypatch: pytest.MonkeyPatch) -> List[float]:
    now = [100.0]
    monkeypatch.setattr(stage_clock.time, "perf_counter", lambda: now[0])
    return now


def test_marks_split_the_round_into_stages(fake_time: List[float]) -> None:
    clock = stage_clock.start()
    try:
        fake_time[0] += 0.01
        stage_clock.mark("配置与人设")
        fake_time[0] += 2.5
        stage_clock.mark("记忆筛选")
        stage_clock.note("插件 web_browser", 0.4)
        stage_clock.note("插件 basic", 0.001)
    finally:
        stage_clock.stop()

    summary = clock.summary()
    assert summary.startswith("共 2.51s")
    assert "记忆筛选 2.50s" in summary
    assert "插件 web_browser 0.40s" in summary
    # 太短的段与明细不写，免得一行里全是 0.00s
    assert "配置与人设" not in summary
    assert "basic" not in summary


def test_mark_outside_a_round_is_a_no_op() -> None:
    stage_clock.stop()
    # 迭代时的增量历史渲染、预览都会走到 mark：没有 start 过就不能报错
    stage_clock.mark("记忆检索")
    stage_clock.note("插件 x", 1.0)


def test_concurrent_rounds_do_not_share_a_clock(fake_time: List[float]) -> None:
    async def one_round(name: str) -> stage_clock.StageClock:
        clock = stage_clock.start()
        await asyncio.sleep(0)
        stage_clock.mark(name)
        return clock

    async def both() -> List[stage_clock.StageClock]:
        return list(await asyncio.gather(one_round("甲"), one_round("乙")))

    first, second = asyncio.run(both())
    assert [name for name, _ in first.stages] == ["甲"]
    assert [name for name, _ in second.stages] == ["乙"]
