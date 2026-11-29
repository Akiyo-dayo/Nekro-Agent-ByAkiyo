"""多步交互在页面里执行的脚本

全部是 `page.evaluate(脚本, 参数)` 的第一个参数。每段都自带同一份 `describe()`，返回值只有
JSON 能表示的类型。用例的假页面按「是哪一段脚本」分派，所以这里的常量就是协议本身。

`describe(el)` 的字段与 `_rules.classify` 一一对应；`selector` 是能在下一次执行里重新找到这个
元素的 CSS 路径（下一次执行是一个全新的浏览器，不能靠页面里打的标记）。
"""

_PRELUDE = r"""
const __clip = (value, limit) => {
  const text = String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  return text.length > limit ? text.slice(0, limit) : text;
};
const __uniqueId = (node) => {
  const id = node.getAttribute && node.getAttribute('id');
  if (!id || !/^[A-Za-z][\w-]*$/.test(id)) return '';
  return document.querySelectorAll('#' + id).length === 1 ? '#' + id : '';
};
const __cssPath = (el) => {
  const own = __uniqueId(el);
  if (own) return own;
  const parts = [];
  let node = el;
  while (node && node.nodeType === 1 && node !== document.documentElement) {
    const anchor = __uniqueId(node);
    if (anchor) { parts.unshift(anchor); break; }
    let part = node.tagName.toLowerCase();
    const parent = node.parentElement;
    if (parent) {
      const same = Array.from(parent.children).filter((child) => child.tagName === node.tagName);
      if (same.length > 1) part += ':nth-of-type(' + (same.indexOf(node) + 1) + ')';
    }
    parts.unshift(part);
    node = parent;
  }
  return parts.join(' > ');
};
const __labelOf = (el) => {
  const aria = el.getAttribute('aria-label');
  if (aria) return __clip(aria, 80);
  if (el.labels && el.labels.length) return __clip(el.labels[0].innerText, 80);
  const tag = el.tagName.toLowerCase();
  if (tag === 'input' && ['submit', 'button', 'reset'].includes((el.type || '').toLowerCase())) return __clip(el.value, 80);
  if (tag === 'select') {
    const option = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
    return __clip(option ? option.text : '', 80);
  }
  return __clip(el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('alt') || el.innerText, 80);
};
const __searchLike = (form) => {
  if (!form) return false;
  if ((form.getAttribute('method') || 'get').toLowerCase() !== 'get') return false;
  let text = 0;
  let other = 0;
  for (const control of Array.from(form.elements)) {
    const tag = control.tagName.toLowerCase();
    const type = (control.getAttribute('type') || '').toLowerCase();
    if (tag === 'button' || tag === 'fieldset' || tag === 'output' || tag === 'object' || tag === 'select') continue;
    if (tag === 'input' && ['hidden', 'submit', 'button', 'image', 'reset'].includes(type)) continue;
    if (tag === 'input' && ['', 'text', 'search'].includes(type)) { text += 1; continue; }
    other += 1;
  }
  return text === 1 && other === 0;
};
const describe = (el) => {
  if (!el || el.nodeType !== 1) return null;
  const rect = el.getBoundingClientRect();
  const form = el.form || (el.closest ? el.closest('form') : null);
  const href = el.tagName.toLowerCase() === 'a' ? (el.href || '') : '';
  const rawHref = el.tagName.toLowerCase() === 'a' ? (el.getAttribute('href') || '').trim() : '';
  let samePageAnchor = false;
  if (href) {
    // href="#"、"#xx"、"" 都留在本页：el.href 补成绝对地址后片段可能是空串，要看原始属性。
    // 指向本页同一地址（只差片段或没有片段）同样不算打开别的地址
    try {
      const target = new URL(href, location.href);
      samePageAnchor = rawHref === '' || rawHref.startsWith('#') || (target.origin === location.origin
        && target.pathname === location.pathname && target.search === location.search);
    } catch (error) { samePageAnchor = rawHref.startsWith('#'); }
  }
  return {
    tag: el.tagName.toLowerCase(),
    type: (el.getAttribute('type') || '').toLowerCase(),
    role: (el.getAttribute('role') || '').toLowerCase(),
    id: el.getAttribute('id') || '',
    name: el.getAttribute('name') || '',
    autocomplete: (el.getAttribute('autocomplete') || '').toLowerCase(),
    placeholder: __clip(el.getAttribute('placeholder'), 80),
    aria: __clip(el.getAttribute('aria-label'), 80),
    label: __labelOf(el),
    text: __clip(el.innerText, 80),
    href: href,
    same_page_anchor: samePageAnchor,
    download: el.hasAttribute('download'),
    editable: !!el.isContentEditable,
    in_form: !!form,
    form_search_like: __searchLike(form),
    formmethod: (el.getAttribute('formmethod') || (form && form.getAttribute('method')) || '').toLowerCase(),
    frame_src: el.tagName.toLowerCase() === 'iframe' ? (el.src || '') : '',
    box: [Math.round(rect.left), Math.round(rect.top), Math.round(rect.width), Math.round(rect.height)],
    selector: __cssPath(el),
  };
};
"""

_INTERACTIVE = (
    "a[href], button, input:not([type=hidden]), select, textarea, summary, label[for], "
    "[role=button], [role=link], [role=checkbox], [role=radio], [role=switch], [role=tab], "
    "[role=menuitem], [role=option], [role=combobox], [role=textbox], [onclick], "
    "[contenteditable=''], [contenteditable=true], iframe"
)

