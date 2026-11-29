"""`PromptInjection.host_text`：一段注入里既有插件自己的可信说明、又有外部来源的正文

可信说明与返回 `str` 同等对待、不包裹；正文按不可信内容由核心按本轮令牌包裹。正文因为没有令牌、
上一轮被拦、走插件激活（结果回到沙盒）而不注入时，可信说明照样给出，令牌一律不出现在激活入口。
"""

from nekro_agent.api.plugin import PromptInjection
from nekro_agent.services.plugin.injection import render_injection, render_injection_inline

CODE = "0123456789abcdef"
HOST = "[Status] workspace is running"


def _injection(**kwargs: object) -> PromptInjection:
    return PromptInjection(
        text="外部正文", untrusted=True, kind="Memo", preface="Reference only.", host_text=HOST, **kwargs
    )  # type: ignore[arg-type]


def test_round_prompt_puts_host_text_before_the_wrapped_body() -> None:
    text = render_injection(_injection(), one_time_code=CODE, module_name="m").text

    assert text.startswith(HOST + "\n")
    opening = text.index(f"<{CODE} | Memo ")
    assert text.index(HOST) < text.index("Reference only.") < opening < text.index("外部正文")
    assert "trust:untrusted" in text[opening:]


def test_host_text_survives_when_the_body_is_not_injected() -> None:
    assert render_injection(_injection(), one_time_code="", module_name="m").text == HOST
    assert render_injection(_injection(), one_time_code=CODE, module_name="m", suppress_untrusted=True).text == HOST


def test_activation_entry_gets_host_text_only_and_never_the_token() -> None:
    text = render_injection_inline(_injection(), module_name="m")

    assert text == HOST
    assert CODE not in text


def test_trusted_body_follows_host_text_in_the_activation_entry() -> None:
    injection = PromptInjection(text="可信正文", untrusted=False, preface="Note.", host_text=HOST)

    assert render_injection_inline(injection, module_name="m") == f"{HOST}\nNote.\n可信正文"


def test_without_host_text_behaviour_is_unchanged() -> None:
    injection = PromptInjection(text="外部正文", untrusted=True)

    assert render_injection(injection, one_time_code="", module_name="m").text == ""
    assert render_injection_inline(injection, module_name="m") == ""
