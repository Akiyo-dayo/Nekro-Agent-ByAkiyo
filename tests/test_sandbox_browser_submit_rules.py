"""沙盒浏览器的提交判定补充用例：老站常见的两种「提交」写法，以及每次加载都变的隐藏字段

1. `<input type=button value="提交">` 和 `<a href="#" onclick="doSubmit()">提交</a>` 都是提交类按钮，
   要先 `prepare_submit`；输入框占位文字里有「提交」、指向别的网址的真链接照旧不算。
2. 确认流程必然跨两次执行：恢复会话时页面重新加载，CSRF 令牌、问卷开始时间戳这类隐藏值换了，
   确认过的提交仍然算同一份；可见字段的值变了照旧拒绝。

夹具与假 Playwright 复用 `test_sandbox_browser_interact`。
"""

# 夹具从另一份用例导入、再按参数名注入，参数名与导入名相同是 pytest 的用法
# ruff: noqa: F811

from __future__ import annotations

import itertools
from typing import Any, Dict, List, Optional

import pytest

from tests.test_sandbox_browser_interact import (  # noqa: F401 - 夹具按名字注入
    PAGE_URL,
    FakePage,
    consumed,
    el,
    form_page_elements,
    interact,
    js,
    nb,
    new_run,
    rules,
)

# ---------------------------------------------------------------------------
# input[type=button] 与 href="#"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("label", ["提交", "同意并继续", "立即支付", "Accept all"])
@pytest.mark.parametrize("input_type", ["button", "reset"])
def test_an_input_button_with_submit_words_is_a_submit(rules: Any, label: str, input_type: str) -> None:
    """和同样文字的 `<button type=button>` 一个口径"""
    assert rules.classify(el("#x", "input", type=input_type, label=label)) == rules.KIND_SUBMIT
    assert rules.classify(el("#x", "button", type="button", label=label)) == rules.KIND_SUBMIT


@pytest.mark.parametrize(
    ("descriptor", "kind"),
    [
        # 输入框、勾选框、下拉框的文字里有「提交」也不是按钮
        (el("#q", "input", type="text", label="提交前请填写姓名"), "input"),
        (el("#c", "input", type="checkbox", label="同意条款"), "check"),
        (el("#s", "select", label="确认方式"), "select"),
        # 普通的 input 按钮
        (el("#m", "input", type="button", label="展开说明"), "button"),
    ],
)
def test_other_inputs_are_not_judged_by_their_text(rules: Any, descriptor: Dict[str, Any], kind: str) -> None:
    assert rules.classify(descriptor) == kind


def test_an_input_button_that_submits_needs_prepare_submit(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakePage([el("#pay", "input", type="button", label="立即支付", in_form=True)])
    new_run(interact, monkeypatch, page)
    session = nb.open_session(PAGE_URL)
    session.look()

    with pytest.raises(nb.BrowserError, match="prepare_submit"):
        session.click(1)
    assert ("click", "#pay", None) not in page.calls


@pytest.mark.parametrize("label", ["提交", "立即支付", "同意"])
def test_a_hash_only_link_with_submit_words_is_a_submit(rules: Any, label: str) -> None:
    """页面描述里 `<a href="#">` 的 href 是「当前页地址#」：点它跑的是页面脚本，不是打开别的地址"""
    assert rules.classify(el("#a", "a", label=label, href=PAGE_URL + "#")) == rules.KIND_SUBMIT
    same_page = dict(el("#a", "a", label=label, href=PAGE_URL), same_page_anchor=True)
    assert rules.classify(same_page) == rules.KIND_SUBMIT


def test_real_links_and_plain_hash_links_stay_links(rules: Any) -> None:
    assert rules.classify(el("#a", "a", label="提交指南", href="https://other.example.com/guide")) == rules.KIND_LINK
    assert rules.classify(el("#a", "a", label="返回顶部", href=PAGE_URL + "#")) == rules.KIND_LINK


def test_the_page_description_reads_the_raw_href(js: Any) -> None:
    """`el.href` 补成绝对地址后片段可能是空串，判同页锚点要看原始属性"""
    assert "getAttribute('href')" in js.DESCRIBE
    assert "rawHref.startsWith('#')" in js.DESCRIBE


# ---------------------------------------------------------------------------
# 每次加载都变的隐藏字段
# ---------------------------------------------------------------------------

_LOADS = itertools.count(1)


class _TokenPage(FakePage):
    """每次加载（每个新的假页面）给表单一个新的 CSRF 隐藏值"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.token = f"masked-token-{next(_LOADS)}"

    def plan(self, selector: str) -> Optional[Dict[str, Any]]:
        raw = super().plan(selector)
        if raw is not None:
            raw["fields"].append(
                {"label": "", "name": "csrfmiddlewaretoken", "type": "hidden", "value": self.token},
            )
        return raw


def test_a_confirmed_plan_survives_a_reloaded_csrf_token(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, consumed: List[str]
) -> None:
    page = _TokenPage(form_page_elements())
    new_run(interact, monkeypatch, page)
    session = nb.open_session(PAGE_URL)
    session.look()
    session.type(2, "张三")
    plan = session.prepare_submit(5)
    # 模型在这里调用 request_submit_confirmation()，本次执行结束；发起人回了确认码

    fresh = _TokenPage(form_page_elements(), url="about:blank")
    new_run(interact, monkeypatch, fresh)
    nb.resume_session().submit()

    assert fresh.token != page.token
    assert consumed == [plan.digest]


def test_a_changed_visible_value_is_still_refused_after_resume(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, consumed: List[str]
) -> None:
    page = _TokenPage(form_page_elements())
    new_run(interact, monkeypatch, page)
    session = nb.open_session(PAGE_URL)
    session.look()
    session.type(2, "张三")
    session.prepare_submit(5)

    class _EditedPage(_TokenPage):
        def plan(self, selector: str) -> Optional[Dict[str, Any]]:
            raw = super().plan(selector)
            if raw is not None:
                for field in raw["fields"]:
                    if field["name"] == "name":
                        field["value"] = "李四"
            return raw

    new_run(interact, monkeypatch, _EditedPage(form_page_elements(), url="about:blank"))
    with pytest.raises(nb.BrowserError, match="prepare_submit"):
        nb.resume_session().submit()
    assert consumed == []