# 视口里看得见、没被挡住的可交互元素，按文档顺序，最多 max 个
COLLECT = (
    "(max) => {"
    + _PRELUDE
    + "const vw = window.innerWidth; const vh = window.innerHeight; const out = []; const taken = [];"
    + "for (const el of document.querySelectorAll("
    + repr(_INTERACTIVE)
    + ")) {"
    + r"""
    if (out.length >= max) break;
    const rect = el.getBoundingClientRect();
    if (rect.width < 4 || rect.height < 4) continue;
    if (rect.bottom <= 0 || rect.right <= 0 || rect.top >= vh || rect.left >= vw) continue;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || style.opacity === '0') continue;
    if (taken.some((outer) => outer !== el && outer.contains(el) && /^(A|BUTTON)$/.test(outer.tagName))) continue;
    const cx = Math.min(Math.max(rect.left + rect.width / 2, 0), vw - 1);
    const cy = Math.min(Math.max(rect.top + rect.height / 2, 0), vh - 1);
    const top = document.elementFromPoint(cx, cy);
    if (top && top !== el && !el.contains(top) && !top.contains(el)) continue;
    taken.push(el);
    out.push(describe(el));
  }
  return out;
}"""
)

# 按选择器取一个元素的描述；找不到时返回 null
DESCRIBE = "(selector) => {" + _PRELUDE + "return describe(document.querySelector(selector));}"

# 当前获得焦点的元素
FOCUSED = (
    "() => {"
    + _PRELUDE
    + "const el = document.activeElement; return el && el !== document.body ? describe(el) : null;}"
)

# 视口某一点上的元素（网格点击前用来判断点到的是什么）
AT_POINT = "([x, y]) => {" + _PRELUDE + "return describe(document.elementFromPoint(x, y));}"

# 提交计划：触发元素所在的表单（或整页的输入控件）里每个要提交的字段
PLAN = (
    "(selector) => {"
    + _PRELUDE
    + r"""
  const trigger = document.querySelector(selector);
  if (!trigger) return null;
  const form = trigger.form || trigger.closest('form');
  let controls;
  let kind;
  let method;
  let target;
  if (form) {
    kind = 'form';
    method = (trigger.getAttribute('formmethod') || form.getAttribute('method') || 'get').toLowerCase();
    target = trigger.getAttribute('formaction') ? trigger.formAction : (form.action || location.href);
    controls = Array.from(form.elements);
  } else {
    kind = 'script';
    method = '';
    target = location.href;
    controls = Array.from(document.querySelectorAll('input, select, textarea, [contenteditable=""], [contenteditable=true]'))
      .filter((el) => { const rect = el.getBoundingClientRect(); return el.type === 'hidden' || (rect.width > 0 && rect.height > 0); });
  }
  const fields = [];
  let hasPassword = false;
  let hasFile = false;
  let hasCaptcha = false;
  for (const control of controls) {
    const info = describe(control);
    if (!info) continue;
    const tag = info.tag;
    const type = info.type;
    if (type === 'password' || ['current-password', 'new-password'].includes(info.autocomplete)) { hasPassword = true; continue; }
    if (info.autocomplete === 'one-time-code' || /captcha|验证码|校验码|vcode|verify_?code/i.test(info.name + ' ' + info.id + ' ' + info.label)) { hasCaptcha = true; }
    if (tag === 'button' || tag === 'fieldset' || tag === 'output' || tag === 'object') continue;
    if (tag === 'input' && ['submit', 'button', 'image', 'reset'].includes(type)) continue;
    if (control.disabled) continue;
    if (tag === 'input' && type === 'file') { if (control.files && control.files.length) hasFile = true; continue; }
    let value;
    if (tag === 'input' && ['checkbox', 'radio'].includes(type)) {
      if (!control.checked) continue;
      value = control.value && control.value !== 'on' ? control.value : '已勾选';
    } else if (tag === 'select') {
      value = Array.from(control.selectedOptions || []).map((option) => option.text).join('、');
    } else if (control.isContentEditable && tag !== 'input' && tag !== 'textarea') {
      value = control.innerText;
    } else {
      value = control.value;
    }
    if (kind === 'script' && type !== 'hidden' && !String(value || '').trim()) continue;
    fields.push({
      label: info.label || info.name,
      name: info.name,
      type: type === 'hidden' ? 'hidden' : (tag === 'input' ? (type || 'text') : tag),
      value: String(value == null ? '' : value).slice(0, 2000),
    });
    if (fields.length >= 60) break;
  }
  return {
    kind: kind,
    method: method,
    target: String(target || ''),
    fields: fields,
    has_password: hasPassword,
    has_file: hasFile,
    has_captcha: hasCaptcha,
    trigger_label: __clip(describe(trigger).label || describe(trigger).text, 40),
  };
}"""
)

READ_TEXT = "() => document.body ? document.body.innerText : ''"
READ_SCROLL_Y = "() => window.scrollY || window.pageYOffset || 0"
SCROLL_TO = "(y) => window.scrollTo(0, y)"
SCROLL_BY = "(dy) => window.scrollBy(0, dy)"
HAS_PASSWORD = "() => !!document.querySelector('input[type=password]')"
