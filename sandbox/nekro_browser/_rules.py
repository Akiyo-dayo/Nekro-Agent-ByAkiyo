"""多步交互的纯规则：元素归类、提交计划的摘要、同站判断、网格坐标

这里只有纯逻辑，不依赖 Playwright 与 Pillow，本机没装浏览器也能测。

宿主插件 `plugins/builtin/web_browser.py` 里有一份逐字相同的 `plan_digest`：沙盒模块与宿主不共享
代码（宿主不 import 沙盒目录），由单测钉住两边算出同一个值。
"""

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

from ._policy import BrowserError

# 元素种类。`submit` 必须走确认流程；最后四种一律拒绝
KIND_LINK = "link"
KIND_BUTTON = "button"
KIND_INPUT = "input"
KIND_SELECT = "select"
KIND_CHECK = "check"
KIND_SEARCH = "search"
KIND_SUBMIT = "submit"
KIND_PASSWORD = "password"
KIND_CAPTCHA = "captcha"
KIND_FILE = "file"
KIND_DOWNLOAD = "download"

KIND_NAMES = {
    KIND_LINK: "链接",
    KIND_BUTTON: "按钮",
    KIND_INPUT: "输入框",
    KIND_SELECT: "下拉框",
    KIND_CHECK: "勾选框",
    KIND_SEARCH: "搜索按钮",
    KIND_SUBMIT: "提交按钮（要先确认）",
    KIND_PASSWORD: "密码框（不填）",
    KIND_CAPTCHA: "验证码（不填）",
    KIND_FILE: "上传文件（不支持）",
    KIND_DOWNLOAD: "下载（不支持）",
}

REFUSED_KINDS = {
    KIND_PASSWORD: "这是密码框：不登录、不填密码",
    KIND_CAPTCHA: "这是验证码或人机验证：不绕过人机验证，请如实告诉用户",
    KIND_FILE: "这是上传文件的控件：不支持上传文件",
    KIND_DOWNLOAD: "这是下载链接：不下载文件",
}

_TEXT_INPUT_TYPES = frozenset(
    {"", "text", "search", "email", "tel", "url", "number", "date", "datetime-local", "month", "week", "time"},
)
_CHECK_TYPES = frozenset({"checkbox", "radio"})
_PASSWORD_AUTOCOMPLETE = frozenset({"current-password", "new-password"})
_CAPTCHA_HINT = re.compile(
    r"captcha|recaptcha|hcaptcha|geetest|turnstile|验证码|校验码|动态码|vcode|verify_?code|verifycode|otp\b|滑块",
    re.IGNORECASE,
)
# 人机验证的 iframe 来源
_CAPTCHA_FRAME = re.compile(r"challenges\.cloudflare\.com|recaptcha|hcaptcha|geetest|captcha", re.IGNORECASE)
# 「提交类」按钮的字样：会把数据写给网站，或替用户接受条款。宁可多拦（多一次确认），不可漏拦；
# 漏掉的还有网络层兜底（见 `_interact` 的写请求拦截）
_SUBMIT_WORDS = re.compile(
    r"提交|发送|发布|发表|报名|注册|下单|支付|付款|购买|结算|投票|保存|确认|同意|接受|订阅|申请|预约|"
    r"订购|付费|打赏|捐赠|捐款|赞助|充值|开通|续费|买单|"
    r"submit|send|post|publish|sign ?up|register|pay|checkout|buy|order|vote|save|confirm|agree|accept|"
    r"subscribe|apply|allow|donate|upgrade",
    re.IGNORECASE,
)
# 按钮字样太长时多半是一段正文，不按字样判
_SUBMIT_LABEL_MAX = 24

# 两段式的公共后缀（com.cn、co.uk 这类），同站判断要再往前取一段
_SECOND_LEVEL = frozenset({"com", "net", "org", "gov", "edu", "co", "ac"})

GRID_CELL = 100
_GRID_CELL_RE = re.compile(r"^\s*([A-Za-z])\s*(\d{1,2})\s*$")


def _text(descriptor: Mapping[str, Any], key: str) -> str:
    value = descriptor.get(key)
    return value if isinstance(value, str) else ""


