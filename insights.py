"""只读摘要分析。数值来自框架用量，插件和工具的占用量为可解释估值。"""

from __future__ import annotations

import collections
import json
import math
import re
import time
from datetime import datetime

from . import codec, privacy
from .pricing import Pricing

WINDOWS = {"24h": 1, "3d": 3, "7d": 7, "30d": 30, "all": 0}
PROFILES = ("lean", "standard", "full")
STATUS = {
    "completed": "已完成",
    "responded": "已捕获回复",
    "empty": "空回复",
    "cancelled": "已取消",
    "error": "模型错误",
    "max_steps": "达到步数上限",
    "timeout": "等待超时",
    "orphaned": "事件结束",
    "unloaded": "卸载中断",
    "input_only": "仅记录输入",
    "output_only": "仅记录输出",
    "unknown": "无输出",
    "tool_only": "工具直接返回",
    "stopped": "被中止",
}
ISSUES = {
    "empty",
    "cancelled",
    "error",
    "max_steps",
    "timeout",
    "orphaned",
    "unloaded",
    "unknown",
    "stopped",
}
_ASCII = re.compile(r"[\x00-\x7f]+")


def estimate_tokens(text: str) -> int:
    """以一字约 1 token、ASCII 四字符约 1 token 粗估，不参与实际计费。"""
    ascii_chars = sum(len(m[0]) for m in _ASCII.finditer(text))
    return len(text) - ascii_chars + math.ceil(ascii_chars / 4)


def percentile(values, q):
    if not values:
        return None
    return round(sorted(values)[max(0, math.ceil(q * len(values)) - 1)])


def status_of(rec: dict) -> str:
    if rec.get("status") in STATUS:
        return rec["status"]
    note = rec.get("note") or ""
    for prefix, status in [
        ("仅记录输入", "input_only"),
        ("插件卸载", "unloaded"),
        ("输出超时", "timeout"),
        ("事件已结束", "orphaned"),
    ]:
        if note.startswith(prefix):
            return status
    out = rec.get("output")
    if out and out.get("role") == "err":
        return "error"
    if out is None:
        return "unknown"
    if rec.get("input") is None:
        return "output_only"
    return "responded" if out.get("text") or out.get("tool_calls") else "empty"


def tokens(rec: dict) -> tuple:
    from .storage import _extract_token_stats

    runner = (rec.get("agent") or {}).get("usage")
    usage = runner or (rec.get("output") or {}).get("usage") or {}
    pt, ct, tt = _extract_token_stats(usage)
    detail = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    cached = usage.get(
        "input_cached", usage.get("cached_input_tokens", usage.get("cache_read_input_tokens"))
    )
    if cached is None and isinstance(detail, dict):
        cached = detail.get("cached_tokens")
    try:
        cached = min(int(pt or 0), max(0, int(cached))) if cached is not None else None
    except (TypeError, ValueError, OverflowError):
        cached = None
    return pt, ct, tt, cached, "agent" if runner else "response" if usage else "missing"


def context_parts(rec: dict) -> dict:
    inp = rec.get("input") or {}
    sp = inp.get("system_prompt") or ""
    texts = {
        "system": str(sp.get("text") or "") if isinstance(sp, dict) else str(sp),
        "prompt": str(inp.get("prompt") or ""),
        "messages": "\n".join(str(m.get("content") or "") for m in inp.get("messages") or []),
        "extra": "\n".join(str(p.get("text") or "") for p in inp.get("extra_parts") or []),
        "tools": json.dumps(inp["available_tools"], ensure_ascii=False, separators=(",", ":"))
        if inp.get("available_tools")
        else "",
    }
    return {k: {"chars": len(t), "tokens": estimate_tokens(t)} for k, t in texts.items()}


