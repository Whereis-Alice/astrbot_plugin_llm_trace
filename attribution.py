"""插件归属标注模块。

对 ``ProviderRequest`` 进行变更追踪，定位"哪些内容被哪个插件加入或修改"。

工作方式：
1. ``begin()`` 在 ``on_llm_request``(高优先级 hook) 时调用：
   - 先做文本基线快照（仅文字内容 + 可用工具摘要）。
   - ``trace`` 模式下，把 ``req.contexts`` / ``req.extra_user_content_parts`` 替换为
     行为透明的追踪代理（``TraceList`` / ``TraceDict``），并临时覆写
     ``ProviderRequest.__setattr__`` 以捕获 ``system_prompt`` / ``prompt`` /
     ``contexts`` / ``extra_user_content_parts`` 的重赋值。
2. 各插件 hook 执行期间对请求的修改会被代理记录，并通过调用栈
   （``resolve_caller_plugin``）解析出修改来源插件。
3. ``finish()`` 在 ``on_llm_request``(低优先级 hook) 时调用：还原请求对象，
   计算基线→终态的精确字符区间与归属，返回注解结果。

设计约束：
- 追踪代理必须行为兼容原对象（所有方法委托父类），不得破坏其他插件。
- ``contexts`` 与 ``extra_user_content_parts`` 独立隔离追踪，互不串扰。
- ``__setattr__`` 覆写为类级，通过实例身份白名单限定只追踪本次请求；若插件整体
  替换 ``req.contexts`` 或 ``req.extra_user_content_parts``，会记录替换归属并
  自动重包装新列表以继续追踪后续插件。
- ``system_prompt`` 与 ``prompt`` 使用片段投影算法，精确支持追加、前置、中间插入
  与局部替换，保证最终 ``[start, end)`` 区间与文本严格一致。
- 支持并发请求追踪与会话 TTL 自动回收；``diff`` 模式零代理开销，``off`` 模式完全禁用。
"""

from __future__ import annotations

import copy
import difflib
import json
import sys
import time
from typing import Any

from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.star.star import star_map

# 需要追踪重赋值的属性
TRACKED_ATTRS = frozenset({"system_prompt", "prompt", "contexts", "extra_user_content_parts"})
_SELF_MODULE_PREFIX = __package__ or "astrbot_plugin_llm_trace"

_orig_setattr = None  # 保存原始的 ProviderRequest.__setattr__
_installing = False  # 安装/卸载代理期间禁止记录（避免记录自身操作）
_sessions: dict[int, "TraceSession"] = {}
_session_ttl = 600.0  # 会话最长存活时间（秒），防止终态 hook 未执行导致泄漏

# ---------------------------------------------------------------------------
# 调用栈 → 插件名解析
# ---------------------------------------------------------------------------


def _plugin_name_from_module_path(module_path: str) -> str | None:
    """按模块路径在 star_map 中匹配插件名（支持精确匹配、前缀匹配和包名匹配）。"""
    if (
        not module_path
        or module_path == _SELF_MODULE_PREFIX
        or module_path.startswith(_SELF_MODULE_PREFIX + ".")
    ):
        return None

    md = star_map.get(module_path)
    if md and getattr(md, "name", None):
        return md.name

    # data.plugins.<名称>.helpers 与 .main 同属一个包，不能只匹配顶层 data。
    # 逐级查询完整包名，可直接反映热重载后的 star_map。
    package = module_path
    while package and package not in {
        "data.plugins",
        "astrbot.builtin_stars",
        "data",
        "astrbot",
        "__main__",
        "builtins",
    }:
        md = star_map.get(package) or star_map.get(f"{package}.main")
        if md and getattr(md, "name", None):
            return md.name
        package = package.rpartition(".")[0]
    return None


def resolve_caller_plugin() -> str | None:
    """从调用栈解析当前修改来源的插件名。

    优先读取 ``call_event_hook`` 帧里的 ``handler`` 元数据（最精确）；
    其次沿调用栈匹配插件模块或其子模块（自动跳过本插件自身帧）。
    """
    frame = sys._getframe(1)
    fallback_plugin: str | None = None
    while frame is not None:
        module = frame.f_globals.get("__name__", "") or ""
        fn = frame.f_code.co_name
        if fn == "call_event_hook" and module == "astrbot.core.pipeline.context_utils":
            handler = frame.f_locals.get("handler")
            module_path = getattr(handler, "handler_module_path", None)
            if module_path:
                name = _plugin_name_from_module_path(module_path)
                if name:
                    return name
        if fallback_plugin is None and module and not module.startswith("astrbot."):
            name = _plugin_name_from_module_path(module)
            if name:
                fallback_plugin = name
        frame = frame.f_back
    return fallback_plugin


# ---------------------------------------------------------------------------
# 追踪代理
# ---------------------------------------------------------------------------


def _expand_items(items: Any) -> list[Any]:
    try:
        return list(items)
    except TypeError:
        return [items]


