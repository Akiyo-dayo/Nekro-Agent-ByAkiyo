"""批量操作段落的操作日志：范围、选择方式、是否预演都要记下来

记忆没有单独的审计表，这几行日志就是事后回答「谁、在什么范围里、按什么条件、动了哪些段落」
的唯一依据。预演与「真执行但一条都没改到」不能写成同一行；真删之后库里查不到是哪些行了，
被删段落的 ID 要留在日志里。
"""

from __future__ import annotations

from typing import Any

import pytest

from nekro_agent.routers import memory_admin
from nekro_agent.schemas.memory_admin import BulkParagraphsRequest, BulkSelection, ParagraphFilterSelection
from nekro_agent.services.memory.admin_service import BulkResult, HardDeleteReport
from nekro_agent.services.memory.instance_scope import AdminMemoryScope
from tests.test_memory_admin_workspace_scope import (  # noqa: F401 - `world` 是固件，按名字注入
    ACME,
    ADAPTER,
    World,
    _platform,
    _tenant,
    world,
)


class _RecordingLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def _record(self, level: str, message: Any) -> None:
        self.records.append((level, str(message)))

    def debug(self, message: Any, *_args: Any, **_kwargs: Any) -> None:
        self._record("debug", message)

    def info(self, message: Any, *_args: Any, **_kwargs: Any) -> None:
        self._record("info", message)

    def warning(self, message: Any, *_args: Any, **_kwargs: Any) -> None:
        self._record("warning", message)

    def error(self, message: Any, *_args: Any, **_kwargs: Any) -> None:
        self._record("error", message)

    def bulk_lines(self) -> list[tuple[str, str]]:
        return [(level, message) for level, message in self.records if message.startswith("记忆批量")]


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> _RecordingLogger:
    recording = _RecordingLogger()
    monkeypatch.setattr(memory_admin, "logger", recording)
    return recording


async def test_dry_run_in_a_workspace_scope_records_scope_and_filter(
    world: World,  # noqa: F811
    recorder: _RecordingLogger,
) -> None:
    workspace_id = world.workspaces["acme"]
    await memory_admin.bulk_paragraphs(
        body=BulkParagraphsRequest(
            selection=BulkSelection(
                filter=ParagraphFilterSelection(q="要找的词", knowledge_type="fact", page=3, sort="time"),
            ),
            action="delete",
            dry_run=True,
        ),
        workspace_id=workspace_id,
        _current_user=_tenant(ACME),
    )

    [(level, line)] = recorder.bulk_lines()
    assert level == "info"
    assert "mode=预演" in line
    assert "dry_run=True" in line
    assert "operator=tenant-1" in line
    assert "action=delete" in line
    assert f"workspace_id={workspace_id}" in line
    assert "workspace_authorized=True" in line
    assert '"q": "要找的词"' in line
    assert '"knowledge_type": "fact"' in line
    # 分页与排序不影响选中哪些行，不记
    assert '"page"' not in line
    assert '"sort"' not in line
    assert "affected=0" in line


async def test_execution_by_ids_is_told_apart_from_a_dry_run(
    world: World,  # noqa: F811
    recorder: _RecordingLogger,
) -> None:
    target = world.rows["acme_ws_own"]
    await memory_admin.bulk_paragraphs(
        body=BulkParagraphsRequest(
            selection=BulkSelection(ids=[target.id]),
            action="freeze",
            expected_count=1,
        ),
        instance_key="acme1",
        adapter_key=ADAPTER,
        _current_user=_tenant(ACME),
    )

    [(level, line)] = recorder.bulk_lines()
    assert level == "info"
    assert "mode=执行" in line
    assert "dry_run=False" in line
    assert "instance_key='acme1'" in line
    assert "workspace_authorized=False" in line
    assert f"ids(count=1, head=[{target.id}])" in line
    assert "expected_count=1" in line
    assert "affected=1" in line


async def test_a_long_id_list_is_sampled(world: World, recorder: _RecordingLogger) -> None:  # noqa: F811
    await memory_admin.bulk_paragraphs(
        body=BulkParagraphsRequest(
            selection=BulkSelection(ids=list(range(1, 31))),
            action="freeze",
            dry_run=True,
        ),
        _current_user=_platform(),
    )

    [(_level, line)] = recorder.bulk_lines()
    assert "ids(count=30, head=[1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,…])" in line


def test_hard_delete_logs_every_deleted_id_as_ranges(recorder: _RecordingLogger) -> None:
    result = BulkResult(
        matched=6,
        affected=6,
        cascade=HardDeleteReport(paragraphs=6, persons=2, relations=1, reinforcement_logs=4),
        matched_ids=[9, 1, 2, 3, 7, 10],
    )
    memory_admin._log_bulk_operation(  # noqa: SLF001
        _platform(),
        BulkParagraphsRequest(selection=BulkSelection(ids=[1, 2, 3, 7, 9, 10]), action="hard_delete", expected_count=6),
        AdminMemoryScope.platform_all(),
        result,
        scope_params={"instance_key": "", "adapter_key": "", "domain": "self", "group_id": None, "workspace_id": None},
    )

    levels = [level for level, _line in recorder.bulk_lines()]
    assert levels == ["info", "warning"]
    info_line = recorder.bulk_lines()[0][1]
    assert "cascade=(paragraphs=6, relations=1, persons=2" in info_line
    assert "reinforcement_logs=4" in info_line
    warning_line = recorder.bulk_lines()[1][1]
    assert "count=6" in warning_line
    assert "paragraph_ids=1-3,7,9-10" in warning_line


def test_a_hard_delete_dry_run_logs_no_deletion(recorder: _RecordingLogger) -> None:
    memory_admin._log_bulk_operation(  # noqa: SLF001
        _platform(),
        BulkParagraphsRequest(selection=BulkSelection(ids=[1]), action="hard_delete", dry_run=True),
        AdminMemoryScope.platform_all(),
        BulkResult(matched=1, affected=0, cascade=HardDeleteReport(paragraphs=1), matched_ids=[1]),
        scope_params={"instance_key": "", "adapter_key": "", "domain": "self", "group_id": None, "workspace_id": None},
    )

    assert [level for level, _line in recorder.bulk_lines()] == ["info"]
    assert "mode=预演" in recorder.bulk_lines()[0][1]


@pytest.mark.parametrize(
    ("ids", "expected"),
    [([], ""), ([5], "5"), ([3, 1, 2], "1-3"), ([1, 1, 2, 4], "1-2,4"), ([10, 12, 11, 20], "10-12,20")],
)
def test_id_ranges(ids: list[int], expected: str) -> None:
    assert memory_admin._id_ranges(ids) == expected  # noqa: SLF001