def compact_stats(rec: dict) -> dict:
    inp = rec.get("input") or {}
    pt, ct, tt, cached, origin = tokens(rec)
    plugins = {}
    fragments = collections.Counter()
    changes = inp.get("plugin_changes") or []
    for c in changes:
        if not isinstance(c, dict):
            continue
        owner = c.get("plugin") or "unknown"
        d = plugins.setdefault(owner, [0, 0, 0, 0])
        text = str(c.get("fragment") or "")
        before = str(c.get("before") or "")
        # 修改按正增量估算，不把整条历史消息都计作新输入。
        d[0] += 1
        d[1] += max(0, len(text) - len(before))
        d[2] += max(0, estimate_tokens(text) - estimate_tokens(before))
        if len(text.strip()) >= 20:
            key = text.strip()
            fragments[key] += 1
            d[3] += int(fragments[key] > 1)
    for c in rec.get("output_changes") or []:
        owner = c.get("plugin") or "unknown"
        plugins.setdefault(owner, [0, 0, 0, 0])
    for owner in rec.get("attribution_plugins") or []:
        plugins.setdefault(owner, [0, 0, 0, 0])
    tool_rows = []
    prior, streak, max_streak = None, 0, 0
    seen = collections.Counter()
    for t in rec.get("tool_turns") or []:
        name = str(t.get("tool") or "unknown")
        args = t.get("args")
        key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False, default=str))
        if args == privacy.MASK or t.get("args_hidden"):
            key = (name, len(tool_rows))
        seen[key] += 1
        streak = streak + 1 if prior == key else 1
        max_streak = max(streak, max_streak)
        prior = key
        tool_rows.append(
            [
                name,
                t.get("duration_ms"),
                int(bool(t.get("is_error"))),
                int(seen[key] > 1),
                len(str(t.get("result") or "")),
                streak,
            ]
        )
    status = status_of(rec)
    flags = []
    if status in ISSUES:
        flags.append(status)
    if any(t[2] for t in tool_rows):
        flags.append("tool_error")
    if max_streak >= 3:
        flags.append("tool_loop")
    if any(t[4] > 12000 for t in tool_rows):
        flags.append("long_tool")
    if any(v > 1 for v in fragments.values()):
        flags.append("duplicate")
    if rec.get("truncated"):
        flags.append("truncated")
    if (rec.get("duration_ms") or 0) >= 120000:
        flags.append("slow")
    if (rec.get("agent") or {}).get("handler_errors"):
        flags.append("plugin_error")
    return {
        "p": plugins,
        "t": tool_rows,
        "cache": cached,
        "origin": origin,
        "streak": max_streak,
        "flags": flags,
        "status": status,
        "first_ms": (rec.get("agent") or {}).get("first_token_ms"),
        "last": (rec.get("timeline") or [{}])[-1].get("label", ""),
        "turns": (rec.get("agent") or {}).get("steps"),
        "delivered": bool((rec.get("stages") or {}).get("sent")),
    }


def save_aux(conn, rec, before_bytes: int, catalog, *, legacy=False):
    info = compact_stats(rec)
    if legacy:
        info["legacy"] = True
    if legacy and (rec.get("input") or {}).get("available_tools"):
        tools = rec["input"]["available_tools"]
        raw = codec.as_bytes(tools)
        catalog = codec.digest(raw)
        codec.store_parts(conn, rec["id"], {catalog: (raw, True)})
    names = sorted({t[0] for t in info["t"]})
    conn.execute(
        "INSERT OR REPLACE INTO trace_aux(record_id,status,flags,tools,catalog,stats,bytes_before,first_ms) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            rec["id"],
            info["status"],
            ",".join(info["flags"]),
            json.dumps(names, ensure_ascii=False),
            catalog,
            codec.as_bytes(info).decode(),
            before_bytes,
            info["first_ms"],
        ),
    )


def details(rec, config):
    inp = rec.get("input") or {}
    prices = Pricing(config)
    table = prices.table
    provider = rec.get("provider") or {}
    model = provider.get("model") or ""
    pt, ct, tt, cache, source = tokens(rec)
    quote = prices.quote(model, provider.get("id"), pt, ct, cache)
    ctx = context_parts(rec)
    by_plugin = compact_stats(rec)
    context = (rec.get("agent") or {}).get("current_context_tokens")
    if not context:
        context = ((rec.get("output") or {}).get("usage") or {}).get("prompt_tokens")
    limit = (
        (table.get(model) or table.get("*") or {}).get("limit")
        or (rec.get("agent") or {}).get("context_limit")
        or config.get("context_window")
        or 0
    )
    indexed = collections.defaultdict(list)
    for i, c in enumerate(inp.get("plugin_changes") or []):
        frag = str(c.get("fragment") or "").strip()
        if len(frag) >= 20:
            indexed[frag].append(i)
    return {
        "currency": config.get("currency", "CNY"),
        "status": by_plugin["status"],
        "flags": by_plugin["flags"],
        "context": ctx,
        "context_limit": limit,
        "current_context_tokens": context,
        "duplicates": [idxs for idxs in indexed.values() if len(idxs) > 1],
        "plugins": by_plugin["p"],
        "usage": {
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "total_tokens": tt,
            "cached_tokens": cache,
            "source": source,
            **quote.fields(),
        },
    }