class TraceList(list):
    """行为兼容 list 的追踪代理，区分 target（contexts / extra_parts / content_parts）。"""

    __slots__ = ("_session", "_target", "_holder")

    def __init__(
        self,
        iterable=(),
        *,
        session: "TraceSession",
        target: str = "contexts",
        holder: Any = None,
    ):
        super().__init__(iterable)
        self._session = session
        self._target = target
        self._holder = holder

    def _record(self, op: str, key: Any, value: Any = None) -> None:
        if not _installing:
            self._session.record_list_event(
                self._target, op, key, value, resolve_caller_plugin(), self._holder
            )

    def _wrap_if_needed(self, item: Any) -> Any:
        if self._target == "contexts" and isinstance(item, dict) and not isinstance(item, TraceDict):
            return _wrap_context_dict(item, self._session, holder=len(self))
        return item

    def append(self, item) -> None:
        self._record("append", len(self), item)
        super().append(self._wrap_if_needed(item))

    def insert(self, index, item) -> None:
        self._record("insert", index, item)
        super().insert(index, self._wrap_if_needed(item))

    def extend(self, items) -> None:
        expanded = _expand_items(items)
        self._record("extend", len(self), expanded)
        super().extend(self._wrap_if_needed(it) for it in expanded)

    def __iadd__(self, other):
        expanded = _expand_items(other)
        self._record("extend", len(self), expanded)
        return super().__iadd__(self._wrap_if_needed(it) for it in expanded)

    def __setitem__(self, index, value) -> None:
        self._record("setitem", index, value)
        if isinstance(index, slice):
            expanded = _expand_items(value)
            super().__setitem__(index, [self._wrap_if_needed(it) for it in expanded])
        else:
            super().__setitem__(index, self._wrap_if_needed(value))

    def __delitem__(self, index) -> None:
        self._record("delitem", index)
        super().__delitem__(index)

    def pop(self, index=-1):
        self._record("pop", index)
        return super().pop(index)

    def remove(self, value) -> None:
        self._record("remove", None, value)
        super().remove(value)

    def clear(self) -> None:
        self._record("clear", None)
        super().clear()


class TraceDict(dict):
    """行为兼容 dict 的追踪代理，用于捕获 contexts 内层内容的修改。"""

    __slots__ = ("_session", "_holder")

    def __init__(self, mapping=(), *, session: "TraceSession", holder: Any = None):
        super().__init__(mapping)
        self._session = session
        self._holder = holder

    def __setitem__(self, key, value) -> None:
        if not _installing:
            old = self.get(key)
            self._session.record_dict_event(
                "setitem", key, (old, value), resolve_caller_plugin(), self._holder
            )
            if key == "content" and isinstance(value, list) and not isinstance(value, TraceList):
                value = TraceList(value, session=self._session, target="content_parts", holder=self)
        super().__setitem__(key, value)

    def __delitem__(self, key) -> None:
        if not _installing:
            old = self.get(key)
            self._session.record_dict_event("delitem", key, old, resolve_caller_plugin(), self._holder)
        super().__delitem__(key)

    def update(self, *args, **kwargs) -> None:
        data = dict(*args, **kwargs)
        if not _installing:
            self._session.record_dict_event("update", None, data, resolve_caller_plugin(), self._holder)
        super().update(data)

    def setdefault(self, key, default=None):
        if not _installing and key not in self:
            self._session.record_dict_event(
                "setdefault", key, default, resolve_caller_plugin(), self._holder
            )
        return super().setdefault(key, default)


def _wrap_context_dict(m: dict, session: "TraceSession", holder: Any) -> TraceDict:
    td = TraceDict(m, session=session, holder=holder)
    content = dict.get(td, "content")
    if isinstance(content, list) and not isinstance(content, TraceList):
        dict.__setitem__(
            td,
            "content",
            TraceList(content, session=session, target="content_parts", holder=td),
        )
    return td


def _unwrap_context_item(m: Any) -> Any:
    if isinstance(m, TraceDict):
        plain = dict(m)
        if isinstance(plain.get("content"), TraceList):
            plain["content"] = list(plain["content"])
        return plain
    return m


# ---------------------------------------------------------------------------
# 文本快照与可用工具提取
# ---------------------------------------------------------------------------


def _part_to_text(part: Any) -> str:
    """将单个内容片段（ContentPart 或 dict）转为文字（多模态内容转占位符）。"""
    if part is None:
        return ""
    if isinstance(part, dict):
        ptype = part.get("type", "")
        if ptype == "text":
            return str(part.get("text", "") or "")
        if ptype in ("image_url", "image"):
            detail = ""
            img = part.get("image_url")
            if isinstance(img, dict) and img.get("detail"):
                detail = f":{img['detail']}"
            return f"[图片{detail}]"
        if ptype in ("audio_url", "input_audio", "audio"):
            return "[音频]"
        if ptype in ("video_url", "video"):
            return "[视频]"
        if ptype in ("file", "document"):
            return "[文件]"
        if ptype == "think":
            return str(part.get("think", "") or "")
        return str(part.get("text") or part.get("content") or "")

    ptype = getattr(part, "type", None)
    if ptype == "text":
        return str(getattr(part, "text", "") or "")
    if ptype in ("image_url", "image"):
        return "[图片]"
    if ptype in ("audio_url", "input_audio", "audio"):
        return "[音频]"
    if ptype in ("video_url", "video"):
        return "[视频]"
    if ptype in ("file", "document"):
        return "[文件]"
    if ptype == "think":
        return str(getattr(part, "think", "") or "")
    text = getattr(part, "text", None)
    if text is not None:
        return str(text)
    return str(part)


