"""记录器：请求/响应捕获、关联、耗时统计与异步落盘。

时序：
``on_llm_request(priority=10000)``（基线与事件级观测）
→ 其他插件修改请求
→ ``on_llm_request(priority=-10000)``（终态 + 归属分析 + 构建输入记录）
→ Agent / LLM 运行 → ``on_llm_tool_respond``（工具轮次）
→ ``on_llm_response(priority=10000)``（原始输出，其他插件修改响应之前）

关联机制：
- 按 ``id(event)`` 分组，使用弱引用核对事件身份，防止对象地址复用时关联到其他会话。
- 若事件因异常/中断结束而未触发 ``on_llm_response``，后台检查发现引用失效后将输入独立落盘。
- 所有存储写入与定期清理均通过 ``asyncio.to_thread`` 卸载到工作线程，不阻塞 AstrBot 事件循环。
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import time
import uuid
import weakref
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from astrbot.api.event import AstrMessageEvent
from astrbot.api.provider import LLMResponse, ProviderRequest

from . import attribution, insights, privacy
from .observation import Observation, chain_snapshot, read_runner, tool_id
from .writer import WriteQueue
from .storage import Storage, _extract_token_stats

try:
    from astrbot.api import logger as _astrbot_logger
except Exception:
    _astrbot_logger = None


@dataclass(eq=False)
class _Pending:
    event_ref: Callable[[], AstrMessageEvent | None]
    record: dict
    perf_start: float
    tool_turns: list[dict] = field(default_factory=list)
    obs: Observation | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    saved: bool = False
    finished: float = 0
    context_id: int = 0
    done: bool = False


def _event_id(event: AstrMessageEvent) -> str:
    """AstrBot 的消息 ID 位于 message_obj，兼容直接提供 ID 的适配器。"""
    value = getattr(getattr(event, "message_obj", None), "message_id", None)
    if value is None or value == "":
        value = getattr(event, "message_id", None)
    return str(value) if value is not None else ""


def _event_ref(event: AstrMessageEvent) -> Callable[[], AstrMessageEvent | None]:
    try:
        return weakref.ref(event)
    except TypeError:
        # 不支持弱引用的事件也不能仅凭地址匹配，最迟在超时后释放。
        return lambda: event


def _tool_result_to_text(tool_result: Any) -> str:
    """把 mcp.types.CallToolResult 或任意对象转为文字。"""
    if tool_result is None:
        return ""
    if isinstance(tool_result, str):
        return tool_result
    content = (
        tool_result.get("content")
        if isinstance(tool_result, dict)
        else getattr(tool_result, "content", None)
    )
    if isinstance(content, list):
        parts: list[str] = []
        for c in content:
            text = c.get("text") if isinstance(c, dict) else getattr(c, "text", None)
            kind = c.get("type") if isinstance(c, dict) else getattr(c, "type", None)
            if text is None and isinstance(c, str):
                text = c
            resource = c.get("resource") if isinstance(c, dict) else getattr(c, "resource", None)
            if resource is not None and text is None:
                text = (
                    resource.get("text")
                    if isinstance(resource, dict)
                    else getattr(resource, "text", None)
                )
            parts.append(str(text) if text is not None else f"[{kind or '非文本内容'}]")
        return "\n".join(parts)
    if isinstance(tool_result, (dict, list)):
        return json.dumps(privacy.clean(tool_result, False), ensure_ascii=False, default=str)
    if hasattr(tool_result, "model_dump"):
        try:
            return json.dumps(tool_result.model_dump(), ensure_ascii=False)
        except Exception:
            pass
    return str(tool_result)


def _safe_call(obj: Any, method_name: str, default: str = "") -> str:
    fn = getattr(obj, method_name, None)
    if callable(fn):
        try:
            val = fn()
            return str(val) if val is not None else default
        except Exception:
            return default
    return default


class LLMRecorder:
    def __init__(self, plugin, config: dict):
        self.plugin = plugin
        self.config = config
        self.storage = Storage(plugin, config)
        self._pending: dict[int, deque[_Pending]] = {}
        self._requests = {}
        self._recent = {}
        self._index_task = None
        self._closed = False
        self.indexed = 0
        self.index_error = None
        self.search_state = "pending"
        self.writer = WriteQueue(self.storage, self._log_exception)
        self._sweep_task: asyncio.Task | None = None
        self._stop_sweep = asyncio.Event()
        self._last_cleanup_check: float | None = None

    @property
    def _log(self):
        return getattr(self.plugin, "logger", None) or _astrbot_logger

    def _log_exception(self, msg: str) -> None:
        log = self._log
        if log is not None and hasattr(log, "exception"):
            log.exception(msg)

    @property
    def mode(self) -> str:
        return str(self.config.get("attribution_mode") or "trace")

    @property
    def pending_count(self) -> int:
        return sum(len(q) for q in self._pending.values())

    # ------------------------------------------------------------ 生命周期

    def start(self) -> None:
        """启动后台定时清理与超时落盘协程（需在运行中的事件循环内调用）。"""
        if self._closed or (self._sweep_task is not None and not self._sweep_task.done()):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._stop_sweep.clear()
        self.writer.start()
        self._index_task = loop.create_task(self._build_indexes())
        self._sweep_task = loop.create_task(self._sweep_loop())

    def ensure_started(self) -> None:
        if self._sweep_task is None or self._sweep_task.done():
            self.start()

    async def _build_indexes(self) -> None:
        try:
            self.search_state = await asyncio.to_thread(self.storage.verify_search_index)
        except Exception as exc:
            self.search_state = "degraded"
            self.index_error = type(exc).__name__
            self._log_exception("llm_trace 全文索引检查失败，关键词回退到普通检索")
        try:
            while not self._stop_sweep.is_set():
                count = await asyncio.to_thread(self.storage.backfill, 16)
                self.indexed += count
                if count == 0:
                    break
                await asyncio.sleep(0.08)
        except Exception as exc:
            self.index_error = type(exc).__name__
            self._log_exception("llm_trace 历史记录统计索引构建失败")

    async def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_sweep.set()
        await asyncio.gather(
            *(t for t in (self._sweep_task, self._index_task) if t), return_exceptions=True
        )
        self._sweep_task = self._index_task = None
        await self._flush_pending(force=True)
        for _, obs in self._requests.values():
            obs.close()
        self._requests.clear()
        attribution.reset()
        await self.writer.close()
        await asyncio.to_thread(self.storage.close)

    @staticmethod
    def _parse_hhmm(raw: str) -> tuple[int, int]:
        try:
            parts = str(raw or "04:00").strip().split(":")
            hh = max(0, min(23, int(parts[0])))
            mm = max(0, min(59, int(parts[1]) if len(parts) > 1 else 0))
            return hh, mm
        except Exception:
            return 4, 0

    def get_cleanup_schedule_info(self) -> dict[str, Any]:
        """返回自动清理配置、上次执行时间与下次预计执行时间。"""
        enabled = bool(self.config.get("auto_cleanup_enabled", True))
        interval_days = max(1, int(self.config.get("auto_cleanup_interval_days", 1) or 1))
        hh, mm = self._parse_hhmm(self.config.get("auto_cleanup_time", "04:00"))
        time_str = f"{hh:02d}:{mm:02d}"
        auto_vacuum = bool(self.config.get("auto_cleanup_vacuum", False))
        retention_days = int(self.config.get("retention_days", 30) or 0)
        max_records = int(self.config.get("max_records", 10000) or 0)

        last_ts_raw = self.storage.get_meta("last_auto_cleanup_ts")
        last_ts = float(last_ts_raw) if last_ts_raw else None
        last_result_raw = self.storage.get_meta("last_auto_cleanup_result")
        last_result = None
        if last_result_raw:
            try:
                last_result = json.loads(last_result_raw)
            except Exception:
                last_result = None

        next_ts: float | None = None
        if enabled:
            now_dt = datetime.now()
            today_target = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if last_ts is None:
                # 首次运行：若今天计划时间未到则今天执行，否则明天执行
                target = today_target if today_target > now_dt else (today_target + timedelta(days=1))
            else:
                last_dt = datetime.fromtimestamp(last_ts)
                base_day = last_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
                target = base_day + timedelta(days=interval_days)
                if target <= now_dt:
                    target = (
                        today_target if today_target > now_dt else (today_target + timedelta(days=1))
                    )
            next_ts = target.timestamp()

        return {
            "enabled": enabled,
            "interval_days": interval_days,
            "time": time_str,
            "auto_vacuum": auto_vacuum,
            "retention_days": retention_days,
            "max_records": max_records,
            "last_run_ts": last_ts,
            "last_result": last_result,
            "next_run_ts": next_ts,
        }

    def _should_run_auto_cleanup(self, now_dt: datetime) -> bool:
        if not bool(self.config.get("auto_cleanup_enabled", True)):
            return False
        interval_days = max(1, int(self.config.get("auto_cleanup_interval_days", 1) or 1))
        hh, mm = self._parse_hhmm(self.config.get("auto_cleanup_time", "04:00"))
        today_target = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if now_dt < today_target:
            return False

        last_ts_raw = self.storage.get_meta("last_auto_cleanup_ts")
        if not last_ts_raw:
            return True
        try:
            last_dt = datetime.fromtimestamp(float(last_ts_raw))
        except Exception:
            return True

        # 距离上次清理已满 interval_days 个自然日（且已过今天的计划时间）
        days_elapsed = (now_dt.date() - last_dt.date()).days
        return days_elapsed >= interval_days

    async def run_scheduled_cleanup(self) -> dict[str, Any]:
        res = await asyncio.to_thread(self.storage.cleanup)
        vacuum_res = None
        if bool(self.config.get("auto_cleanup_vacuum", False)) and (
            res.get("expired", 0) > 0 or res.get("trimmed", 0) > 0
        ):
            vacuum_res = await asyncio.to_thread(self.storage.vacuum)
        now = time.time()
        payload = {
            "expired": int(res.get("expired", 0)),
            "trimmed": int(res.get("trimmed", 0)),
            "vacuumed": bool(vacuum_res is not None),
            "ts": now,
        }
        await asyncio.to_thread(self.storage.set_meta, "last_auto_cleanup_ts", str(now))
        await asyncio.to_thread(
            self.storage.set_meta,
            "last_auto_cleanup_result",
            json.dumps(payload, ensure_ascii=False),
        )
        return payload

    async def _sweep_loop(self) -> None:
        while not self._stop_sweep.is_set():
            try:
                await asyncio.wait_for(self._stop_sweep.wait(), timeout=15)
                return
            except asyncio.TimeoutError:
                pass
            try:
                attribution.sweep_stale()
                await self._flush_pending(force=False)
                now = time.monotonic()
                # 每分钟最多检查一次计划清理条件
                if self._last_cleanup_check is None or now - self._last_cleanup_check >= 60.0:
                    self._last_cleanup_check = now
                    should_run = await asyncio.to_thread(self._should_run_auto_cleanup, datetime.now())
                    if should_run:
                        await self.run_scheduled_cleanup()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._log_exception("llm_trace 后台清理任务异常")

    def _visible(self, event):
        return not self._closed and privacy.allowed(event, self.config)

    def _pending_for(self, event, *, pop=False, latest=False):
        q = self._pending.get(id(event))
        if q:
            for item in reversed(q) if latest else q:
                if item.event_ref() is event:
                    if pop:
                        q.remove(item)
                        if not q:
                            self._pending.pop(id(event), None)
                    return item
        return None

    def _recent_for(self, event):
        p = self._recent.get(id(event))
        return p if p and p.event_ref() is event else None

    def _active_for(self, event):
        recent = self._recent_for(event)
        return self._pending_for(event, latest=True) or (recent if recent and not recent.done else None)

    def _retain(self, event, item):
        previous = self._recent.get(id(event))
        if previous and previous is not item:
            previous.obs.close()
        if item.obs:
            item.obs.activate(event)
        self._recent[id(event)] = item
        item.finished = time.monotonic()

    def _profile(self, event):
        return privacy.mode_for(self.config, getattr(event, "unified_msg_origin", ""))

    async def _save(self, p: _Pending):
        if p.obs:
            obs = p.obs
            data = p.record
            data["timeline"] = [*obs.timeline]
            data["trace_id"] = obs.trace_id
            data["attribution_plugins"] = [*obs.owners]
            data["stages"] = {**obs.stages, "sent": list(obs.stages.get("sent") or [])}
            data["output_changes"] = [*obs.output_changes]
            if obs.handler_errors:
                data.setdefault("agent", {})["handler_errors"] = list(obs.handler_errors)
            obs.dirty = False
        async with p.lock:
            # 固定外层对象，避免发送阶段继续补记时改动已入队的快照。
            snapshot = {
                **p.record,
                "agent": dict(p.record.get("agent") or {}),
                "tool_turns": [dict(t) for t in p.tool_turns],
            }
            for turn in snapshot["tool_turns"]:
                turn.pop("arg_id", None)
            saved = await self.writer.save(snapshot, update_only=p.saved)
            p.saved = p.saved or saved
            if not saved and p.obs:
                p.obs.dirty = True

    def live(self):
        items = []
        for q in list(self._pending.values()):
            for p in list(q):
                r = p.record
                tool = next((t["tool"] for t in reversed(p.tool_turns) if t.get("pending")), None)
                items.append(
                    {
                        "ts": r.get("ts"),
                        "id": r["id"],
                        "model": r.get("provider", {}).get("model") or r.get("provider", {}).get("id"),
                        "session": r.get("session", {}).get("umo"),
                        "elapsed_ms": round((time.perf_counter() - p.perf_start) * 1000),
                        "stage": "工具执行" if tool else "等待响应",
                        "tool": tool,
                        "tool_count": len(p.tool_turns),
                    }
                )
        return {
            "pending": items,
            "writer": self.writer.health,
            "indexed": self.indexed,
            "index_error": self.index_error,
            "search_state": self.search_state,
        }

    async def _flush_pending(self, *, force: bool = False) -> None:
        timeout = int(self.config.get("flush_timeout_sec", 600) or 600)
        now = time.perf_counter()
        writes = []
        for key, (event_ref, obs) in list(self._requests.items()):
            event = event_ref()
            stopped = event is not None and _safe_call(event, "is_stopped") == "True"
            if force or stopped or event is None or time.monotonic() - obs.request_start > timeout:
                self._requests.pop(key, None)
                req = obs.req
                try:
                    if req is not None and id(req) in attribution._sessions:
                        attribution.finish(req, "off")
                    if (
                        req is not None
                        and self.config.get("capture_input", True)
                        and self.config.get("enabled", True)
                        and (event is None or privacy.allowed(event, self.config))
                    ):
                        snap = attribution.snapshot_text(req)
                        steps = obs.detach_request()
                        analysis = (
                            await asyncio.to_thread(attribution.analyze_steps, steps, snap)
                            if steps
                            else None
                        )
                        rec = await self._build_input_record(event, req, analysis, snap)
                        if event is None:
                            rec.update(obs.initial)
                        rec["meta"].update(capture_profile=obs.profile, schema=2)
                        rec.update(
                            status="unloaded"
                            if force
                            else "stopped"
                            if stopped or event is None
                            else "timeout",
                            note="输入处理阶段结束，未收到最终请求钩子。此快照不代表已提交到模型。",
                        )
                        obs.add("输入处理未完成", "end")
                        writes.append(_Pending(event_ref, rec, now, obs=obs))
                except Exception:
                    self._log_exception("llm_trace 未完成请求的快照写入失败")
                finally:
                    obs.close()
        for key, q in list(self._pending.items()):
            for p in list(q):
                gone = p.event_ref() is None
                if not (force or gone or now - p.perf_start > timeout):
                    continue
                q.remove(p)
                if force:
                    status, note = "unloaded", "插件卸载时输出尚未到达，仅记录输入"
                elif gone:
                    status, note = "orphaned", "事件已结束但未收到模型响应（可能调用失败或被中断）"
                else:
                    status, note = "timeout", "输出超时未关联，仅记录输入"
                p.record.update(
                    status=status, note=note, duration_ms=round((now - p.perf_start) * 1000)
                )
                p.obs.add(note, "end")
                if status == "timeout" and p.event_ref() is not None:
                    self._retain(p.event_ref(), p)
                else:
                    p.obs.close()
                writes.append(p)
            if not q:
                self._pending.pop(key, None)
        for key, p in list(self._recent.items()):
            expire = (
                force
                or p.event_ref() is None
                or time.monotonic() - p.finished > (900 if p.record.get("status") == "timeout" else 180)
            )
            if expire:
                self._recent.pop(key, None)
                p.obs.close()
            if p.obs.dirty and p not in writes:
                writes.append(p)
        for i in range(0, len(writes), 16):
            await asyncio.gather(*(self._save(p) for p in writes[i : i + 16]))

    # ------------------------------------------------------------ 捕获钩子

    async def on_request_base(self, event, req):
        self.ensure_started()
        if not self._visible(event):
            return
        want_in = self.config.get("capture_input", True)
        want_out = self.config.get("capture_output", True)
        if not (want_in or want_out):
            return
        prev = self._requests.pop(id(req), None)
        if prev:
            prev[1].close()
        mode = self.mode if want_in else "off"
        obs = Observation(event, req if want_in else None, mode, capture_output=want_out)
        obs.request_start = time.monotonic()
        obs.profile = self._profile(event)
        obs.initial = {
            "ts": time.time(),
            "event_id": _event_id(event),
            "session": {"umo": str(getattr(event, "unified_msg_origin", "") or "")},
        }
        self._requests[id(req)] = (_event_ref(event), obs)
        if mode == "trace" and not obs._trace:
            attribution.begin(req, mode)

    async def on_request_final(self, event, req):
        self.ensure_started()
        pair = self._requests.pop(id(req), None)
        obs = pair[1] if pair else None
        enabled = self._visible(event)
        capture = enabled and self.config.get("capture_input", True)
        output = enabled and self.config.get("capture_output", True)
        if not (capture or output):
            if obs:
                obs.close()
            attribution.finish(req, "off")
            return
        if not obs:
            obs = Observation(event, None, "off", capture_output=output)
        analysis = None
        try:
            steps = obs.detach_request()
            snap = attribution.snapshot_text(req) if capture else {}
            mode = self.mode if capture else "off"
            # 旧版兼容路径才需要请求代理，当前框架直接观察每个处理器的前后快照。
            if id(req) in attribution._sessions:
                analysis = attribution.finish(req, mode)
            elif mode != "off" and steps:
                analysis = await asyncio.to_thread(attribution.analyze_steps, steps, snap)
        except Exception:
            self._log_exception("llm_trace 归属计算失败，仍尝试保存请求")
            analysis = None
            snap = attribution.snapshot_text(req) if capture else {}
        try:
            if capture:
                record = await self._build_input_record(event, req, analysis, snap)
            else:
                record = await self._empty_record(event, req)
            record["meta"].update(capture_profile=self._profile(event), schema=2)
            obs.add("请求就绪", "request")
            pending = _Pending(_event_ref(event), record, time.perf_counter(), obs=obs)
            if not output:
                record.update(status="input_only", note="仅记录输入（capture_output 已关闭）")
                obs.close()
                await self._save(pending)
            else:
                self._pending.setdefault(id(event), deque()).append(pending)
        except Exception:
            obs.close()
            self._log_exception("构建输入记录失败")

    async def _empty_record(self, event, req=None):
        return {
            "id": uuid.uuid4().hex,
            "ts": time.time(),
            "event_id": _event_id(event),
            "session": await self._session_info(event),
            "provider": await self._resolve_provider(event, req),
            "input": None,
            "output": None,
            "tool_turns": [],
            "duration_ms": None,
            "meta": {
                "attribution_mode": self.mode,
                "capture_profile": self._profile(event),
                "schema": 2,
            },
        }

    async def agent_begin(self, event, context):
        p = self._pending_for(event, latest=True)
        if not p or not self._visible(event):
            return
        p.context_id = id(context)
        p.obs.activate(event)
        p.obs.add("Agent 开始运行", "agent")
        if p.record.get("input") is not None and p.record["meta"]["capture_profile"] in (
            "full",
            "debug",
        ):
            messages = [attribution._extract_message(m) for m in getattr(context, "messages", []) or []]
            if messages:
                p.record["agent_messages"] = [m for m in messages if m is not None]

    async def on_tool_start(self, event, tool, args):
        p = self._active_for(event)
        if not p or not self._visible(event) or not self.config.get("capture_output", True):
            return
        name = str(getattr(tool, "name", None) or tool)
        uid = tool_id()
        start = p.obs.elapsed()
        p.tool_turns.append(
            {
                "tool": name,
                "id": uid,
                "args": copy.deepcopy(args or {}),
                "pending": True,
                "start_ms": start,
                "ts": time.time(),
                "arg_id": id(args),
            }
        )
        p.obs.add(f"开始 · {name}", "tool_start", tool=name, call_id=uid)

    async def on_tool_respond(self, event, tool, tool_args, tool_result):
        p = self._active_for(event)
        if not p or not self._visible(event) or not self.config.get("capture_output", True):
            return
        name = str(getattr(tool, "name", None) or tool)
        uid = tool_id()
        options = [t for t in p.tool_turns if t.get("pending") and t["tool"] == name]
        turn = next((t for t in options if uid and t.get("id") == uid), None)
        if turn is None:
            turn = next(
                (t for t in options if t.get("arg_id") == id(tool_args) or t.get("args") == tool_args),
                None,
            )
        if turn is None and len(options) == 1:
            turn = options[0]
        if turn is None:
            turn = {"tool": name, "id": uid, "ts": time.time(), "args": copy.deepcopy(tool_args or {})}
            p.tool_turns.append(turn)
        turn.pop("arg_id", None)
        if tool_args is not None and turn.get("args") != tool_args:
            turn["final_args"] = copy.deepcopy(tool_args)
        structured = getattr(tool_result, "structuredContent", None)
        if isinstance(tool_result, dict):
            structured = tool_result.get("structuredContent", structured)
        if structured is not None:
            turn["content"] = copy.deepcopy(structured)
        end = p.obs.elapsed()
        err = bool(getattr(tool_result, "isError", False))
        if isinstance(tool_result, dict):
            err = bool(tool_result.get("isError", err))
        if "start_ms" in turn:
            turn["duration_ms"] = max(0, end - turn["start_ms"])
        turn.update(
            pending=False,
            result=_tool_result_to_text(tool_result),
            direct=tool_result is None,
            is_error=err,
            elapsed_ms=end,
        )
        p.obs.add(
            f"返回 · {name}",
            "tool_end",
            tool=name,
            call_id=uid,
            duration_ms=turn.get("duration_ms"),
            error=err,
        )

    async def on_response(self, event, response):
        self.ensure_started()
        if not self._visible(event) or not self.config.get("capture_output", True):
            return
        p = self._pending_for(event, pop=True)
        if not p:
            r = self._recent_for(event)
            if r and not r.done and (r.context_id or r.record.get("status") == "timeout"):
                p = r
                if p.record.get("output") is not None:
                    p.record["responses"] = [
                        *(p.record.get("responses") or []),
                        {
                            "output": p.record["output"],
                            "after_response": p.obs.stages.pop("after_response", None),
                        },
                    ]
                if p.record.get("status") == "timeout":
                    p.record["note"] = "等待超时后已收到响应，已合并回原始请求。"
                p.record.pop("status", None)
        if not p:
            p = _Pending(
                _event_ref(event),
                await self._empty_record(event),
                time.perf_counter(),
                obs=Observation(event, None, "off"),
            )
        elif p.record.get("input") is not None:
            duration = max(0, round((time.perf_counter() - p.perf_start) * 1000))
            p.record["duration_ms"] = duration
            p.record["meta"]["duration_ms"] = duration
        p.record["tool_turns"] = p.tool_turns
        p.obs.activate(event)
        p.obs.response(response)
        self._attach_output(p.record, response)
        p.record["status"] = insights.status_of(p.record)
        self._retain(event, p)
        await self._save(p)

    async def response_final(self, event, response):
        p = self._recent_for(event)
        if p and self._visible(event) and self.config.get("capture_output", True):
            p.obs.after_response(response)

    async def agent_done(self, event, context, response):
        if not self._visible(event) or not self.config.get("capture_output", True):
            return
        p = self._recent_for(event)
        if p and p.context_id and p.context_id != id(context):
            p = None
        if p and p.done:
            p = None
        if not p:
            p = self._pending_for(event, pop=True)
        if not p:
            return
        if p.record.get("status") == "timeout":
            p.record["note"] = "等待超时后收到 Agent 结束事件。"
        if _safe_call(event, "is_stopped") == "True":
            p.record.setdefault("agent", {})["stopped"] = True
        if p.record.get("output") is None and response is not None:
            self._attach_output(p.record, response)
            p.record["output"]["captured_before_decorate"] = False
        p.record["tool_turns"] = p.tool_turns
        for t in p.tool_turns:
            t.pop("arg_id", None)
            if t.pop("pending", False):
                t["unfinished"] = True
        agent = p.record.setdefault("agent", {})
        with contextlib.suppress(Exception):
            agent.update(read_runner(context))
        reason = getattr(context, "run_end_reason", None)
        error = getattr(context, "run_error", None)
        agent.update(reason=reason, error=str(error) if error else None)
        status = p.record.get("status", "unknown")
        if reason in ("error", "cancelled", "max_steps"):
            status = reason
        elif error or getattr(response, "role", None) == "err":
            status = "error"
        elif agent.get("stopped"):
            status = "stopped"
        elif reason == "completed":
            if response is None and any(t.get("direct") for t in p.tool_turns):
                status = "tool_only"
            elif p.record.get("output") and any(
                p.record["output"].get(k) for k in ("text", "tool_calls")
            ):
                status = "completed"
            else:
                status = "empty"
        if p.record.get("input") is not None and p.record["meta"]["capture_profile"] in (
            "full",
            "debug",
        ):
            with contextlib.suppress(Exception):
                messages = [
                    attribution._extract_message(m) for m in getattr(context, "messages", []) or []
                ]
                if messages:
                    p.record["agent_final_messages"] = [m for m in messages if m is not None]
        p.record["status"] = status
        p.record["duration_ms"] = max(0, round((time.perf_counter() - p.perf_start) * 1000))
        p.record["meta"]["duration_ms"] = p.record["duration_ms"]
        p.obs.add("Agent 结束", "end", status=status)
        p.done = True
        self._retain(event, p)
        await self._save(p)

    async def decorate(self, event, final):
        p = self._recent_for(event)
        if p and self._visible(event) and self.config.get("capture_output", True):
            p.obs.decorate(event, final)

    async def after_sent(self, event):
        p = self._recent_for(event)
        if p and self._visible(event) and self.config.get("capture_output", True):
            p.obs.restore_result()
            result = chain_snapshot(event.get_result())
            p.obs.stages["after_sent"] = result
            if not p.obs.stages.get("sent"):
                p.obs.stages["sent"] = [
                    {**result, "elapsed_ms": p.obs.elapsed(), "source": "after_sent"}
                ]
            p.obs.add("发送阶段结束", "sent")
            await self._save(p)

    async def _resolve_provider(self, event: AstrMessageEvent, req: ProviderRequest | None) -> dict:
        provider_id = ""
        model = getattr(req, "model", None) if req is not None else None
        try:
            provider_id = await self.plugin.context.get_current_chat_provider_id(
                event.unified_msg_origin
            )
        except Exception:
            pass
        if not provider_id:
            try:
                provider_id = event.get_extra("provider_id", "") or ""
            except Exception:
                provider_id = ""
        return {"id": str(provider_id or ""), "model": str(model or "")}

    async def _session_info(self, event: AstrMessageEvent) -> dict:
        cid = ""
        try:
            cid = (
                await self.plugin.context.conversation_manager.get_curr_conversation_id(
                    event.unified_msg_origin
                )
            ) or ""
        except Exception:
            pass

        info = {
            "umo": str(getattr(event, "unified_msg_origin", "") or ""),
            "conversation_id": str(cid),
        }
        sender_name = _safe_call(event, "get_sender_name")
        sender_id = _safe_call(event, "get_sender_id")
        group_id = _safe_call(event, "get_group_id")
        platform = _safe_call(event, "get_platform_name")
        if sender_name:
            info["sender_name"] = sender_name
        if sender_id:
            info["sender_id"] = sender_id
        if group_id:
            info["group_id"] = group_id
        if platform:
            info["platform"] = platform
        return info

    async def _build_input_record(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
        analysis: dict | None,
        snap: dict | None = None,
    ) -> dict:
        annotations = analysis or {}
        snap = snap if snap is not None else attribution.snapshot_text(req)
        ctx_ann = {a["index"]: a for a in annotations.get("context_annotations", [])}

        messages = []
        for i, m in enumerate(snap.get("contexts", [])):
            entry: dict[str, Any] = {
                "role": m["role"],
                "content": m["content"],
                "tool_call": m["tool_call"],
            }
            if m.get("reasoning_content"):
                entry["reasoning_content"] = m["reasoning_content"]
            if m.get("tool_calls"):
                entry["tool_calls"] = m["tool_calls"]
            if m.get("tool_call_names"):
                entry["tool_call_names"] = m["tool_call_names"]
            if m.get("name"):
                entry["name"] = m["name"]
            if m.get("tool_call_id"):
                entry["tool_call_id"] = m["tool_call_id"]
            a = ctx_ann.get(i)
            if a:
                ann_obj: dict[str, Any] = {"op": a["op"], "plugin": a.get("plugin")}
                if a.get("before") is not None:
                    ann_obj["before"] = a["before"]
                entry["annotation"] = ann_obj
            messages.append(entry)

        ep_ann = annotations.get("extra_part_annotations", [])
        extra_parts = []
        for i, p in enumerate(snap.get("extra_parts", [])):
            source = ep_ann[i]["source"] if i < len(ep_ann) else "core"
            extra_parts.append({**p, "source": source})

        inp: dict[str, Any] = {
            "system_prompt": {
                "text": snap.get("system_prompt", ""),
                "annotations": annotations.get("system_prompt_annotations", []),
            },
            "prompt": snap.get("prompt"),
            "messages": messages,
            "extra_parts": extra_parts,
            "plugin_changes": annotations["change_history"]
            if "change_history" in annotations
            else self._plugin_changes(annotations),
        }
        if annotations.get("system_prompt_before") is not None:
            inp["system_prompt"]["before"] = annotations["system_prompt_before"]
        if snap.get("audio_count"):
            inp["audio_count"] = snap["audio_count"]
        if annotations.get("prompt_annotations"):
            inp["prompt_annotations"] = annotations["prompt_annotations"]
        if annotations.get("prompt_before") is not None:
            inp["prompt_before"] = annotations["prompt_before"]
        if snap.get("available_tools"):
            inp["available_tools"] = snap["available_tools"]
        if snap.get("image_count"):
            inp["image_count"] = snap["image_count"]

        return {
            "id": uuid.uuid4().hex,
            "ts": time.time(),
            "event_id": _event_id(event),
            "session": await self._session_info(event),
            "provider": await self._resolve_provider(event, req),
            "input": inp,
            "output": None,
            "tool_turns": [],
            "duration_ms": None,
            "meta": {"attribution_mode": self.mode},
        }

    @staticmethod
    def _plugin_changes(annotations: dict) -> list[dict]:
        changes: list[dict] = []
        for a in annotations.get("system_prompt_annotations", []):
            if a.get("plugin") or a.get("fragment"):
                changes.append(
                    {
                        "plugin": a.get("plugin"),
                        "op": "修改系统提示",
                        "fragment": a.get("fragment", ""),
                    }
                )
        for a in annotations.get("prompt_annotations", []):
            if a.get("plugin") or a.get("fragment"):
                changes.append(
                    {
                        "plugin": a.get("plugin"),
                        "op": "修改本轮输入",
                        "fragment": a.get("fragment", ""),
                    }
                )
        for a in annotations.get("context_annotations", []):
            item: dict[str, Any] = {
                "plugin": a.get("plugin"),
                "op": "新增消息" if a["op"] == "added" else "修改消息",
                "fragment": a.get("content", ""),
            }
            if a.get("before") is not None:
                item["before"] = a["before"]
            changes.append(item)
        for a in annotations.get("extra_part_annotations", []):
            src = a.get("source")
            if src and src not in ("core", "unknown"):
                changes.append({"plugin": src, "op": "注入内容块", "fragment": a.get("text", "")})
        return changes

    @staticmethod
    def _tool_calls(response: LLMResponse) -> list[dict]:
        calls = []
        names = getattr(response, "tools_call_name", None) or []
        args_list = getattr(response, "tools_call_args", None) or []
        for i, name in enumerate(names):
            args = args_list[i] if i < len(args_list) else {}
            ids = getattr(response, "tools_call_ids", None) or []
            calls.append(
                {"name": str(name), "args": copy.deepcopy(args), "id": ids[i] if i < len(ids) else None}
            )
        return calls

    @staticmethod
    def _usage(response: LLMResponse) -> dict | None:
        usage = getattr(response, "usage", None)
        if usage is None:
            raw = getattr(response, "raw_completion", None)
            usage = raw.get("usage") if isinstance(raw, dict) else getattr(raw, "usage", None)
        if usage is None:
            return None
        raw_dict: Any = None
        if isinstance(usage, dict):
            raw_dict = dict(usage)
        elif hasattr(usage, "model_dump"):
            try:
                raw_dict = usage.model_dump()
            except Exception:
                pass
        if raw_dict is None:
            d = getattr(usage, "__dict__", None)
            raw_dict = dict(d) if isinstance(d, dict) else {"raw": str(usage)}

        # 补充标准化 token 字段，方便前端与统计统一展示
        pt, ct, tt = _extract_token_stats(raw_dict)
        if pt is not None and "prompt_tokens" not in raw_dict:
            raw_dict["prompt_tokens"] = pt
        if ct is not None and "completion_tokens" not in raw_dict:
            raw_dict["completion_tokens"] = ct
        if tt is not None and "total_tokens" not in raw_dict:
            raw_dict["total_tokens"] = tt
        return raw_dict

    @staticmethod
    def _resolve_response_model(response: LLMResponse) -> str:
        model = getattr(response, "model", None)
        if model:
            return str(model)
        raw = getattr(response, "raw_completion", None)
        if raw is not None:
            rm = getattr(raw, "model", None)
            if rm:
                return str(rm)
            if isinstance(raw, dict) and raw.get("model"):
                return str(raw["model"])
        return ""

    def _attach_output(self, record: dict, response: LLMResponse) -> None:
        # 回填 provider.model（许多情况下 req.model 为空而 response.model 有真实模型名）
        prov = record.setdefault("provider", {"id": "", "model": ""})
        rm = self._resolve_response_model(response)
        if rm:
            if prov.get("model") and prov["model"] != rm:
                prov["requested_model"] = prov["model"]
            prov["model"] = rm

        out: dict[str, Any] = {
            "text": getattr(response, "completion_text", "") or "",
            "reasoning": getattr(response, "reasoning_content", "") or "",
            "usage": self._usage(response),
            "tool_calls": self._tool_calls(response),
            "captured_before_decorate": True,
        }
        if getattr(response, "result_chain", None):
            out["result_chain"] = chain_snapshot(response.result_chain)
        out["role"] = getattr(response, "role", None)
        out["id"] = getattr(response, "id", None)
        if (
            self.config.get("store_raw_completion", False)
            or record.get("meta", {}).get("capture_profile") == "debug"
        ):
            raw = getattr(response, "raw_completion", None)
            if raw is not None:
                try:
                    out["raw_completion"] = raw.model_dump()
                except Exception:
                    try:
                        out["raw_completion"] = json.loads(json.dumps(raw, default=str))
                    except Exception:
                        out["raw_completion"] = str(raw)
        record["output"] = copy.deepcopy(out)
