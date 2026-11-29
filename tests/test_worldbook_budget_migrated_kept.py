"""世界书预算迁移标记留在配置文件里，回滚到旧版时不重跑迁移

旧版（fork-v0.4.7）启动时只有读到 `WORLDBOOK_BUDGET_MIGRATED: true` 才跳过世界书预算迁移；
跳不过就把全局预算改回 100% / 2400。本版不再读它，但每次落盘都要写着 true，并且它是系统维护的
隐藏项，租户既读不到也改不了。
"""

from pathlib import Path

import pytest
import yaml

from nekro_agent.core.config import CoreConfig
from nekro_agent.routers.config import PLATFORM_ONLY_SYSTEM_CONFIG_KEYS, _is_platform_only_config


def test_flag_defaults_to_true_and_survives_a_dump(tmp_path: Path) -> None:
    data = CoreConfig().model_dump()
    data.pop("WORLDBOOK_BUDGET_MIGRATED", None)
    data.update({"WORLDBOOK_MAX_CHARS": 1200, "WORLDBOOK_BUDGET_PERCENT": 25, "WORLDBOOK_BUDGET_CAP_TOKENS": 0})
    path = tmp_path / "nekro-agent.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    dumped = CoreConfig.load_from_path(path).model_dump()

    assert dumped["WORLDBOOK_BUDGET_MIGRATED"] is True
    assert "WORLDBOOK_MAX_CHARS" not in dumped
    assert (dumped["WORLDBOOK_BUDGET_PERCENT"], dumped["WORLDBOOK_BUDGET_CAP_TOKENS"]) == (25, 0)


@pytest.mark.parametrize("stored", [True, False])
def test_flag_from_an_old_file_is_written_as_true(tmp_path: Path, stored: bool) -> None:
    """本版的预算字段已是迁移后的形态：旧文件里写着 false 也记成 true，回滚时旧版才会跳过迁移"""
    data = CoreConfig().model_dump()
    data["WORLDBOOK_BUDGET_MIGRATED"] = stored
    path = tmp_path / "nekro-agent.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    assert CoreConfig.load_from_path(path).model_dump()["WORLDBOOK_BUDGET_MIGRATED"] is True


def test_flag_is_hidden_and_platform_only() -> None:
    extra = CoreConfig.model_fields["WORLDBOOK_BUDGET_MIGRATED"].json_schema_extra
    assert isinstance(extra, dict) and extra.get("is_hidden") is True
    assert "WORLDBOOK_BUDGET_MIGRATED" in PLATFORM_ONLY_SYSTEM_CONFIG_KEYS
    assert _is_platform_only_config("system", "WORLDBOOK_BUDGET_MIGRATED")
