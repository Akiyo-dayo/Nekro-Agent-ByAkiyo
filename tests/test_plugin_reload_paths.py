"""插件重载：声明名与目录名不同、子模块缓存、重载后插件类型

实测时「重载」gpt_image 返回 500：前端传声明名 `gpt_image`，目录是 `nekro_plugin_gpt_image`，
框架按目录名找不到；而且就算找到了，旧模块按声明名去摘也摘不掉，`import_module` 拿回的是缓存。
"""

import importlib
import sys
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, List, Tuple

import pytest

from nekro_agent.services.plugin.collector import PluginCollector


class _StubPlugin:
    """重载路径只用到这几个属性"""

    def __init__(self, module_name: str, module: ModuleType) -> None:
        self.module_name = module_name
        self.key = f"test.{module_name}"
        self.name = module_name
        self._module = module
        self._commands: List[Any] = []
        self.cleanup_method = None
        self.is_enabled = False


@pytest.fixture()
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    # 父目录名进模块路径（`<父目录>.<插件目录>`），每个用例用一个不会撞名的
    root = tmp_path / "root"
    packages_dir = root / f"pkgs_{uuid.uuid4().hex[:8]}"
    builtin_dir = root / f"builtin_{uuid.uuid4().hex[:8]}"
    workdir_dir = root / f"workdir_{uuid.uuid4().hex[:8]}"
    for directory in (packages_dir, builtin_dir, workdir_dir):
        directory.mkdir(parents=True)
        (directory / "__init__.py").write_text("", encoding="utf-8")

    plugin_dir = packages_dir / "nekro_plugin_demo"
    plugin_dir.mkdir()
    (plugin_dir / "__init__.py").write_text("from .impl import VALUE\n", encoding="utf-8")
    (plugin_dir / "impl.py").write_text("VALUE = 1\n", encoding="utf-8")

    monkeypatch.syspath_prepend(str(root))
    module_path = f"{packages_dir.name}.nekro_plugin_demo"
    module = importlib.import_module(module_path)
    assert module.VALUE == 1

    collector = PluginCollector.__new__(PluginCollector)
    collector.loaded_plugins = {}
    collector.loaded_module_names = {module_path}
    collector.failed_plugins = {}
    collector.builtin_plugin_dir = builtin_dir
    collector.workdir_plugin_dir = workdir_dir
    collector.packages_dir = packages_dir
    plugin = _StubPlugin("demo", module)
    collector.loaded_plugins[plugin.key] = plugin

    loads: List[Tuple[Path, bool, bool, Any]] = []

    async def fake_try_load(item_path: Path, is_builtin: bool = False, is_package: bool = False) -> bool:
        imported = importlib.import_module(f"{item_path.parent.parent.name}.{item_path.parent.name}")
        loads.append((item_path, is_builtin, is_package, imported.VALUE))
        return True

    monkeypatch.setattr(collector, "_try_load_plugin", fake_try_load)
    yield {"collector": collector, "plugin_dir": plugin_dir, "module_path": module_path, "loads": loads}
    for name in [name for name in sys.modules if name.startswith(packages_dir.name)]:
        sys.modules.pop(name, None)


async def test_reload_by_declared_name_finds_the_real_directory(layout: Dict[str, Any]) -> None:
    collector: PluginCollector = layout["collector"]

    await collector.reload_plugin_by_module_name("demo")

    loads = layout["loads"]
    assert len(loads) == 1
    path, _is_builtin, is_package, _value = loads[0]
    assert path == layout["plugin_dir"] / "__init__.py"
    # 云端插件重载后仍是云端插件，不被调用方的默认值改成本地插件
    assert is_package is True


async def test_reload_reruns_the_code_including_submodules(layout: Dict[str, Any]) -> None:
    collector: PluginCollector = layout["collector"]
    (layout["plugin_dir"] / "impl.py").write_text("VALUE = 2\n", encoding="utf-8")

    await collector.reload_plugin_by_module_name("demo")

    assert layout["loads"][0][3] == 2, "子模块没摘掉时这里拿到的还是旧值 1"
    assert layout["module_path"] not in collector.loaded_module_names


async def test_unknown_plugin_still_reports_not_found(layout: Dict[str, Any]) -> None:
    collector: PluginCollector = layout["collector"]

    with pytest.raises(ValueError, match="不存在"):
        await collector.reload_plugin_by_module_name("no_such_plugin")


async def test_reload_by_directory_name_reruns_the_code(layout: Dict[str, Any]) -> None:
    """插件市场按目录名（安装时建目录用的名字）重载，同样找得到已加载实例、摘掉旧模块"""
    collector: PluginCollector = layout["collector"]
    (layout["plugin_dir"] / "impl.py").write_text("VALUE = 22\n", encoding="utf-8")

    await collector.reload_plugin_by_module_name("nekro_plugin_demo", is_package=True)

    assert layout["loads"][0][3] == 22, "按目录名找不到已加载实例时，这里拿到的还是缓存里的旧值 1"
    assert layout["module_path"] not in collector.loaded_module_names


# ---------------------------------------------------------------------------
# 真实加载器：更新 / 删除云端插件，入口传目录名或声明名都要生效
# ---------------------------------------------------------------------------

_REAL_INIT = (
    "from nekro_agent.services.plugin.base import NekroPlugin\n"
    "from .impl import VALUE\n"
    "plugin = NekroPlugin(name='demo', module_name='demo', description='d', version='1', author='tester', url='')\n"
    "plugin.VALUE = VALUE\n"
)


class _FakePackageData:
    def __init__(self) -> None:
        self.removed: List[str] = []

    def remove_package(self, module_name: str) -> None:
        self.removed.append(module_name)


