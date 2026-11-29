"""内置插件「网页浏览」：看图前的能力判断、截图压缩与两种看图出口

这份用例守几条只有出事才看得见的边界：

1. **判错方向的代价不对称**：把能看图的模型判成看不了，只是多走一次视觉模型描述；反之，
   图片会被上游剥成占位文字，模型什么也看不到。所以异常一律回落成「看不了」。
2. **截图是外部内容**：压缩失败、路径不存在、给的是网址，都要给出人话，并且不能把配置里的
   地址、密钥带上；视觉模型的异常原文也不回给模型。
3. **提示词只写一种看图方法**：能看图时写 `look_at_screenshot`，不能时写 `describe_screenshot`，
   免得模型照着写出来的代码一调就报错。

图片夹具全部在内存里现造，不落任何固定路径；`convert_to_host_path` 换成直接映射到 `tmp_path`。
"""

from __future__ import annotations

import io
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from PIL import Image

import plugins.builtin.web_browser as web_browser
from nekro_agent.core.config import CoreConfig, ModelConfigGroup
from nekro_agent.services.agent.creator import ContentSegment
from nekro_agent.tools.untrusted_content import UntrustedToolResult

CHAT_KEY = "onebot_v11-inst1-group_123456"
CONTAINER_KEY = "container_web_browser_case"


class _Ctx:
    chat_key = CHAT_KEY
    container_key = CONTAINER_KEY
    adapter_key = "onebot_v11"


def _png_bytes(size: tuple[int, int] = (64, 48), mode: str = "RGB", color: Any = (200, 30, 30)) -> bytes:
    buffer = io.BytesIO()
    image = Image.new(mode, size, color) if mode != "P" else Image.new("RGBA", size, color)
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _noise_png(size: tuple[int, int]) -> bytes:
    """随机噪点：PNG 几乎压不动，逼着 `prepare_image` 走 JPEG 那条路"""
    image = Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def screenshots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """把沙盒路径映射到本用例的临时目录，截图文件就放在那里"""
    # `host_file_is_regular` 只认沙盒共享目录与上传目录下的文件，所以把上传目录也指到这里
    monkeypatch.setattr("nekro_agent.core.os_env.USER_UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(
        web_browser,
        "convert_to_host_path",
        lambda sandbox_path, chat_key, container_key=None: tmp_path / Path(str(sandbox_path)).name,
    )
    return tmp_path


@pytest.fixture
def sees_images(monkeypatch: pytest.MonkeyPatch) -> List[bool]:
    """`_iteration_model_sees_images` 的开关；返回的单元素列表可以在用例里改"""
    state = [True]

    async def _fake(_ctx: Any) -> bool:
        return state[0]

    monkeypatch.setattr(web_browser, "_iteration_model_sees_images", _fake)
    return state


# ---------------------------------------------------------------------------
# 插件声明
# ---------------------------------------------------------------------------


def test_plugin_is_sleepable_and_off_by_default() -> None:
    assert web_browser.plugin.key == "Akiyo_dayo.web_browser"
    assert web_browser.plugin.allow_sleep is True
    assert web_browser.plugin.sleep_brief.strip()
    assert web_browser.plugin.key not in CoreConfig.model_fields["PLUGIN_ENABLED"].default


def test_method_types_are_the_ones_the_host_expects() -> None:
    methods = {method.func.__name__: method for method in web_browser.plugin.sandbox_methods}

    assert methods["look_at_screenshot"].method_type is web_browser.SandboxMethodType.MULTIMODAL_AGENT
    assert methods["describe_screenshot"].method_type is web_browser.SandboxMethodType.AGENT


# ---------------------------------------------------------------------------
# 图片压缩
# ---------------------------------------------------------------------------


def test_a_small_png_keeps_its_format_and_size() -> None:
    data, image_type = web_browser.prepare_image(_png_bytes((64, 48)))

    assert image_type == "png"
    assert Image.open(io.BytesIO(data)).size == (64, 48)


