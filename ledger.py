"""读取 AstrBot 原生逐请求统计。只读、单事务、按账本主键逐行计数，不按时间或内容猜测去重。"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import math
import sqlite3
import time
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import insights, privacy
from .pricing import SCALE, Pricing

FIELDS = (
    "id",
    "created_at",
    "provider_id",
    "provider_model",
    "umo",
    "conversation_id",
    "plugin_id",
    "status",
    "token_input_other",
    "token_input_cached",
    "token_output",
    "duration",
    "time_to_first_token",
)
STATUSES = ("completed", "error", "aborted")
WINDOWS = {"today": 0, **insights.WINDOWS, "custom": 0}
DEFAULT_PLUGIN = "（未标注发起方）"
DEFAULT_MODEL = "（未提供模型）"


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def stamp(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def seconds_ms(x):
    return round(x * 1000, 2) if x is not None else None


def _billing():
    return {
        "priced": 0,
        "per_call_matched": 0,
        "per_call_billed": 0,
        "token_priced": 0,
        "_call_units": 0,
        "_token_units": 0,
    }


def _bill(d, quote):
    if quote.units is None:
        return
    d["priced"] += 1
    if quote.mode == "per_call":
        d["per_call_matched"] += 1
        d["per_call_billed"] += int(quote.billable)
        d["_call_units"] += quote.units
    else:
        d["token_priced"] += 1
        d["_token_units"] += quote.units


def _finish_bill(d):
    calls = d.pop("_call_units")
    tokens = d.pop("_token_units")
    d["per_call_cost"] = calls / SCALE
    d["token_cost"] = tokens / SCALE
    d["cost"] = (calls + tokens) / SCALE
    return d


def _summary(name):
    return {
        "name": name,
        "calls": 0,
        "completed": 0,
        "error": 0,
        "aborted": 0,
        "other": 0,
        "plugin_calls": 0,
        "known": 0,
        **_billing(),
        "input": 0,
        "output": 0,
        "cache": 0,
        "cache_input": 0,
        "times": [],
        "ttft": [],
        "last": "",
    }


def _apply(d, status, has_plugin, pt, ct, cache, quote, duration, first, created):
    d["calls"] += 1
    d[status if status in STATUSES else "other"] += 1
    d["plugin_calls"] += has_plugin
    d["known"] += int(pt is not None and ct is not None)
    d["input"] += pt or 0
    d["output"] += ct or 0
    d["cache"] += cache or 0
    if cache is not None:
        d["cache_input"] += pt or 0
    if duration is not None:
        d["times"].append(duration)
    if first is not None:
        d["ttft"].append(first)
    _bill(d, quote)
    if created > d["last"]:
        d["last"] = created


def _end(d):
    times = d.pop("times")
    times.sort()
    for n in (50, 95, 99):
        d["p" + str(n)] = seconds_ms(times[math.ceil(len(times) * n / 100) - 1]) if times else None
    d["avg_ms"] = seconds_ms(sum(times) / len(times)) if times else None
    d["max_ms"] = seconds_ms(times[-1]) if times else None
    d["first_ms"] = insights.percentile([x * 1000 for x in d.pop("ttft")], 0.5)
    d["tokens"] = d["input"] + d["output"]
    _finish_bill(d)
    d["last_ts"] = stamp(d.pop("last")) if d.get("last") else None
    d.pop("last", None)
    return d


def _window(q):
    w = str(q.get("window") or "7d")
    if w not in WINDOWS:
        raise ValueError("未知统计范围")
    now = time.time()
    anchor = float(q.get("anchor") or now)
    if not math.isfinite(anchor) or not 0 < anchor <= now + 60:
        raise ValueError("统计时间无效")
    if w == "today":
        since = (
            datetime.fromtimestamp(anchor)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
    elif w == "custom":
        since = float(q.get("start_ts") or 0)
    else:
        since = anchor - WINDOWS[w] * 86400 if WINDOWS[w] else 0
    end = float(q.get("end_ts") or anchor) if w == "custom" else anchor
    if not (0 <= since <= end <= 32503680000):
        raise ValueError("请选择有效的起止时刻")
    return w, anchor, since, end


def _where(q, since, end, watermark):
    parts = ["id<=?", "created_at>=?", "created_at<=?"]
    args = [watermark, utc(since), utc(end)]
    if q.get("scope") == "plugin":
        parts.append("COALESCE(plugin_id,'')!=''")
    elif q.get("scope") == "unassigned":
        parts.append("COALESCE(plugin_id,'')=''")
    elif q.get("scope") not in ("", "all", None):
        raise ValueError("调用来源条件无效")
    for key, col in [
        ("caller", "plugin_id"),
        ("provider", "provider_id"),
        ("model", "provider_model"),
        ("status", "status"),
    ]:
        v = q.get(key)
        if v is None or v == "":
            continue
        if not isinstance(v, str) or len(v) > 2048:
            raise ValueError("筛选条件无效")
        if key == "model" and v == DEFAULT_MODEL:
            v = ""
        parts.append(f"COALESCE({col},'')=?")
        args.append(v)
    return " AND ".join(parts), args


def _access(umo, cfg, excluded, groups):
    if not umo:
        return True
    if umo in excluded:
        return False
    if cfg.get("exclude_private") and "GroupMessage" not in umo:
        return False
    if groups and any(x in groups for x in umo.split(":")):
        return False
    return True


class RequestLedger:
    def __init__(self, config, path=None, writer=None):
        self.config = config
        self.writer = writer
        self.path = Path(path) if path else None
        if path is None and "astrbot.core" in sys.modules:
            with contextlib.suppress(ImportError, AttributeError, TypeError):
                from astrbot.core import db_helper
                from astrbot.core.config.default import DB_PATH

                self.path = Path(DB_PATH)
                self.writer = getattr(db_helper, "chat_usage_writer", None)

    def price_options(self):
        """设置页只需要模型、服务商和最近 7 天的次数，不加载会话和请求明细。"""
        if self.path is None or not self.path.is_file():
            return {"available": False}
        now = time.time()
        try:
            conn = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=4)
            with contextlib.closing(conn):
                rows = conn.execute(
                    """SELECT provider_model, provider_id,
                       SUM(CASE WHEN created_at BETWEEN ? AND ? THEN 1 ELSE 0 END),
                       SUM(CASE WHEN status='completed' AND created_at BETWEEN ? AND ? THEN 1 ELSE 0 END)
                       FROM chat_request_stats WHERE COALESCE(provider_model,'') != ''
                       GROUP BY provider_model, provider_id ORDER BY 3 DESC, 1, 2""",
                    (utc(now - 7 * 86400), utc(now)) * 2,
                )
                return {
                    "available": True,
                    "items": [
                        {"model": m, "provider": p or "", "calls": n, "completed": done}
                        for m, p, n, done in rows
                    ],
                }
        except (OSError, sqlite3.DatabaseError):
            return {"available": False}

    async def fetch(self, params):
        flushed = None
        if callable(getattr(self.writer, "flush", None)):
            try:
                await asyncio.wait_for(self.writer.flush(), timeout=2)
                flushed = True
            except Exception:
                flushed = False
        try:
            result = await asyncio.to_thread(self.read, params)
        except (OSError, sqlite3.DatabaseError) as exc:
            return {
                "available": False,
                "reason": "原生逐请求统计暂时不可读，未使用对话条数代替。",
                "error": type(exc).__name__,
            }
        result["flushed"] = flushed
        return result

    def read(self, params):
        if self.path is None or not self.path.is_file():
            return {"available": False, "reason": "此框架未提供可读取的逐请求统计库。"}
        window, anchor, since, end = _window(params)
        page = max(1, min(100000000, int(params.get("page") or 1)))
        size = max(1, min(200, int(params.get("page_size") or 30)))
        minimum = str(params.get("rows_only") or "").lower() in ("1", "true")
        config = dict(self.config)
        prices = Pricing(config)
        groups = privacy.entries(config.get("exclude_groups"))
        excluded = privacy.entries(config.get("exclude_sessions"))
        conn = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=4)
        with contextlib.closing(conn):
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            columns = {c[1] for c in conn.execute("PRAGMA table_info(chat_request_stats)")}
            if set(FIELDS) - columns:
                return {"available": False, "reason": "当前 AstrBot 缺少逐请求统计字段，无法准确计算。"}
            newest = conn.execute("SELECT MAX(id) FROM chat_request_stats").fetchone()[0] or 0
            watermark = (
                int(params["through_id"]) if params.get("through_id") not in (None, "") else newest
            )
            if not 0 <= watermark <= 9223372036854775807:
                raise ValueError("无效的快照序号")
            where, args = _where(params, since, end, watermark)
            matched = conn.execute(
                f"SELECT COUNT(*) FROM chat_request_stats WHERE {where}", args
            ).fetchone()[0]
            query = (
                "SELECT "
                + ",".join(FIELDS)
                + f" FROM chat_request_stats WHERE {where} ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?"
            )
            items = []
            for row in conn.execute(query, [*args, size, (page - 1) * size]):
                item = dict(row)
                item["ts"] = stamp(item.pop("created_at"))
                item["duration_ms"] = seconds_ms(item.pop("duration"))
                item["first_ms"] = seconds_ms(item.pop("time_to_first_token"))
                item["model"] = item.pop("provider_model") or DEFAULT_MODEL
                item["plugin_id"] = item.get("plugin_id") or None
                if not _access(item["umo"], config, excluded, groups):
                    item["umo"] = item["conversation_id"] = privacy.MASK
                pt = _input_total(item["token_input_other"], item["token_input_cached"])
                quote = prices.quote(
                    item["model"],
                    item["provider_id"],
                    pt,
                    item["token_output"],
                    item["token_input_cached"],
                    status=item["status"] or "other",
                )
                item.update(quote.fields(), currency=prices.currency)
                items.append(item)
            data = {
                "available": True,
                "window": window,
                "since": since,
                "end": end,
                "anchor": anchor,
                "through_id": watermark,
                "total": matched,
                "page": page,
                "page_size": size,
                "items": items,
                "currency": prices.currency,
                "pricing_revision": prices.revision,
                "pricing_warnings": prices.warnings,
            }
            if minimum:
                return data
            coverage = conn.execute(
                "SELECT min(created_at),max(created_at),count(*) FROM chat_request_stats WHERE id<=?",
                (watermark,),
            ).fetchone()
            data["coverage"] = {
                "first": stamp(coverage[0]) if coverage[0] else None,
                "latest": stamp(coverage[1]) if coverage[1] else None,
                "count": coverage[2],
            }
            with contextlib.suppress(sqlite3.OperationalError):
                legacy = conn.execute(
                    "SELECT COUNT(*),MIN(created_at),MAX(created_at) FROM provider_stats WHERE agent_type='internal'"
                ).fetchone()
                data["coverage"]["legacy_turns"] = legacy[0]
                if legacy[0]:
                    data["coverage"]["legacy_first"] = stamp(legacy[1])
                    data["coverage"]["legacy_last"] = stamp(legacy[2])
            models, providers, callers, series = {}, {}, {}, {}
            statuses = collections.Counter()
            totals = _summary("全部")
            pairs = {}
            hourly = window in ("24h", "3d", "today") or window == "custom" and end - since <= 3 * 86400
            query = f"""SELECT created_at,provider_id,provider_model,plugin_id,status,token_input_other,token_input_cached,
                        token_output,duration,time_to_first_token FROM chat_request_stats WHERE {where}"""
            day_cache = {}
            for row in conn.execute(query, args):
                created, provider, model, plugin, status, other, cache, ct, duration, first = row
                model = model or DEFAULT_MODEL
                caller = plugin or DEFAULT_PLUGIN
                pt = _input_total(other, cache)
                quote = prices.quote(model, provider, pt, ct, cache, status=status or "other")
                if model not in models:
                    models[model] = _summary(model)
                if provider not in providers:
                    providers[provider] = _summary(provider)
                if caller not in callers:
                    callers[caller] = _summary(caller)
                statuses[status] += 1
                pair = pairs.get((caller, model))
                if pair is None:
                    pair = pairs[caller, model] = {
                        "caller": caller, "model": model, "calls": 0, **_billing()
                    }
                pair["calls"] += 1
                _bill(pair, quote)
                # 使用本地自然日分组，小时分组保留对应 UTC 小时，防止夏令时回拨合并两次。
                hour_key = created[:13]
                if hour_key not in day_cache:
                    dt = datetime.fromisoformat(hour_key + ":00:00").replace(tzinfo=timezone.utc)
                    day_cache[hour_key] = hour_key if hourly else dt.astimezone().strftime("%Y-%m-%d")
                bucket = day_cache[hour_key]
                if bucket not in series:
                    series[bucket] = {
                        "name": bucket,
                        "calls": 0,
                        "completed": 0,
                        "error": 0,
                        "aborted": 0,
                        "other": 0,
                        "tokens": 0,
                        **_billing(),
                    }
                point = series[bucket]
                point["calls"] += 1
                point[status if status in STATUSES else "other"] += 1
                point["tokens"] += (pt or 0) + (ct or 0)
                _bill(point, quote)
                for group in (totals, models[model], providers[provider], callers[caller]):
                    _apply(
                        group, status, int(bool(plugin)), pt, ct, cache, quote, duration, first, created
                    )
            points = []
            for key, point in sorted(series.items()):
                if hourly:
                    dt = datetime.strptime(key, "%Y-%m-%d %H").replace(tzinfo=timezone.utc)
                    next_start = dt.timestamp() + 3600
                else:
                    dt = datetime.strptime(key, "%Y-%m-%d")
                    next_start = datetime.fromordinal(dt.toordinal() + 1).timestamp()
                point.update(start_ts=dt.timestamp(), end_ts=next_start - 0.000001)
                point["start_ts"] = max(since, point["start_ts"])
                point["end_ts"] = min(end, point["end_ts"])
                point["name"] = dt.astimezone().strftime("%m-%d %H:00" if hourly else "%Y-%m-%d")
                points.append(point)

            def finish(group):
                return [_end(d) for d in sorted(group.values(), key=lambda x: (-x["calls"], x["name"]))]

            if totals["calls"] != matched or sum(statuses.values()) != matched:
                raise ValueError("账本总数与状态不一致，已暂停展示，请刷新核对。")
            for dimension in (models, providers, callers, pairs, series):
                for key in ("calls", *_billing()):
                    if sum(v[key] for v in dimension.values()) != totals[key]:
                        raise ValueError("请求次数或费用与分组不一致，已暂停展示，请刷新核对。")
            data.update(
                totals=_end(totals),
                models=finish(models),
                providers=finish(providers),
                callers=finish(callers),
                statuses=dict(statuses),
                series=[_finish_bill(point) for point in points],
                combinations=[
                    _finish_bill(v) for v in sorted(pairs.values(), key=lambda x: -x["calls"])
                ],
                checked=True,
                anonymous_label=DEFAULT_PLUGIN,
            )
            return data


def _input_total(other, cache):
    if other is None and cache is None:
        return None
    return (other or 0) + (cache or 0)