def _content_to_text(content: Any) -> str:
    """将消息 content（str 或 parts 列表）转为纯文字。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(_part_to_text(p) for p in content)
    return str(content)


def _extract_message(m: Any) -> dict | None:
    """支持 dict 或 Message 对象提取标准消息摘要。"""
    if isinstance(m, dict):
        role = m.get("role", "unknown")
        content = m.get("content")
        tool_calls = m.get("tool_calls")
        tool_call_id = m.get("tool_call_id")
        name = m.get("name")
    elif hasattr(m, "role"):
        role = getattr(m, "role", "unknown")
        content = getattr(m, "content", None)
        tool_calls = getattr(m, "tool_calls", None)
        tool_call_id = getattr(m, "tool_call_id", None)
        name = getattr(m, "name", None)
    else:
        return None

    reasoning = (
        m.get("reasoning_content") if isinstance(m, dict) else getattr(m, "reasoning_content", None)
    )
    if isinstance(content, list):
        text, think = [], []
        for part in content:
            ptype = part.get("type") if isinstance(part, dict) else getattr(part, "type", None)
            if ptype in ("think", "thinking", "reasoning"):
                think.append(_part_to_text(part))
            else:
                text.append(_part_to_text(part))
        content = "".join(text)
        if think:
            reasoning = "".join(think)
    else:
        content = _content_to_text(content)
    tool_call_names: list[str] = []
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if isinstance(tc, dict):
                fn = tc.get("function") or {}
                tname = (fn.get("name") if isinstance(fn, dict) else None) or tc.get("name")
            else:
                fn = getattr(tc, "function", None)
                tname = getattr(fn, "name", None) if fn is not None else getattr(tc, "name", None)
            if tname:
                tool_call_names.append(str(tname))

    entry = {
        "role": str(role or "unknown"),
        "content": content,
        "tool_call": bool(tool_calls),
    }
    if reasoning:
        entry["reasoning_content"] = str(reasoning)
    if tool_calls:
        entry["tool_calls"] = [
            copy.deepcopy(dict(tc))
            if isinstance(tc, dict)
            else tc.model_dump()
            if hasattr(tc, "model_dump")
            else str(tc)
            for tc in tool_calls
        ]
    if tool_call_names:
        entry["tool_call_names"] = tool_call_names
    if tool_call_id:
        entry["tool_call_id"] = str(tool_call_id)
    if name:
        entry["name"] = str(name)
    return entry


def _extract_available_tools(req: ProviderRequest, *, compact=False) -> list[dict]:
    """提取本次请求暴露给模型的可用工具列表（终态含完整描述、定义和来源，过程仅采集名称）。"""
    ft = getattr(req, "func_tool", None)
    if ft is None:
        return []
    tools_raw = getattr(ft, "tools", None)
    if tools_raw is None and isinstance(ft, (list, tuple)):
        tools_raw = ft
    if not tools_raw:
        return []
    result: list[dict] = []
    for t in tools_raw:
        if isinstance(t, dict):
            name = t.get("name") or (t.get("function") or {}).get("name") or ""
            desc = t.get("description") or (t.get("function") or {}).get("description") or ""
        else:
            name = getattr(t, "name", "") or ""
            desc = getattr(t, "description", "") or ""
        if name:
            if compact:
                result.append({"name": str(name)})
                continue
            item = {"name": str(name), "description": str(desc)}
            if isinstance(t, dict):
                fn = t.get("function") or t
                parameters = fn.get("parameters") or fn.get("input_schema")
                owner = t.get("handler_module_path")
            else:
                parameters = getattr(t, "parameters", None)
                owner = getattr(t, "handler_module_path", None)
            if isinstance(parameters, dict):
                item["parameters"] = copy.deepcopy(parameters)
            if owner:
                item["owner"] = _plugin_name_from_module_path(str(owner)) or str(owner)
            result.append(item)
    return result


def snapshot_text(req: ProviderRequest, *, compact=False) -> dict:
    """提取请求文字快照（含 system_prompt、prompt、contexts、extra_parts、available_tools）。"""
    contexts = []
    for m in req.contexts or []:
        extracted = _extract_message(m)
        if extracted is not None:
            contexts.append(extracted)

    extra_parts = []
    for p in req.extra_user_content_parts or []:
        if (p.get("type") if isinstance(p, dict) else getattr(p, "type", None)) in (
            "think",
            "reasoning",
            "thinking",
        ):
            extra_parts.append({"text": "", "reasoning_content": _part_to_text(p), "temp": True})
            continue
        extra_parts.append(
            {
                "text": _part_to_text(p),
                "temp": bool(
                    p.get("_no_save", False) if isinstance(p, dict) else getattr(p, "_no_save", False)
                ),
            }
        )

    image_urls = getattr(req, "image_urls", None) or []
    return {
        "system_prompt": req.system_prompt or "",
        "prompt": req.prompt,
        "contexts": contexts,
        "extra_parts": extra_parts,
        "image_count": len(image_urls) if isinstance(image_urls, (list, tuple)) else 0,
        "available_tools": _extract_available_tools(req, compact=compact),
        "audio_count": len(getattr(req, "audio_urls", None) or []),
    }


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------


class TraceSession:
    """单次请求的追踪会话。"""

    def __init__(self, req: ProviderRequest):
        self.req = req
        self.base: dict | None = None
        self.mode: str = "trace"
        self.attr_events: list[dict] = []
        self.context_events: list[dict] = []
        self.extra_part_events: list[dict] = []
        self.ts = time.monotonic()

    def record_attr(self, name: str, old: Any, new: Any, plugin: str | None) -> None:
        self.attr_events.append({"name": name, "old": old, "new": new, "plugin": plugin})

    def record_list_event(
        self,
        target: str,
        op: str,
        key: Any,
        value: Any,
        plugin: str | None,
        holder: Any = None,
    ) -> None:
        ev = {
            "kind": "list",
            "target": target,
            "op": op,
            "key": key,
            "value": value,
            "plugin": plugin,
            "holder": holder,
        }
        if target == "extra_parts":
            self.extra_part_events.append(ev)
        else:
            self.context_events.append(ev)

    def record_dict_event(self, op: str, key: Any, value: Any, plugin: str | None, holder: Any) -> None:
        self.context_events.append(
            {
                "kind": "dict",
                "target": "contexts",
                "op": op,
                "key": key,
                "value": value,
                "plugin": plugin,
                "holder": holder,
            }
        )


# ---------------------------------------------------------------------------
# __setattr__ 覆写
# ---------------------------------------------------------------------------


def _tracked_setattr(self, name: str, value: Any) -> None:
    global _installing
    if not _installing and name in TRACKED_ATTRS:
        session = _sessions.get(id(self))
        if session is not None and session.req is self and session.mode == "trace":
            old = getattr(self, name, None)
            plugin = resolve_caller_plugin()
            session.record_attr(name, old, value, plugin)
            # 若插件整体替换了 contexts 或 extra_user_content_parts，自动重包装以继续追踪后续插件
            if name == "contexts" and isinstance(value, list) and not isinstance(value, TraceList):
                _installing = True
                try:
                    wrapped = [
                        _wrap_context_dict(m, session, holder=i)
                        if isinstance(m, dict) and not isinstance(m, TraceDict)
                        else m
                        for i, m in enumerate(value)
                    ]
                    value = TraceList(wrapped, session=session, target="contexts")
                finally:
                    _installing = False
            elif (
                name == "extra_user_content_parts"
                and isinstance(value, list)
                and not isinstance(value, TraceList)
            ):
                _installing = True
                try:
                    value = TraceList(value, session=session, target="extra_parts")
                finally:
                    _installing = False
    setter = _orig_setattr or object.__setattr__
    setter(self, name, value)


def _init_setattr() -> None:
    global _orig_setattr
    if _orig_setattr is None:
        _orig_setattr = ProviderRequest.__setattr__
        ProviderRequest.__setattr__ = _tracked_setattr


def _restore_setattr() -> None:
    global _orig_setattr
    if _orig_setattr is not None and not any(s.mode == "trace" for s in _sessions.values()):
        if ProviderRequest.__setattr__ is _tracked_setattr:
            ProviderRequest.__setattr__ = _orig_setattr
        _orig_setattr = None


def sweep_stale() -> None:
    """清理超时未结束的追踪会话（终态 hook 被中断时防止泄漏）。"""
    now = time.monotonic()
    stale = [rid for rid, s in _sessions.items() if now - s.ts > _session_ttl]
    for rid in stale:
        finish(_sessions[rid].req, "off")


# ---------------------------------------------------------------------------
# 安装 / 卸载代理
# ---------------------------------------------------------------------------


def _install_proxies(session: "TraceSession", req: ProviderRequest) -> None:
    global _installing
    _installing = True
    try:
        if isinstance(req.contexts, list) and not isinstance(req.contexts, TraceList):
            wrapped = [
                _wrap_context_dict(m, session, holder=i)
                if isinstance(m, dict) and not isinstance(m, TraceDict)
                else m
                for i, m in enumerate(req.contexts)
            ]
            req.contexts = TraceList(wrapped, session=session, target="contexts")
        if isinstance(req.extra_user_content_parts, list) and not isinstance(
            req.extra_user_content_parts, TraceList
        ):
            req.extra_user_content_parts = TraceList(
                req.extra_user_content_parts, session=session, target="extra_parts"
            )
    finally:
        _installing = False


def _uninstall_proxies(req: ProviderRequest) -> None:
    """把请求对象还原为普通结构（终态读取后调用）。"""
    global _installing
    _installing = True
    try:
        if isinstance(req.contexts, TraceList):
            req.contexts = [_unwrap_context_item(m) for m in req.contexts]
        if isinstance(req.extra_user_content_parts, TraceList):
            req.extra_user_content_parts = list(req.extra_user_content_parts)
    finally:
        _installing = False


# ---------------------------------------------------------------------------
# 精确片段投影与差异归属分析
# ---------------------------------------------------------------------------


def _slice_segments(
    segments: list[tuple[str, str | None]], start: int, end: int
) -> list[tuple[str, str | None]]:
    """从 (text, owner) 片段列表中切出 [start, end) 区间。"""
    if start >= end:
        return []
    out: list[tuple[str, str | None]] = []
    pos = 0
    for text, owner in segments:
        seg_end = pos + len(text)
        if seg_end <= start:
            pos = seg_end
            continue
        if pos >= end:
            break
        s = max(start, pos) - pos
        e = min(end, seg_end) - pos
        if s < e:
            out.append((text[s:e], owner))
        pos = seg_end
    return out


def _merge_segments(
    segments: list[tuple[str, str | None]],
) -> list[tuple[str, str | None]]:
    merged: list[tuple[str, str | None]] = []
    for text, owner in segments:
        if not text:
            continue
        if merged and merged[-1][1] == owner:
            merged[-1] = (merged[-1][0] + text, owner)
        else:
            merged.append((text, owner))
    return merged


def _apply_text_transition(
    segments: list[tuple[str, str | None]],
    old: str,
    new: str,
    plugin: str | None,
) -> list[tuple[str, str | None]]:
    """将 old -> new 的文本变更投影到片段归属列表上，保证拼接后恒等于 new。"""
    if new == old:
        return segments
    if not new:
        return []
    if not old:
        return [(new, plugin)]
    # 常见快速路径 1：尾部追加（system_prompt += ...）
    if new.startswith(old):
        return _merge_segments(segments + [(new[len(old) :], plugin)])
    # 常见快速路径 2：头部前置（"..." + system_prompt）
    if new.endswith(old):
        prefix = new[: len(new) - len(old)]
        return _merge_segments([(prefix, plugin)] + segments)
    # 首尾未变的长段先剔除。超长或高度重复的中段避免二次方开销。
    left, right = common_edges(old, new)
    a = old[left : len(old) - right]
    b = new[left : len(new) - right]
    if not a or not b or len(a) * len(b) > 8_000_000:
        return _merge_segments(
            _slice_segments(segments, 0, left)
            + ([(b, plugin)] if b else [])
            + _slice_segments(segments, len(old) - right, len(old))
        )
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    next_segments = _slice_segments(segments, 0, left)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        i1, i2, j1, j2 = i1 + left, i2 + left, j1 + left, j2 + left
        if tag == "equal":
            next_segments.extend(_slice_segments(segments, i1, i2))
        elif tag in ("insert", "replace"):
            next_segments.append((new[j1:j2], plugin))
    next_segments.extend(_slice_segments(segments, len(old) - right, len(old)))
    return _merge_segments(next_segments)


def _replay_text_annotations(
    base_text: str,
    final_text: str,
    events: list[dict],
    *,
    op_name: str,
) -> list[dict]:
    """重放字符串属性赋值事件，返回终态文本上精确的非重叠 [start, end) 归属区间。"""
    _BASE_OWNER = "__base__"
    segments: list[tuple[str, str | None]] = [(base_text, _BASE_OWNER)] if base_text else []
    current = base_text

    for e in events:
        new = e.get("new")
        if not isinstance(new, str):
            continue
        ev_old = e.get("old")
        if isinstance(ev_old, str) and ev_old != current:
            segments = _apply_text_transition(segments, current, ev_old, None)
            current = ev_old
        segments = _apply_text_transition(segments, current, new, e.get("plugin"))
        current = new

    # 若终态文本仍与重放结果不同（例如 diff 模式无事件，或最后发生了外部修改）
    if current != final_text:
        segments = _apply_text_transition(segments, current, final_text, None)

    annotations: list[dict] = []
    pos = 0
    for text, owner in segments:
        end = pos + len(text)
        if owner != _BASE_OWNER and text:
            annotations.append(
                {
                    "op": op_name,
                    "plugin": owner,
                    "fragment": text,
                    "start": pos,
                    "end": end,
                }
            )
        pos = end
    return annotations


def _build_context_added_map(
    events: list[dict], replace_events: list[dict]
) -> list[tuple[str, str | None, str]]:
    """从 contexts 相关的 list/dict/replace 事件构建 (内容, 插件, op) 列表。"""
    mapping: list[tuple[str, str | None, str]] = []
    for e in events:
        kind = e.get("kind")
        plugin = e.get("plugin")
        target = e.get("target")
        if (
            kind == "list"
            and target == "contexts"
            and e["op"]
            in (
                "append",
                "insert",
                "extend",
                "setitem",
            )
        ):
            val = e.get("value")
            items = val if isinstance(val, list) else [val]
            for it in items:
                extracted = _extract_message(it)
                if extracted and extracted["content"]:
                    mapping.append((extracted["content"], plugin, e["op"]))
                elif isinstance(it, str) and it:
                    mapping.append((it, plugin, e["op"]))
        elif kind == "list" and target == "content_parts":
            holder = e.get("holder")
            if isinstance(holder, dict):
                full_text = _content_to_text(dict.get(holder, "content"))
                if full_text:
                    mapping.append((full_text, plugin, "modified"))
        elif kind == "dict" and e["op"] == "setitem" and e.get("key") == "content":
            _old, new = e.get("value")
            text = _content_to_text(new)
            if text:
                mapping.append((text, plugin, "modified"))
        elif kind == "dict" and e["op"] == "update":
            data = e.get("value")
            if isinstance(data, dict) and "content" in data:
                text = _content_to_text(data["content"])
                if text:
                    mapping.append((text, plugin, "modified"))

    for e in replace_events:
        plugin = e.get("plugin")
        new_val = e.get("new")
        if isinstance(new_val, list):
            for it in new_val:
                extracted = _extract_message(it)
                if extracted and extracted["content"]:
                    mapping.append((extracted["content"], plugin, "replaced"))
    return mapping


def _msg_similar(a: dict, b: dict) -> bool:
    """判断两条消息是否可视为"同一消息被修改"（角色相同且内容有重叠）。"""
    if a.get("role") != b.get("role"):
        return False
    ca, cb = a.get("content", ""), b.get("content", "")
    if not ca or not cb:
        return False
    if ca in cb or cb in ca:
        return True
    if len(ca) * len(cb) > 8_000_000:
        return sum(common_edges(ca, cb)) * 4 > len(ca) + len(cb)
    sm = difflib.SequenceMatcher(None, ca, cb, autojunk=False)
    return sm.ratio() > 0.5


def _analyze_contexts(
    base_msgs: list,
    final_msgs: list,
    events: list[dict],
    replace_events: list[dict],
) -> list[dict]:
    """对上下文消息列表做序列 diff，返回新增/修改消息及其归属与修改前内容。"""
    base_seq = [(m["role"], m["content"]) for m in base_msgs]
    final_seq = [(m["role"], m["content"]) for m in final_msgs]
    sm = difflib.SequenceMatcher(a=base_seq, b=final_seq, autojunk=False)
    mapping = _build_context_added_map(events, replace_events)
    fallback_replace_plugin = replace_events[-1].get("plugin") if replace_events else None
    results: list[dict] = []

    def match_plugin(msg: dict) -> str | None:
        # 反向优先匹配最近的事件（多次修改同一消息时取最新或首个精确匹配）
        for content, cand_plugin, _mop in reversed(mapping):
            if content == msg["content"] and cand_plugin:
                return cand_plugin
        for content, cand_plugin, _mop in mapping:
            if content == msg["content"]:
                return cand_plugin
        return fallback_replace_plugin

    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op in ("equal", "delete"):
            continue
        if op == "insert":
            for k in range(j1, j2):
                msg = final_msgs[k]
                results.append(
                    {
                        "index": k,
                        "role": msg["role"],
                        "content": msg["content"],
                        "op": "added",
                        "plugin": match_plugin(msg),
                    }
                )
            continue
        # replace：把最终块与基线块逐条做相似度配对，匹配不上的是新增
        base_block = base_msgs[i1:i2]
        matched_base = [False] * len(base_block)
        for k in range(j1, j2):
            msg = final_msgs[k]
            best = None
            for bi, b in enumerate(base_block):
                if matched_base[bi]:
                    continue
                if _msg_similar(b, msg):
                    best = bi
                    break
            if best is not None:
                matched_base[best] = True
                results.append(
                    {
                        "index": k,
                        "role": msg["role"],
                        "content": msg["content"],
                        "before": base_block[best]["content"],
                        "op": "modified",
                        "plugin": match_plugin(msg),
                    }
                )
            else:
                results.append(
                    {
                        "index": k,
                        "role": msg["role"],
                        "content": msg["content"],
                        "op": "added",
                        "plugin": match_plugin(msg),
                    }
                )
    return results


def _analyze_extra_parts(
    base_parts: list,
    final_parts: list,
    events: list[dict],
    replace_events: list[dict],
) -> list[dict]:
    """归属 extra_user_content_parts：按内容精确匹配 + 独立事件序列保底归属。"""
    base_texts = [p["text"] for p in base_parts]

    # 从 extra_parts 专属事件中展开每项的 (text, plugin)
    event_items: list[tuple[str, str | None]] = []
    for e in events:
        if e.get("kind") != "list" or e.get("op") not in (
            "append",
            "insert",
            "extend",
            "setitem",
        ):
            continue
        plugin = e.get("plugin")
        val = e.get("value")
        items = val if isinstance(val, list) else [val]
        for it in items:
            event_items.append((_part_to_text(it), plugin))

    for e in replace_events:
        plugin = e.get("plugin")
        val = e.get("new")
        if isinstance(val, list):
            for it in val:
                event_items.append((_part_to_text(it), plugin))

    used = [False] * len(event_items)
    results: list[dict] = []
    for p in final_parts:
        if p["text"] in base_texts:
            base_texts.remove(p["text"])
            results.append({"text": p["text"], "temp": p["temp"], "source": "core"})
            continue

        # 优先按文本精确匹配未被消耗的事件项
        plugin = None
        for idx, (ev_text, ev_plugin) in enumerate(event_items):
            if not used[idx] and ev_text == p["text"]:
                used[idx] = True
                plugin = ev_plugin
                break
        # 其次按顺序消费剩余带插件名的事件项
        if plugin is None:
            for idx, (_ev_text, ev_plugin) in enumerate(event_items):
                if not used[idx] and ev_plugin:
                    used[idx] = True
                    plugin = ev_plugin
                    break
        results.append({"text": p["text"], "temp": p["temp"], "source": plugin or "unknown"})
    return results


def _analyze(session: "TraceSession", final: dict) -> dict:
    base = session.base or {}
    base_sp = base.get("system_prompt", "") or ""
    final_sp = final.get("system_prompt", "") or ""
    sp_events = [e for e in session.attr_events if e["name"] == "system_prompt"]
    sp_annotations = _replay_text_annotations(base_sp, final_sp, sp_events, op_name="append_system")

    base_prompt = base.get("prompt") or ""
    final_prompt = final.get("prompt") or ""
    prompt_events = [e for e in session.attr_events if e["name"] == "prompt"]
    prompt_annotations = _replay_text_annotations(
        str(base_prompt), str(final_prompt), prompt_events, op_name="modify_prompt"
    )

    ctx_replace_events = [e for e in session.attr_events if e["name"] == "contexts"]
    ep_replace_events = [e for e in session.attr_events if e["name"] == "extra_user_content_parts"]

    return {
        "system_prompt_annotations": sp_annotations,
        "prompt_modified": bool(prompt_events) or (base_prompt != final_prompt),
        "prompt_annotations": prompt_annotations,
        "prompt_before": base_prompt if base_prompt != final_prompt else None,
        "context_annotations": _analyze_contexts(
            base.get("contexts", []),
            final.get("contexts", []),
            session.context_events,
            ctx_replace_events,
        ),
        "extra_part_annotations": _analyze_extra_parts(
            base.get("extra_parts", []),
            final.get("extra_parts", []),
            session.extra_part_events,
            ep_replace_events,
        ),
    }


# ---------------------------------------------------------------------------
# 对外 API
# ---------------------------------------------------------------------------


def begin(req: ProviderRequest, mode: str) -> None:
    """在 on_llm_request(高优先级) 时调用，开启本次请求的追踪/快照。"""
    if req is None:
        return
    if id(req) in _sessions:
        finish(req, "off")
    if mode == "off":
        return
    sweep_stale()
    session = TraceSession(req)
    session.base = snapshot_text(req)
    session.mode = mode
    _sessions[id(req)] = session
    if mode == "trace":
        try:
            _init_setattr()
            _install_proxies(session, req)
        except Exception:
            finish(req, "off")
            raise


def finish(req: ProviderRequest, mode: str) -> dict | None:
    """在 on_llm_request(低优先级) 时调用，返回归属注解（无会话时返回 None）。"""
    if req is None:
        return None
    session = _sessions.pop(id(req), None)
    if session is None or session.req is not req:
        return None
    try:
        if session.mode == "trace":
            _uninstall_proxies(req)
    finally:
        _restore_setattr()
    if mode == "off":
        return None
    return _analyze(session, snapshot_text(req))


def reset() -> None:
    """插件卸载时调用，还原所有全局状态。"""
    global _installing
    _installing = False
    for s in list(_sessions.values()):
        try:
            _uninstall_proxies(s.req)
        except Exception:
            pass
    _sessions.clear()
    _restore_setattr()


def common_edges(a: str, b: str) -> tuple[int, int]:
    limit = min(len(a), len(b))
    lo, hi = 0, limit
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if a[:mid] == b[:mid]:
            lo = mid
        else:
            hi = mid - 1
    left = lo
    lo, hi = 0, limit - left
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if a[-mid:] == b[-mid:]:
            lo = mid
        else:
            hi = mid - 1
    return left, lo


def compact_snapshot(req: ProviderRequest) -> dict:
    snap = snapshot_text(req, compact=True)
    snap["available_tools"] = [v["name"] for v in snap["available_tools"]]
    return snap


def analyze_steps(steps: list[tuple], final: dict) -> dict:
    """按实际处理顺序比较快照，保留被覆盖和删除的改动。完成后不再引用请求实例。"""
    base = steps[0][1]
    end = {**final, "available_tools": [v["name"] for v in final.get("available_tools", [])]}
    if steps[-1][1] != end:
        steps = [*steps, (None, end, None)]
    history = []
    events = {"prompt": [], "system_prompt": []}
    ownership = {
        "contexts": [None] * len(base["contexts"]),
        "extra_parts": [None] * len(base["extra_parts"]),
    }
    labels = {
        "system_prompt": "系统提示",
        "prompt": "本轮输入",
        "contexts": "历史消息",
        "extra_parts": "附加内容",
        "available_tools": "工具清单",
    }
    for (owner, cur, elapsed), (_, prev, _) in zip(steps[1:], steps[:-1], strict=True):
        for key in events:
            a, b = str(prev.get(key) or ""), str(cur.get(key) or "")
            if a == b:
                continue
            events[key].append({"old": a, "new": b, "plugin": owner})
            left, right = common_edges(a, b)
            history.append(
                {
                    "plugin": owner,
                    "op": "修改" + labels[key],
                    "target": key,
                    "elapsed_ms": elapsed,
                    "before": a[left : len(a) - right],
                    "fragment": b[left : len(b) - right],
                    "start": left,
                }
            )
        for key in ownership:
            old, new = prev[key], cur[key]
            if new == old:
                continue

            def token(x):
                return (
                    x.get("role"),
                    x.get("text", x.get("content", "")),
                    x.get("tool_call_id"),
                    json.dumps(x.get("tool_calls"), ensure_ascii=False, default=str),
                    x.get("temp"),
                    x.get("reasoning_content"),
                )

            def preview(x):
                content = x.get("text", x.get("content", ""))
                return content

            matched = []
            for tag, i, j, k, n in difflib.SequenceMatcher(
                None, list(map(token, old)), list(map(token, new)), autojunk=False
            ).get_opcodes():
                if tag == "equal":
                    matched.extend(ownership[key][i:j])
                    continue
                for idx in range(max(j - i, n - k)):
                    a = old[i + idx] if i + idx < j else None
                    b = new[k + idx] if k + idx < n else None
                    change = {
                        "plugin": owner,
                        "elapsed_ms": elapsed,
                        "target": key,
                        "index": k + idx,
                        "op": ("移除" if b is None else "新增" if a is None else "修改") + labels[key],
                        "fragment": preview(b) if b else "",
                    }
                    if a is not None:
                        change["before"] = preview(a)
                    if a and a.get("tool_calls"):
                        change["previous_calls"] = a["tool_calls"]
                    if b and b.get("tool_calls"):
                        change["tool_calls"] = b["tool_calls"]
                    if a and a.get("reasoning_content"):
                        change["previous_reasoning"] = a["reasoning_content"]
                    if b and b.get("reasoning_content"):
                        change["reasoning_content"] = b["reasoning_content"]
                    history.append(change)
                    if b is not None:
                        matched.append(change)
            ownership[key] = matched
        if prev["available_tools"] != cur["available_tools"]:
            old, new = set(prev["available_tools"]), set(cur["available_tools"])
            if old != new:
                history.append(
                    {
                        "plugin": owner,
                        "op": "调整工具清单",
                        "target": "available_tools",
                        "elapsed_ms": elapsed,
                        "before": "、".join(sorted(old - new)),
                        "fragment": "、".join(sorted(new - old)),
                    }
                )
        for k in ("image_count", "audio_count"):
            if prev.get(k) != cur.get(k):
                history.append(
                    {
                        "plugin": owner,
                        "op": "图片数量" if k == "image_count" else "音频数量",
                        "target": k,
                        "elapsed_ms": elapsed,
                        "before": str(prev.get(k, 0)),
                        "fragment": str(cur.get(k, 0)),
                    }
                )
    result = {"change_history": history, "context_annotations": [], "extra_part_annotations": []}
    for k in events:
        result[k + "_annotations"] = _replay_text_annotations(
            str(base.get(k) or ""), str(final.get(k) or ""), events[k], op_name="modify_" + k
        )
        if base.get(k) != final.get(k):
            result[k + "_before"] = base.get(k) or ""
    for i, change in enumerate(ownership["contexts"]):
        if change:
            result["context_annotations"].append(
                {
                    "index": i,
                    "plugin": change["plugin"],
                    "op": "modified" if "before" in change else "added",
                    "before": change.get("before"),
                }
            )
    for change in ownership["extra_parts"]:
        result["extra_part_annotations"].append(
            {"source": (change["plugin"] or "unknown") if change else "core"}
        )
    return result