def test_a_huge_noisy_png_is_scaled_and_converted_to_jpeg() -> None:
    data, image_type = web_browser.prepare_image(_noise_png((3000, 2000)))

    assert image_type == "jpeg"
    assert len(data) <= web_browser.MAX_IMAGE_BYTES
    assert max(Image.open(io.BytesIO(data)).size) <= web_browser.MAX_IMAGE_EDGE


def test_a_large_transparent_image_converts_to_jpeg() -> None:
    buffer = io.BytesIO()
    Image.frombytes("RGBA", (2000, 1600), os.urandom(2000 * 1600 * 4)).save(buffer, format="PNG")

    data, image_type = web_browser.prepare_image(buffer.getvalue())

    assert image_type == "jpeg"
    assert Image.open(io.BytesIO(data)).mode == "RGB"


def test_an_image_with_too_many_pixels_is_refused_before_decoding() -> None:
    """共享目录在沙盒里可写：刻意做大的图要在解码前挡掉，不能交给 Pillow 把宿主内存吃光"""
    buffer = io.BytesIO()
    Image.new("1", (5000, 4000)).save(buffer, format="PNG")  # 2000 万像素，压缩后只有几 KB

    with pytest.raises(ValueError, match="尺寸太大"):
        web_browser.prepare_image(buffer.getvalue())


def test_non_image_bytes_are_rejected() -> None:
    with pytest.raises(ValueError, match="不是图片"):
        web_browser.prepare_image(b"this is not an image" * 100)


# ---------------------------------------------------------------------------
# look_at_screenshot
# ---------------------------------------------------------------------------


async def test_images_reach_the_model_as_multimodal_content(
    screenshots: Path,
    sees_images: List[bool],
) -> None:
    (screenshots / "shot_01.png").write_bytes(_png_bytes())
    (screenshots / "shot_02.png").write_bytes(_png_bytes((32, 32)))

    result = await web_browser.look_at_screenshot(
        _Ctx(), ["/app/shared/browser/shot_01.png", "/app/shared/browser/shot_02.png"]
    )

    assert result["role"] == "user"
    content = result["content"]
    assert isinstance(content, list)
    text = "".join(part.get("text", "") for part in content if part["type"] == "text")
    assert web_browser.SCREENSHOT_NOTE in text
    image_parts = [part for part in content if part["type"] == "image_url"]
    assert len(image_parts) == 2
    assert all(part["image_url"]["url"].startswith("data:image/") for part in image_parts)


async def test_a_model_without_vision_is_told_to_use_the_description_method(
    screenshots: Path,
    sees_images: List[bool],
) -> None:
    sees_images[0] = False

    # 路径根本不存在：看不了图时连读都不该读，所以不能因此报错
    result = await web_browser.look_at_screenshot(_Ctx(), ["/app/shared/browser/missing.png"])

    assert result["role"] == "user"
    assert "image_url" not in str(result)
    assert "describe_screenshot" in str(result["content"])


@pytest.mark.parametrize(
    ("paths", "error", "match"),
    [
        ([], ValueError, "一次最多 3 张"),
        (["a.png", "b.png", "c.png", "d.png"], ValueError, "一次最多 3 张"),
        (["https://example.com/a.png"], ValueError, "不能直接给网址"),
        (["/app/shared/browser/missing.png"], FileNotFoundError, "截图文件不存在"),
    ],
)
async def test_bad_paths_are_refused_with_a_clear_reason(
    screenshots: Path,
    sees_images: List[bool],
    paths: List[str],
    error: type[Exception],
    match: str,
) -> None:
    with pytest.raises(error, match=match):
        await web_browser.look_at_screenshot(_Ctx(), paths)


async def test_a_file_that_is_not_an_image_is_refused(screenshots: Path, sees_images: List[bool]) -> None:
    (screenshots / "notes.png").write_bytes(b"not an image at all")

    with pytest.raises(ValueError, match="不是图片"):
        await web_browser.look_at_screenshot(_Ctx(), ["/app/shared/browser/notes.png"])