@pytest.fixture()
def real_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from nekro_agent.services.plugin import collector as collector_mod

    root = tmp_path / "root"
    packages_dir = root / f"pk_{uuid.uuid4().hex[:8]}"
    builtin_dir = root / f"bi_{uuid.uuid4().hex[:8]}"
    workdir_dir = root / f"wd_{uuid.uuid4().hex[:8]}"
    for directory in (packages_dir, builtin_dir, workdir_dir):
        directory.mkdir(parents=True)
        (directory / "__init__.py").write_text("", encoding="utf-8")
    plugin_dir = packages_dir / "nekro_plugin_demo"
    plugin_dir.mkdir()
    (plugin_dir / "__init__.py").write_text(_REAL_INIT, encoding="utf-8")
    (plugin_dir / "impl.py").write_text("VALUE = 1\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.setattr(collector_mod, "is_enabled_in_any_scope", lambda _key: False)
    monkeypatch.setattr(collector_mod, "build_subprocess_proxy_env", lambda _feature: {})

    pulled: List[Path] = []

    class _FakeGit:
        def __init__(self, repo_dir: Path) -> None:
            self._dir = Path(repo_dir)

        def pull(self, *_args: Any, **_kwargs: Any) -> None:
            # 模拟 git pull：拉下来的新代码长度与旧的不同，免得同一秒内改写时命中旧的字节码缓存
            pulled.append(self._dir)
            (self._dir / "impl.py").write_text("VALUE = 22\n", encoding="utf-8")

    class _FakeRepo:
        def __init__(self, repo_dir: Any) -> None:
            self.git = _FakeGit(repo_dir)

    monkeypatch.setattr(collector_mod.git, "Repo", _FakeRepo)

    collector = PluginCollector.__new__(PluginCollector)
    collector.loaded_plugins = {}
    collector.loaded_module_names = set()
    collector.failed_plugins = {}
    collector.builtin_plugin_dir = builtin_dir
    collector.workdir_plugin_dir = workdir_dir
    collector.packages_dir = packages_dir
    collector.package_data = _FakePackageData()  # type: ignore[assignment]
    yield {
        "collector": collector,
        "plugin_dir": plugin_dir,
        "module_path": f"{packages_dir.name}.nekro_plugin_demo",
        "pulled": pulled,
    }
    for name in [name for name in sys.modules if name.startswith(packages_dir.name)]:
        sys.modules.pop(name, None)


@pytest.mark.parametrize("entry_name", ["nekro_plugin_demo", "demo"], ids=["market_dir_name", "declared_name"])
async def test_update_package_runs_the_pulled_code(real_layout: Dict[str, Any], entry_name: str) -> None:
    """插件市场传目录名、插件管理页传声明名：都要 pull 到真实目录，并且重载后跑的是新代码"""
    collector: PluginCollector = real_layout["collector"]
    await collector._try_load_plugin(real_layout["plugin_dir"], is_package=True)  # noqa: SLF001
    before = collector.get_plugin("tester.demo")
    assert before is not None and before.VALUE == 1  # type: ignore[attr-defined]

    await collector.update_package(entry_name, auto_reload=True)

    assert real_layout["pulled"] == [real_layout["plugin_dir"]]
    after = collector.get_plugin("tester.demo")
    assert after is not None
    assert after is not before, "拿回的是缓存里的旧实例：git pull 下来的新代码没有执行"
    assert after.VALUE == 22  # type: ignore[attr-defined]
    assert after.is_package
    assert real_layout["module_path"] in collector.loaded_module_names


async def test_update_package_unknown_name_still_reports_not_found(real_layout: Dict[str, Any]) -> None:
    collector: PluginCollector = real_layout["collector"]
    await collector._try_load_plugin(real_layout["plugin_dir"], is_package=True)  # noqa: SLF001

    with pytest.raises(ValueError, match="不存在"):
        await collector.update_package("no_such_plugin", auto_reload=True)
    assert real_layout["pulled"] == []


@pytest.mark.parametrize("entry_name", ["nekro_plugin_demo", "demo"], ids=["market_dir_name", "declared_name"])
async def test_remove_package_unloads_the_plugin(real_layout: Dict[str, Any], entry_name: str) -> None:
    """删除后插件不能还留在内存里、旧模块也要从 `sys.modules` 摘掉；包信息按目录名删"""
    collector: PluginCollector = real_layout["collector"]
    await collector._try_load_plugin(real_layout["plugin_dir"], is_package=True)  # noqa: SLF001
    assert collector.get_plugin("tester.demo") is not None

    await collector.remove_package(entry_name)

    assert collector.get_plugin("tester.demo") is None
    assert real_layout["module_path"] not in sys.modules
    assert real_layout["module_path"] not in collector.loaded_module_names
    assert not real_layout["plugin_dir"].exists()
    assert collector.package_data.removed == ["nekro_plugin_demo"]  # type: ignore[attr-defined]


async def test_loading_an_already_loaded_import_path_reruns_the_code(real_layout: Dict[str, Any]) -> None:
    """调用方没摘旧模块就再加载同一导入路径：加载器自己先摘，新代码照样执行"""
    collector: PluginCollector = real_layout["collector"]
    await collector._try_load_plugin(real_layout["plugin_dir"], is_package=True)  # noqa: SLF001
    (real_layout["plugin_dir"] / "impl.py").write_text("VALUE = 22\n", encoding="utf-8")

    await collector._try_load_plugin(real_layout["plugin_dir"], is_package=True)  # noqa: SLF001

    plugin = collector.get_plugin("tester.demo")
    assert plugin is not None and plugin.VALUE == 22  # type: ignore[attr-defined]