def _empty_count(name):
    return {
        "name": name,
        "calls": 0,
        "tokens": 0,
        "input": 0,
        "output": 0,
        "cache": 0,
        "priced": 0,
        "per_call_records": 0,
        "cost": 0.0,
        "issues": 0,
        "with_output": 0,
        "times": [],
        "first": [],
        "cached_known": 0,
        "cache_inputs": 0,
    }


def _finish_count(d):
    durations = d.pop("times")
    d["p50"] = percentile(durations, 0.5)
    d["p95"] = percentile(durations, 0.95)
    d["p99"] = percentile(durations, 0.99)
    d["first_ms"] = percentile(d.pop("first"), 0.5)
    d["avg_ms"] = round(sum(durations) / len(durations)) if durations else None
    d["max_ms"] = max(durations) if durations else None
    d["cost"] = round(d["cost"], 9)
    return d


def dashboard(store, window="7d", model=""):
    """一次扫描摘要获取统一时间范围的多种维度，模型筛选同步作用于趋势和明细。"""
    if window not in WINDOWS:
        window = "7d"
    now = time.time()
    days = WINDOWS[window]
    since = now - days * 86400 if days else 0
    prices = Pricing(dict(store.config))
    overall, models, sessions = _empty_count("全部"), {}, {}
    tools, plugins, series = {}, {}, {}
    catalog_counts = collections.Counter()
    statuses = collections.Counter()
    flags = collections.Counter()
    indexed = 0
    where = "r.ts>=?"
    args = [since]
    if model:
        where += " AND r.model=?"
        args.append("" if model == "(未识别模型)" else model)
    with store._connect() as conn:
        conn.execute("BEGIN")
        cursor = conn.execute(
            "SELECT r.id, r.ts, r.model, r.umo, r.sender_name, r.has_output, r.duration_ms, r.prompt_tokens,"
            " r.completion_tokens, r.total_tokens, r.tool_count, r.truncated, r.input_chars, r.change_count,"
            " r.provider_id, a.stats, a.catalog FROM records r LEFT JOIN trace_aux a ON a.record_id=r.id "
            f"WHERE {where} ORDER BY r.ts",
            args,
        )
        midpoint = (since + now) / 2 if days else None
        for r in cursor:
            if midpoint is None:
                midpoint = (r["ts"] + now) / 2
            aux = json.loads(r["stats"]) if r["stats"] else {}
            indexed += bool(aux)
            name = r["model"] or "(未识别模型)"
            pt, ct, total = r["prompt_tokens"], r["completion_tokens"], r["total_tokens"] or 0
            cache = aux.get("cache")
            status = aux.get("status") or ("responded" if r["has_output"] else "unknown")
            statuses[status] += 1
            for flag in aux.get("flags") or []:
                flags[flag] += 1
            if r["catalog"]:
                catalog_counts[r["catalog"]] += 1
            quote = prices.quote(name, r["provider_id"], pt, ct, cache)
            price = quote.cost
            key = datetime.fromtimestamp(r["ts"]).strftime(
                "%Y-%m-%d %H:00" if days in (1, 3) else "%Y-%m-%d"
            )
            session = r["umo"] or "(未标记)"
            for key_, group in ((name, models), (session, sessions), (key, series)):
                if key_ not in group:
                    group[key_] = _empty_count(key_)
            series[key].setdefault("start_ts", r["ts"])
            series[key]["end_ts"] = r["ts"]
            for d in (overall, models[name], sessions[session], series[key]):
                d["calls"] += 1
                d["tokens"] += total
                d["input"] += pt or 0
                d["output"] += ct or 0
                d["cache"] += cache or 0
                d["cached_known"] += int(cache is not None)
                if cache is not None:
                    d["cache_inputs"] += pt or 0
                d["priced"] += int(price is not None)
                d["per_call_records"] += int(quote.mode == "per_call")
                d["cost"] += price or 0
                d["issues"] += int(bool(aux.get("flags")))
                d["with_output"] += r["has_output"]
                if r["duration_ms"] is not None:
                    d["times"].append(r["duration_ms"])
                if aux.get("first_ms") is not None:
                    d["first"].append(aux["first_ms"])
            for field, n in (
                ("tool_turns", r["tool_count"]),
                ("truncated", r["truncated"]),
                ("changed", r["change_count"] > 0),
                ("tool_records", r["tool_count"] > 0),
                ("agent_usage", aux.get("origin") == "agent"),
                ("usage_known", total > 0),
                ("exceptions", status in ISSUES or "tool_error" in aux.get("flags", [])),
            ):
                overall[field] = overall.get(field, 0) + n
            if r["sender_name"]:
                sessions[session]["sender"] = r["sender_name"]
            pmap = aux.get("p") or {}
            denominator = max(1, sum(p[2] for p in pmap.values()), pt or 0)
            input_cost = (
                prices.quote(name, r["provider_id"], pt, 0, cache).cost
                if pmap and price is not None else None
            )
            for p, (changes, chars, estimate, repeats) in pmap.items():
                d = plugins.setdefault(
                    p,
                    {
                        "name": p,
                        "calls": 0,
                        "changes": 0,
                        "chars": 0,
                        "estimate": 0,
                        "duplicates": 0,
                        "cost": 0.0,
                        "priced": 0,
                        "earlier": 0,
                        "later": 0,
                        "last_ts": 0,
                    },
                )
                d["calls"] += 1
                d["changes"] += changes
                d["chars"] += chars
                d["estimate"] += estimate
                d["duplicates"] += repeats
                d["earlier" if r["ts"] < midpoint else "later"] += estimate
                d["last_ts"] = r["ts"]
                if price is not None:
                    d["priced"] += 1
                    d["cost"] += (input_cost or 0) * estimate / denominator
            for tool, elapsed, err, repeated, sz, streak in aux.get("t", []):
                d = tools.setdefault(tool, _init_tool(tool))
                d["calls"] += 1
                d["errors"] += err
                d["repeats"] += repeated
                d["max_result"] = max(d["max_result"], sz)
                d["streak"] = max(d["streak"], streak)
                d["last_ts"] = r["ts"]
                if elapsed is not None:
                    d["times"].append(elapsed)
        for key, n in catalog_counts.items():
            meta = conn.execute("SELECT tools FROM trace_parts WHERE digest=?", (key,)).fetchone()
            for tool, estimate, owner in json.loads(meta[0] or "[]") if meta else []:
                d = tools.setdefault(tool, _init_tool(tool))
                d["exposed"] += n
                d["estimate"] += estimate * n
                if owner:
                    d["owner"] = owner
        pending_index = conn.execute(
            "SELECT COUNT(*) FROM records r WHERE NOT EXISTS "
            "(SELECT 1 FROM trace_aux a WHERE a.record_id=r.id)"
        ).fetchone()[0]
    for t in tools.values():
        durations = t.pop("times")
        t["p95"] = percentile(durations, 0.95)
        t["avg_ms"] = round(sum(durations) / len(durations)) if durations else None
        t["timed"] = len(durations)

    def counts(mapping):
        return [_finish_count(d) for d in sorted(mapping.values(), key=lambda d: -d["calls"])]

    return {
        "window": window,
        "model": model,
        "since": since,
        "now": now,
        "midpoint": midpoint,
        "totals": _finish_count(overall),
        "statuses": dict(statuses),
        "flags": dict(flags),
        "series": [_finish_count(d) for d in series.values()],
        "models": counts(models),
        "sessions": counts(sessions),
        "plugins": sorted(plugins.values(), key=lambda d: -d["estimate"]),
        "tools": sorted(tools.values(), key=lambda t: (-t["calls"], -t["exposed"])),
        "indexed": indexed,
        "pending_index": pending_index,
        "currency": prices.currency,
        "pricing_warnings": prices.warnings,
        "storage_bytes": store._storage_bytes(),
        "fts5_enabled": store._has_fts5,
    }


def _init_tool(name):
    return {
        "name": name,
        "calls": 0,
        "errors": 0,
        "repeats": 0,
        "streak": 0,
        "exposed": 0,
        "times": [],
        "estimate": 0,
        "owner": "",
        "last_ts": 0,
        "max_result": 0,
    }