# ---------------------------------------------------------------------------
# 能力判断
# ---------------------------------------------------------------------------


async def test_a_broken_channel_counts_as_no_vision(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BrokenCtx:
        async def get_core_config(self) -> Any:
            raise ValueError("未找到关联的数据库聊天频道")

    assert await web_browser._iteration_model_sees_images(_BrokenCtx()) is False


async def test_a_group_that_declares_vision_means_the_model_sees_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group = ModelConfigGroup(CHAT_MODEL="vision-model", ENABLE_VISION=True)

    class _CtxWithConfig:
        async def get_core_config(self) -> Any:
            return SimpleNamespace()

    monkeypatch.setattr(web_browser, "resolve_primary_model_group", lambda *_a, **_k: group)

    assert await web_browser._iteration_model_sees_images(_CtxWithConfig()) is True


async def test_a_group_without_vision_means_the_model_needs_descriptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group = ModelConfigGroup(CHAT_MODEL="text-model", ENABLE_VISION=False)

    class _CtxWithConfig:
        async def get_core_config(self) -> Any:
            return SimpleNamespace()

    monkeypatch.setattr(web_browser, "resolve_primary_model_group", lambda *_a, **_k: group)

    assert await web_browser._iteration_model_sees_images(_CtxWithConfig()) is False


# ---------------------------------------------------------------------------
# describe_screenshot
# ---------------------------------------------------------------------------


def _install_vision_group(monkeypatch: pytest.MonkeyPatch, *, enable_vision: bool = True) -> None:
    group = ModelConfigGroup(
        CHAT_MODEL="vision-model",
        ENABLE_VISION=enable_vision,
    )
    monkeypatch.setattr(web_browser.core_config, "MODEL_GROUPS", {"vision": group})


@pytest.fixture
def platform_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    """频道属于平台方：运行时可见性判定直接放行（租户频道的用例见下面「租户可见性」一节）"""

    async def _platform(_ctx: Any) -> None:
        return None

    monkeypatch.setattr(web_browser, "_channel_tenant_id", _platform)


@pytest.fixture
def vision_model(monkeypatch: pytest.MonkeyPatch, platform_channel: None) -> str:
    _install_vision_group(monkeypatch)
    monkeypatch.setattr(
        web_browser.plugin,
        "get_config",
        lambda _cls: SimpleNamespace(VISION_MODEL="vision"),
    )
    return "vision"


async def test_the_description_comes_back_as_untrusted_text(
    screenshots: Path,
    vision_model: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (screenshots / "shot_01.png").write_bytes(_png_bytes())

    async def _fake_response(**_kwargs: Any) -> Any:
        return SimpleNamespace(response_content="页面顶部是导航，中间是一张猫的图片。")

    monkeypatch.setattr(web_browser, "gen_openai_chat_response", _fake_response)
    monkeypatch.setattr(web_browser, "usage_scope", lambda _ctx: _NullScope())
    monkeypatch.setattr(web_browser, "is_tenant_owned_group", lambda _group: False)

    result = await web_browser.describe_screenshot(_Ctx(), ["/app/shared/browser/shot_01.png"])

    assert isinstance(result, UntrustedToolResult)
    assert result.kind == "ScreenshotDescription"
    assert "猫" in result.body
    assert result.attrs == {"images": 1}


class _NullScope:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_args: Any) -> None:
        return None


@pytest.mark.parametrize(
    ("configured", "groups", "reason"),
    [
        ("", {}, "还没填"),
        ("absent", {}, "不存在"),
        (
            "not_chat",
            {"not_chat": ModelConfigGroup(CHAT_MODEL="m", MODEL_TYPE="embedding", ENABLE_VISION=True)},
            "不是聊天类型",
        ),
        ("blind", {"blind": ModelConfigGroup(CHAT_MODEL="m", ENABLE_VISION=False)}, "没有开启视觉"),
    ],
)
async def test_unusable_vision_groups_are_refused_before_reading_anything(
    screenshots: Path,
    platform_channel: None,
    monkeypatch: pytest.MonkeyPatch,
    configured: str,
    groups: Dict[str, ModelConfigGroup],
    reason: str,
) -> None:
    monkeypatch.setattr(
        web_browser.plugin,
        "get_config",
        lambda _cls: SimpleNamespace(VISION_MODEL=configured),
    )
    monkeypatch.setattr(web_browser.core_config, "MODEL_GROUPS", groups)

    with pytest.raises(ValueError) as caught:
        await web_browser.describe_screenshot(_Ctx(), ["/app/shared/browser/shot_01.png"])

    assert "没有可用的视觉模型" in str(caught.value)
    assert reason in str(caught.value)


async def test_an_upstream_failure_does_not_leak_its_text(
    screenshots: Path,
    vision_model: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (screenshots / "shot_01.png").write_bytes(_png_bytes())
    sentinel = "SENTINEL-upstream-error-text"

    async def _boom(**_kwargs: Any) -> Any:
        raise RuntimeError(f"{sentinel}: upstream said no")

    monkeypatch.setattr(web_browser, "gen_openai_chat_response", _boom)
    monkeypatch.setattr(web_browser, "usage_scope", lambda _ctx: _NullScope())
    monkeypatch.setattr(web_browser, "is_tenant_owned_group", lambda _group: False)

    with pytest.raises(RuntimeError) as caught:
        await web_browser.describe_screenshot(_Ctx(), ["/app/shared/browser/shot_01.png"])

    assert sentinel not in str(caught.value)
    assert "调用视觉模型失败" in str(caught.value)


# ---------------------------------------------------------------------------
# describe_screenshot：租户可见性（插件配置不走运行时的模型组闸门，这里自己再判一次）
# ---------------------------------------------------------------------------

PRIVATE_GROUP = "platform-private-vision"
TENANT_ID = 7


@pytest.fixture
def tenant_vision(monkeypatch: pytest.MonkeyPatch, screenshots: Path) -> Dict[str, Any]:
    """租户频道、`VISION_MODEL` 沿用平台方的私有视觉组；记下有没有真的发请求"""
    (screenshots / "shot_01.png").write_bytes(_png_bytes())
    monkeypatch.setattr(
        web_browser.core_config,
        "MODEL_GROUPS",
        {PRIVATE_GROUP: ModelConfigGroup(CHAT_MODEL="vision-model", ENABLE_VISION=True)},
    )
    monkeypatch.setattr(web_browser.plugin, "get_config", lambda _cls: SimpleNamespace(VISION_MODEL=PRIVATE_GROUP))

    async def _tenant(_ctx: Any) -> int:
        return TENANT_ID

    monkeypatch.setattr(web_browser, "_channel_tenant_id", _tenant)
    state: Dict[str, Any] = {"requests": 0, "looked_up": []}

    async def _fake_response(**_kwargs: Any) -> Any:
        state["requests"] += 1
        return SimpleNamespace(response_content="一张表单")

    monkeypatch.setattr(web_browser, "gen_openai_chat_response", _fake_response)
    monkeypatch.setattr(web_browser, "usage_scope", lambda _ctx: _NullScope())
    monkeypatch.setattr(web_browser, "is_tenant_owned_group", lambda _group: False)
    return state


def _visible_groups(monkeypatch: pytest.MonkeyPatch, state: Dict[str, Any], row: Any) -> None:
    from nekro_agent.schemas.errors import ModelGroupNotFoundError
    from nekro_agent.services import model_group_service

    async def _get_visible_group(name: str, identity: Any) -> Any:
        state["looked_up"].append((name, identity.tenant_id))
        if row is None:
            raise ModelGroupNotFoundError(name)
        return row

    monkeypatch.setattr(model_group_service, "get_visible_group", _get_visible_group)


async def test_a_group_the_tenant_cannot_see_is_refused_without_a_request(
    monkeypatch: pytest.MonkeyPatch, tenant_vision: Dict[str, Any]
) -> None:
    _visible_groups(monkeypatch, tenant_vision, None)

    with pytest.raises(ValueError) as caught:
        await web_browser.describe_screenshot(_Ctx(), ["/app/shared/browser/shot_01.png"])

    assert "没有可用的视觉模型" in str(caught.value)
    # 看不到与不存在同一句话，不带组名
    assert PRIVATE_GROUP not in str(caught.value)
    assert tenant_vision["looked_up"] == [(PRIVATE_GROUP, TENANT_ID)]
    assert tenant_vision["requests"] == 0


async def test_a_tenant_group_whose_endpoint_is_refused_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tenant_vision: Dict[str, Any]
) -> None:
    from nekro_agent.schemas.errors import ValidationError
    from nekro_agent.services import model_group_service

    _visible_groups(
        monkeypatch, tenant_vision, SimpleNamespace(is_platform_owned=False, base_url="http://x", chat_proxy="")
    )

    async def _refuse(*_args: Any) -> None:
        raise ValidationError("内网地址")

    monkeypatch.setattr(model_group_service, "assert_outbound_urls_allowed", _refuse)

    with pytest.raises(ValueError, match="出站防护") as caught:
        await web_browser.describe_screenshot(_Ctx(), ["/app/shared/browser/shot_01.png"])
    assert "没有可用的视觉模型" in str(caught.value)
    assert tenant_vision["requests"] == 0


async def test_a_shared_platform_group_still_works_for_a_tenant(
    monkeypatch: pytest.MonkeyPatch, tenant_vision: Dict[str, Any]
) -> None:
    _visible_groups(monkeypatch, tenant_vision, SimpleNamespace(is_platform_owned=True))

    result = await web_browser.describe_screenshot(_Ctx(), ["/app/shared/browser/shot_01.png"])

    assert "一张表单" in result.body
    assert tenant_vision["requests"] == 1


async def test_a_temporarily_degraded_vision_group_is_not_used(
    monkeypatch: pytest.MonkeyPatch, tenant_vision: Dict[str, Any]
) -> None:
    """与看主模型组同一个口径（`supports_vision`）：上游拒图被临时降级的组不再拿来描述截图"""
    _visible_groups(monkeypatch, tenant_vision, SimpleNamespace(is_platform_owned=True))
    monkeypatch.setattr(web_browser, "supports_vision", lambda _group: False)

    with pytest.raises(ValueError, match="没有开启视觉"):
        await web_browser.describe_screenshot(_Ctx(), ["/app/shared/browser/shot_01.png"])
    assert tenant_vision["requests"] == 0


async def test_the_channel_tenant_is_looked_up_through_its_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    channel = SimpleNamespace(adapter_key="onebot_v11", instance_key="inst1")
    queries: List[Dict[str, Any]] = []

    class _Query:
        async def first(self) -> Any:
            return SimpleNamespace(tenant_id=TENANT_ID)

    def _filter(**kwargs: Any) -> _Query:
        queries.append(kwargs)
        return _Query()

    # 反查链在 `model_group_service.resolve_channel_tenant_id`，函数里按模块属性取模型类
    monkeypatch.setattr("nekro_agent.models.db_adapter_instance.DBAdapterInstance", SimpleNamespace(filter=_filter))

    bound = SimpleNamespace(chat_key=CHAT_KEY, db_chat_channel=channel)
    assert await web_browser._channel_tenant_id(bound) == TENANT_ID
    # 必须带上适配器：不同适配器下可以有同名实例
    assert queries == [{"adapter_key": "onebot_v11", "instance_key": "inst1"}]

    # 没绑实例的频道属于平台方
    unbound = SimpleNamespace(adapter_key="onebot_v11", instance_key="")
    assert await web_browser._channel_tenant_id(SimpleNamespace(chat_key=CHAT_KEY, db_chat_channel=unbound)) is None


async def test_a_missing_channel_is_not_treated_as_the_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("nekro_agent.models.db_chat_channel.DBChatChannel", SimpleNamespace(get_or_none=_none))

    with pytest.raises(ValueError, match="找不到当前聊天频道"):
        await web_browser._channel_tenant_id(SimpleNamespace(chat_key=CHAT_KEY, db_chat_channel=None))


# ---------------------------------------------------------------------------
# 提示词
# ---------------------------------------------------------------------------


async def test_the_prompt_carries_the_one_image_method_this_model_can_use(sees_images: List[bool]) -> None:
    sees_images[0] = True
    seeing = await web_browser.web_browser_usage(_Ctx())
    sees_images[0] = False
    blind = await web_browser.web_browser_usage(_Ctx())

    assert "look_at_screenshot" in seeing
    assert "describe_screenshot" not in seeing
    assert "describe_screenshot" in blind
    assert "look_at_screenshot" not in blind
    for text in (seeing, blind):
        assert "send_msg_forward" in text
        assert "view_str_content" in text
        # 实测时模型 14 轮一次没看图：问外观的情况必须写成「先看图」，不能只劝它省 token
        assert "必须先看图再回答" in text
        assert "颜色" in text
        # 这条规则放在注入段最前面、加粗，而且排在看图方法那一行之前
        first_rule = text.splitlines()[1]
        assert first_rule.startswith("**必须先看图再回答")
        assert first_rule.endswith("**")
        method = "look_at_screenshot(" if text is seeing else "describe_screenshot("
        assert text.index("必须先看图再回答") < text.index(method)


@pytest.mark.parametrize("mode", ["intent", "confirm"])
async def test_the_submit_hint_reports_the_result_from_the_notes(
    monkeypatch: pytest.MonkeyPatch, sees_images: List[bool], mode: str
) -> None:
    """按钮点下去之后沙盒不再抛错：结果截图截不成时 `v.screenshot` 是空串，「已提交、不要重新提交」在 `v.notes` 里。

    提示词要让模型先看 notes / summary 并如实转告，截图为空时不发图、不重提，下一段代码再 look()。
    """
    config = SimpleNamespace(
        VISION_MODEL="default", SUBMIT_MODE=mode, SUBMIT_REQUESTS_PER_HOUR=5, SUBMIT_CONFIRM_MINUTES=10
    )
    monkeypatch.setattr(web_browser.plugin, "get_config", lambda _cls: config)

    text = await web_browser.web_browser_usage(_Ctx())

    submit_lines = [line for line in text.splitlines() if line.startswith("- 提交")]
    assert len(submit_lines) == 1
    line = submit_lines[0]
    for needle in ("print(v.summary())", "v.notes", "如实告诉用户", "不要重新提交", "resume_session().look()"):
        assert needle in line, needle
    # 只在截图不为空时发图；提交返回值要赋给 v，后面的 v.summary() 才有对象可用
    assert "`v.screenshot` 不为空才" in line
    assert "v = resume_session().submit()" in line
    assert "把 `v.screenshot` 发给用户作为结果。" not in line
    # 通用规则里的 notes 也覆盖会话的返回值，不只是 snapshot 的 page
    assert "`page.notes` / `v.notes` 里的提示要如实告诉用户" in text


def test_the_sleep_brief_routes_screenshot_follow_ups_to_activation() -> None:
    """休眠时模型只看得到这一句：追问截图里的颜色、布局时也得知道要先激活"""
    brief = web_browser.plugin.sleep_brief
    assert "截图" in brief
    assert "颜色" in brief


def test_the_prompt_stays_short_enough_to_pay_every_round() -> None:
    # 40 行以内是任务书对这段注入的硬要求：它随每一轮请求发出
    import inspect

    source = inspect.getsource(web_browser.web_browser_usage)
    assert len(source.splitlines()) <= 44


def test_an_image_part_is_what_the_host_reads_back() -> None:
    """`ContentSegment.image_content_from_bytes` 的输出形状变了，`look_at_screenshot` 会被整段剥掉"""
    part = ContentSegment.image_content_from_bytes(b"xx", "png")

    assert part["type"] == "image_url"
    assert part["image_url"]["url"].startswith("data:image/png;base64,")
