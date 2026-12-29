"""记录策略。所有摘要、索引和共享片段从同一份经过策略处理的数据生成。"""

from __future__ import annotations

import copy
import json
import re
import time
from typing import Any

MASK = "[已脱敏]"
SENSITIVE = re.compile(
    r"^(?:authorization|proxy-authorization|x-api-key|api[_-]?key|password|passwd|private[_-]?key|secret|client[_-]?secret|(?:access|refresh|auth|bot)[_-]?token|cookie|set-cookie)$",
    re.I,
)
VALUE = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|authorization|client[_-]?secret|x-api-key)\b[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?)([^\s,\"';&}\]]{4,})"
)
TOKEN = re.compile(
    r"(?i)(?:\bBearer[ \t]+[A-Za-z0-9_.+/=-]{12,}|\b(?:sk-|abk_|ghp_|github_pat_)[A-Za-z0-9_/-]{16,}|-----BEGIN (?:[\w ]+ )?PRIVATE KEY-----[\s\S]*?-----END (?:[\w ]+ )?PRIVATE KEY-----)"
)
DATA_URI = re.compile(r"^data:([^;,]*);base64,", re.I)


def entries(value: Any) -> set[str]:
    if isinstance(value, str):
        value = re.split(r"[,\n，]", value)
    return {str(s).strip() for s in value or [] if str(s).strip()}


def mode_for(config: dict, umo: str) -> str:
    try:
        until = float(config.get("debug_until") or 0)
    except (TypeError, ValueError):
        until = 0
    target = str(config.get("debug_session", "") or "").strip()
    if until > time.time() and target and target == umo:
        return "debug"
    return str(config.get("capture_profile") or "full")


def allowed(event: Any, config: dict) -> bool:
    if not config.get("enabled", True):
        return False
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    if umo in entries(config.get("exclude_sessions")):
        return False
    try:
        group = str(event.get_group_id() or "")
    except (AttributeError, TypeError, ValueError):
        group = ""
    if group and group in entries(config.get("exclude_groups")):
        return False
    return not (config.get("exclude_private") and not group and "GroupMessage" not in umo)


def scrub(text: str) -> str:
    if not isinstance(text, str):
        return text
    return TOKEN.sub(MASK, VALUE.sub(lambda m: m[1] + MASK, text))


def clean(value: Any, mask: bool = True) -> Any:
    """只处理已采集的 JSON 字段。二进制和 data URL 使用占位符。"""
    if isinstance(value, str):
        data = DATA_URI.match(value)
        if data:
            return f"[{data[1] or '二进制'} · 省略 base64]"
        return scrub(value) if mask else value
    if isinstance(value, dict):
        return {
            str(k): MASK if mask and SENSITIVE.fullmatch(str(k)) else clean(v, mask)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [clean(v, mask) for v in value]
    if isinstance(value, bytes):
        return f"[二进制 {len(value)} 字节]"
    if hasattr(value, "model_dump"):
        return clean(value.model_dump(), mask)
    if value is not None and not isinstance(value, (int, float, bool)):
        return clean(str(value), mask)
    return value


def _strip_nested(obj: Any, hidden: set[str], reasoning: bool) -> None:
    if isinstance(obj, list):
        for item in obj:
            _strip_nested(item, hidden, reasoning)
    elif isinstance(obj, dict):
        name = obj.get("tool") or obj.get("name")
        hide = bool(hidden and name) and ("*" in hidden or str(name) in hidden)
        for k in list(obj):
            if hide and k in (
                "args",
                "arguments",
                "input",
                "parameters_raw",
                "initial_args",
                "final_args",
            ):
                obj[k] = MASK
            elif not reasoning and k in (
                "reasoning",
                "reasoning_content",
                "thinking",
                "think",
                "reasoning_signature",
                "previous_reasoning",
            ):
                del obj[k]
            else:
                _strip_nested(obj[k], hidden, reasoning)


def _repair_offsets(inp: dict, original: dict, mask: bool) -> None:
    if not mask:
        return
    for name in ("prompt", "system_prompt"):
        old = original.get(name)
        cur = inp.get(name)
        if isinstance(old, dict):
            old = old.get("text")
        if isinstance(cur, dict):
            ann = cur.get("annotations") or []
            cur = cur.get("text")
        else:
            ann = inp.get(name + "_annotations") or []
        if not isinstance(old, str) or not isinstance(cur, str) or old == cur:
            continue
        for a in ann:
            if not isinstance(a, dict):
                continue
            start, end = a.get("start"), a.get("end")
            if not isinstance(start, int) or not isinstance(end, int):
                continue
            # Never expose a fragment cut through an obscured value.
            s, e = scrub(old[:start]), scrub(old[:end])
            if cur.startswith(s) and cur.startswith(e):
                a.update(start=len(s), end=len(e), fragment=cur[len(s) : len(e)])
            else:
                a.update(start=0, end=0, fragment=MASK)


def prepare(record: dict, config: dict, *, export: bool = False) -> dict:
    policy = record.get("meta") or {}
    mask = True if export else bool(config.get("mask_secrets", True))
    reasoning = bool(config.get("capture_reasoning", True))
    hidden = entries(config.get("hidden_tools"))
    if export:
        hidden = {"*"}
    data = clean(record, mask)
    inp = data.get("input") or {}
    _repair_offsets(inp, record.get("input") or {}, mask)
    if hidden or not reasoning:
        _strip_nested(data, hidden, reasoning)
        # Provider 原始对象可能把参数和思考内容嵌在未标准化字段中。
        (data.get("output") or {}).pop("raw_completion", None)
    if export:
        data.pop("debug_session", None)
        session = data.get("session") or {}
        for field in ("umo", "sender_id", "sender_name", "group_id", "conversation_id"):
            if session.get(field):
                session[field] = MASK
        for field in ("event_id", "trace_id"):
            if data.get(field):
                data[field] = MASK
        data.pop("mark", None)
        data.setdefault("meta", {})["redacted_export"] = True
    if not export and policy.get("capture_profile") == "lean":
        if data.get("input") is not None:
            data["input"] = {
                "prompt": str(inp.get("prompt") or "")[:500],
                "plugin_changes": [
                    {"plugin": c.get("plugin"), "op": c.get("op")}
                    for c in inp.get("plugin_changes") or []
                ],
            }
        if data.get("output") is not None:
            out = data["output"]
            data["output"] = {"text": str(out.get("text") or "")[:500], "usage": out.get("usage")}
        for turn in data.get("tool_turns") or []:
            for key in ("args", "result", "content", "initial_args", "final_args"):
                turn.pop(key, None)
        data.pop("stages", None)
        data.pop("agent_messages", None)
        data.pop("output_changes", None)
        data.pop("agent_final_messages", None)
        data.pop("responses", None)
        data["truncated"] = True
        data["truncation"] = {
            "reason": "精简模式",
            "fields": ["正文摘要", "上下文", "工具明细", "输出阶段"],
        }
    return data


def pricing_table(raw: Any) -> dict:
    if not raw:
        return {}
    value = json.loads(raw) if isinstance(raw, str) else copy.deepcopy(raw)
    if not isinstance(value, dict):
        raise ValueError("价格表需要 JSON 对象")
    for model, row in value.items():
        if not isinstance(model, str) or not model.strip() or not isinstance(row, dict):
            raise ValueError("模型名称或单价格式有误")
        if not {"input", "output"} <= row.keys():
            raise ValueError("请同时填写输入和输出单价")
        for k, v in row.items():
            if (
                k not in {"input", "output", "cached", "limit"}
                or type(v) not in (int, float)
                or not 0 <= v <= 1e9
            ):
                raise ValueError("仅支持非负 input、cached、output 价格和 limit 窗口")
            if k == "limit" and (not isinstance(v, int) or v < 1):
                raise ValueError("上下文窗口必须是正整数")
    return value


def effective_prices(config):
    try:
        return pricing_table(config.get("price_table"))
    except (TypeError, ValueError):
        return {}