def _is_real_link(descriptor: Mapping[str, Any]) -> bool:
    """`<a>` 指向另一个 http(s) 地址：点它只是打开链接

    `<a href="#" onclick="doSubmit()">` 不算：页面描述里它的 `href` 是「当前页地址#」（片段为空），
    点它跑的是页面脚本，不是打开别的地址。以「#」结尾的别站地址（`https://other.site/#`）也一并按文字归类，
    偏保守：带提交类文字时要先 prepare_submit。
    """
    href = _text(descriptor, "href").strip().lower()
    if href.endswith("#"):
        return False
    return href.startswith(("http://", "https://")) and not descriptor.get("same_page_anchor")


def _looks_like_submit(descriptor: Mapping[str, Any]) -> bool:
    tag = _text(descriptor, "tag")
    kind = _text(descriptor, "type").lower()
    if tag == "button" and kind in ("", "submit") and descriptor.get("in_form"):
        return True
    if tag == "input" and kind in ("submit", "image"):
        return True
    if tag == "a" and _is_real_link(descriptor):
        return False
    # `<input type=button|reset value="提交">` 是按钮，和 `<button type=button>` 一样按文字判；
    # 其余 input（输入框、勾选框）与下拉框、多行文本不按文字判，免得占位文字里有「提交」就被当成按钮
    if tag == "input" and kind not in ("button", "reset"):
        return False
    if tag in ("select", "textarea"):
        return False
    label = f"{_text(descriptor, 'label')} {_text(descriptor, 'text')}".strip()
    return bool(label) and len(label) <= _SUBMIT_LABEL_MAX and bool(_SUBMIT_WORDS.search(label))


def classify(descriptor: Mapping[str, Any]) -> str:
    """按页面取到的描述把元素归成一种

    描述由 `_interact_js.DESCRIBE` 生成：tag、type、role、name、id、autocomplete、placeholder、
    aria、label、text、href、download、editable、in_form、form_search_like、formmethod、frame_src。
    """
    tag = _text(descriptor, "tag")
    kind = _text(descriptor, "type").lower()
    role = _text(descriptor, "role").lower()
    autocomplete = _text(descriptor, "autocomplete").lower()
    hint = " ".join(_text(descriptor, key) for key in ("name", "id", "placeholder", "aria", "label", "autocomplete"))

    if tag == "iframe":
        return KIND_CAPTCHA if _CAPTCHA_FRAME.search(_text(descriptor, "frame_src")) else KIND_BUTTON
    if (tag == "input" and kind == "password") or autocomplete in _PASSWORD_AUTOCOMPLETE:
        return KIND_PASSWORD
    if autocomplete == "one-time-code" or _CAPTCHA_HINT.search(hint):
        return KIND_CAPTCHA
    if tag == "input" and kind == "file":
        return KIND_FILE
    if descriptor.get("download"):
        return KIND_DOWNLOAD
    if _looks_like_submit(descriptor):
        method = _text(descriptor, "formmethod").lower()
        if descriptor.get("form_search_like") and method in ("", "get"):
            return KIND_SEARCH
        return KIND_SUBMIT
    if tag == "select" or role in ("combobox", "listbox"):
        return KIND_SELECT
    if (tag == "input" and kind in _CHECK_TYPES) or role in ("checkbox", "radio", "switch"):
        return KIND_CHECK
    if tag == "textarea" or (tag == "input" and kind in _TEXT_INPUT_TYPES) or descriptor.get("editable"):
        return KIND_INPUT
    if role == "textbox":
        return KIND_INPUT
    if tag == "a":
        return KIND_LINK
    return KIND_BUTTON


def refuse_if_forbidden(kind: str, number: str) -> None:
    """密码框、验证码、上传、下载一律拒绝"""
    reason = REFUSED_KINDS.get(kind)
    if reason:
        raise BrowserError(f"{number}：{reason}")


def require_http(target: str) -> str:
    """交互会话只放行 http(s)，连共享目录里的本地文件也不开"""
    raw = target.strip() if isinstance(target, str) else ""
    if not raw.lower().startswith(("http://", "https://")) or not urlparse(raw).netloc:
        raise BrowserError("多步操作只能打开 http(s) 链接；data:、javascript:、file:、chrome:// 这类地址都不支持")
    return raw


def require_submit_target(target: str) -> str:
    """提交的目标只放行 http(s)，且不能带用户名或密码（`@` 前那段）

    宿主发确认消息前也按同样的规矩查一遍（见 `web_browser.split_shown_url`）；这里先拦，免得白请一次确认。
    """
    raw = target.strip() if isinstance(target, str) else ""
    if not raw.lower().startswith(("http://", "https://")):
        raise BrowserError("提交的目标不是 http(s) 地址，不提交")
    try:
        netloc = urlparse(raw).netloc
    except ValueError:
        raise BrowserError("提交的目标地址格式不对，不提交") from None
    if not netloc:
        raise BrowserError("提交的目标地址没有主机名，不提交")
    if "@" in netloc:
        raise BrowserError("提交的目标地址里带了用户名或密码（@ 前面那段），可能是伪装的地址，不提交")
    return raw


def site_of(url: str) -> str:
    """粗略的「同一个网站」：取主机名最后两段，遇到 com.cn 这类再多取一段；IP 原样返回"""
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    if not host or re.fullmatch(r"[\d.]+", host) or ":" in host:
        return host
    labels = host.split(".")
    if len(labels) >= 3 and labels[-2] in _SECOND_LEVEL and len(labels[-1]) == 2:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def plan_digest(plan: Mapping[str, Any]) -> str:
    """提交计划的摘要：用户看到的内容与实际提交的内容必须是同一份

    宿主插件里有逐字相同的一份（见模块说明），改这里必须同时改那边。

    隐藏字段（`type=hidden`）只算名字的集合，不算值、个数和顺序：CSRF 令牌、问卷的开始时间戳这类值
    每次加载都换，确认流程跨执行 `resume_session()` 会重新加载页面，算进值就永远对不上。
    用户在确认消息里本来只看到隐藏字段的个数，所以不算值不削弱「用户看到的就是提交的」。
    """
    trigger = plan.get("trigger")
    selector = trigger.get("selector", "") if isinstance(trigger, Mapping) else ""
    fields = plan.get("fields")
    entries = [field for field in (fields if isinstance(fields, list) else []) if isinstance(field, Mapping)]
    core = {
        "page_url": str(plan.get("page_url", "")),
        "target": str(plan.get("target", "")),
        "method": str(plan.get("method", "")),
        "kind": str(plan.get("kind", "")),
        "trigger": str(selector),
        "fields": [
            [str(field.get(key, "")) for key in ("label", "name", "type", "value")]
            for field in entries
            if str(field.get("type", "")).lower() != "hidden"
        ],
        "hidden_names": sorted(
            {str(field.get("name", "")) for field in entries if str(field.get("type", "")).lower() == "hidden"}
        ),
    }
    data = json.dumps(core, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def grid_point(cell: str, viewport: tuple[int, int]) -> tuple[int, int]:
    """网格坐标（如 "C5"）换成视口里该格的中心点；列用字母、行用数字，每格 100 像素"""
    match = _GRID_CELL_RE.match(cell if isinstance(cell, str) else "")
    if not match:
        raise BrowserError('网格坐标要写成字母加数字，例如 "C5"（第 3 列第 5 行）')
    column = ord(match.group(1).upper()) - ord("A")
    row = int(match.group(2)) - 1
    columns = -(-viewport[0] // GRID_CELL)
    rows = -(-viewport[1] // GRID_CELL)
    if not (0 <= column < columns and 0 <= row < rows):
        last = chr(ord("A") + columns - 1)
        raise BrowserError(f"网格坐标超出范围：列 A ~ {last}，行 1 ~ {rows}")
    x = min(column * GRID_CELL + GRID_CELL // 2, viewport[0] - 1)
    y = min(row * GRID_CELL + GRID_CELL // 2, viewport[1] - 1)
    return x, y


def grid_label(column: int, row: int) -> str:
    return f"{chr(ord('A') + column)}{row + 1}"
