"""事件内的执行时间线与分阶段快照。框架能力缺失时仍可使用基本钩子。"""

from __future__ import annotations

import contextlib
import sys
import time
import weakref
from typing import Any

from . import attribution

NAME = "astrbot_plugin_llm_trace"


def read_runner(run_context):
    """仅取与当前 run_context 同一实例的原生执行统计，兼容未提供 stats 的 runner。"""
    runner = None
    if run_context is None:
        return {}
    frame = sys._getframe(1)
    try:
        for _ in range(22):
            if not frame:
                break
            if frame.f_globals.get("__name__", "").startswith("astrbot.core.agent.runners."):
                candidate = frame.f_locals.get("self")
                if getattr(candidate, "run_context", None) is run_context:
                    runner = candidate
                    break
            frame = frame.f_back
        stats = getattr(run_context, "stats", None) or getattr(runner, "stats", None)
        if not stats:
            return {}
        result = {}
        usage = getattr(stats, "token_usage", None)
        if usage is not None:
            normal = {
                "input_other": int(getattr(usage, "input_other", 0)),
                "input_cached": int(getattr(usage, "input_cached", 0)),
                "output": int(getattr(usage, "output", 0)),
            }
            if any(normal.values()):
                result["usage"] = normal
        first = getattr(stats, "time_to_first_token", None)
        if first:
            result["first_token_ms"] = round(first * 1000)
        ctx = getattr(stats, "current_context_tokens", None)
        if ctx:
            result["current_context_tokens"] = ctx
        if runner:
            steps = getattr(runner, "_step_budget_used", None)
            if steps:
                result["steps"] = int(steps)
            cap = getattr(
                getattr(runner, "request_context_manager_config", None), "max_context_tokens", None
            )
            if cap and cap > 0:
                result["context_limit"] = int(cap)
        return result
    finally:
        del frame


def tool_id():
    frame = sys._getframe(1)
    try:
        for _ in range(20):
            if not frame:
                break
            if frame.f_globals.get("__name__", "").endswith(".tool_loop_agent_runner"):
                uid = frame.f_locals.get("func_tool_id")
                if uid:
                    return str(uid)
            frame = frame.f_back
    finally:
        del frame
    return ""


def chain_snapshot(result: Any):
    if result is None:
        return {"text": "", "components": [], "empty": True}
    parts = []
    for component in getattr(result, "chain", None) or []:
        name = type(component).__name__
        text = getattr(component, "text", None)
        if name == "Plain" or isinstance(text, str):
            parts.append({"type": name, "text": str(text or "")})
        elif isinstance(component, str):
            parts.append({"type": "Plain", "text": component})
        else:
            label = (
                getattr(component, "qq", None)
                if name == "At"
                else getattr(component, "id", None)
                if name == "Reply"
                else None
            )
            parts.append({"type": name, "text": f"[{name} {label}]" if label else f"[{name}]"})
    return {"text": "".join(p["text"] for p in parts), "components": parts}


def response_snapshot(resp):
    return {
        "text": getattr(resp, "completion_text", "") or "",
        "reasoning": getattr(resp, "reasoning_content", "") or "",
        "role": getattr(resp, "role", None) or "",
    }


class Observation:
    """绑定单个消息的 TraceSpan。任何观察异常均与机器人原流程隔离。"""

    def __init__(self, event, req, mode, *, capture_output=True):
        self.timeline = []
        self.owners = []
        self.output_changes = []
        self.handler_errors = []
        self.stages = {}
        self.steps = []
        self.origin = time.perf_counter()
        self.created = time.time()
        self.req = req
        self.mode = mode
        self.capture_output = capture_output
        self.resp = None
        self._trace = None
        self.initial = {}

        self._restore_result = None
        self._starts = {}
        self._last_result = None
        self.dirty = False
        self.valid = True
        self.trace_id = str(getattr(getattr(event, "trace", None), "trace_id", "") or "")
        start = getattr(getattr(event, "trace", None), "started_at", None)
        if isinstance(start, (int, float)) and self.created - 86400 < start <= self.created:
            self.created = start
            self.origin -= time.time() - start
            self.timeline.append({"label": "收到消息", "elapsed_ms": 0, "ts": start, "kind": "message"})
        self.add("请求基线", "request")
        if req is not None and self.mode != "off":
            self.steps.append((None, attribution.compact_snapshot(req), self.elapsed()))
        if mode == "trace" or capture_output:
            self._attach(getattr(event, "trace", None))

    def elapsed(self):
        return max(0, round((time.perf_counter() - self.origin) * 1000))

    def add(self, label, kind, **extras):
        self.timeline.append(
            {"label": label, "kind": kind, "ts": time.time(), "elapsed_ms": self.elapsed(), **extras}
        )
        self.dirty = True

    def _attach(self, span):
        original = getattr(span, "record", None)
        if not callable(original):
            return
        previous_obs = getattr(original, "_llmt_observer", None)
        if previous_obs is not None:
            previous_obs.unbind()
            original = span.record
        previous = vars(span).get("record") if hasattr(span, "__dict__") else None

        def traced(action, *args, **kwargs):
            if self.valid:
                try:
                    self.observe(action, kwargs)
                except Exception:
                    self.handler_errors.append({"plugin": NAME, "hook": "阶段快照不可用"})
            return original(action, *args, **kwargs)

        traced._llmt_observer = self
        try:
            span.record = traced
            self._trace = (span, traced, previous)
        except (AttributeError, TypeError):
            self._trace = None

    def activate(self, event):
        if self.valid and not self._trace and (self.mode == "trace" or self.capture_output):
            self._attach(getattr(event, "trace", None))

    def _track_change(self, owner, stage, before, after):
        if before == after:
            return
        if owner and owner != NAME and owner not in self.owners:
            self.owners.append(owner)
        self.output_changes.append(
            {
                "plugin": owner,
                "stage": stage,
                "before": before,
                "after": after,
                "elapsed_ms": self.elapsed(),
            }
        )
        self.add("回复发生修改", "modified", plugin=owner, stage=stage)

    def observe(self, action, fields):
        if action == "response_sent" and self.capture_output:
            text = fields.get("message")
            if text:
                self.stages.setdefault("sent", []).append(
                    {
                        "text": str(text),
                        "streaming": bool(fields.get("streaming")),
                        "truncated": bool(fields.get("truncated")),
                        "elapsed_ms": self.elapsed(),
                        "component_types": fields.get("component_types") or [],
                    }
                )
                self.add("框架发送通知", "send")
            return
        owner = fields.get("plugin")
        hook = fields.get("hook")
        if owner == NAME or not owner or action not in ("handler_start", "handler_end"):
            return
        key = (owner, hook, fields.get("handler"))
        if action == "handler_start":
            self._starts[key] = self.elapsed()
            return
        if fields.get("status") == "error":
            self.handler_errors.append({"plugin": owner, "hook": hook})
        elapsed = self.elapsed()
        duration = max(0, elapsed - self._starts.pop(key, elapsed))
        changed = False
        if self.req is not None and hook == "OnLLMRequestEvent" and self.mode == "trace":
            snap = attribution.compact_snapshot(self.req)
            if self.steps and self.steps[-1][1] != snap:
                self.steps.append((owner, snap, elapsed))
                if owner not in self.owners:
                    self.owners.append(owner)
                changed = True
        if (
            self.resp is not None
            and hook == "OnLLMResponseEvent"
            and self.mode == "trace"
            and self.capture_output
        ):
            now = response_snapshot(self.resp)
            changed = now != self._last_response
            self._track_change(owner, "response", self._last_response, now)
            self._last_response = now
        if (
            changed
            or fields.get("status") == "error"
            or hook in ("OnLLMRequestEvent", "OnLLMResponseEvent")
        ):
            self.add(
                "插件修改" if changed else "插件钩子",
                "plugin",
                plugin=owner,
                hook=hook,
                handler=fields.get("handler"),
                duration_ms=duration,
                status=fields.get("status"),
                changed=changed,
            )

    def detach_request(self):
        self.req = None
        steps = self.steps
        self.steps = []
        return steps

    def response(self, resp):
        if self.capture_output:
            self.resp = resp
            self._last_response = response_snapshot(resp)
            self.add("模型返回原始响应", "response")

    def after_response(self, resp):
        if self.capture_output:
            self.stages["after_response"] = response_snapshot(resp)
            self.add("响应钩子结束", "response")
        self.resp = None

    def decorate(self, event, final=False):
        if not self.capture_output:
            return
        result = chain_snapshot(event.get_result())
        if final:
            self.restore_result()
            self.stages["decorated"] = result
            self.add("装饰钩子结束", "decorate")
            return
        self.restore_result()
        self.stages["before_decorate"] = result
        self._last_result = result
        self.add("开始装饰消息", "decorate")
        if self.mode != "trace":
            return
        # 当前 AstrBot 在每个装饰处理器执行后读取一次 get_result。只观察这次宿主读取。
        try:
            original = weakref.WeakMethod(event.get_result)
            event_ref = weakref.ref(event)
            previous = vars(event).get("get_result")

            def observed(*args, **kwargs):
                result = original()(*args, **kwargs)
                try:
                    caller = sys._getframe(1)
                    if (
                        caller.f_globals.get("__name__", "").endswith(".pipeline.result_decorate.stage")
                        and self.valid
                    ):
                        path = getattr(caller.f_locals.get("handler"), "handler_module_path", None)
                        owner = attribution._plugin_name_from_module_path(path or "")
                        now = chain_snapshot(result)
                        self._track_change(owner, "decoration", self._last_result, now)
                        self._last_result = now
                except Exception:
                    pass
                return result

            event.get_result = observed
            self._restore_result = (event_ref, observed, previous)
        except (AttributeError, TypeError):
            self._restore_result = None

    def restore_result(self):
        if self._restore_result:
            ref, method, old = self._restore_result
            self._restore_result = None
            event = ref()
            if event is not None and getattr(event, "get_result", None) is method:
                if old is None:
                    del event.get_result
                else:
                    event.get_result = old

    def unbind(self):
        with contextlib.suppress(AttributeError, TypeError):
            self.restore_result()
        if self._trace:
            span, method, old = self._trace
            if getattr(span, "record", None) is method:
                with contextlib.suppress(AttributeError, TypeError):
                    if old is None:
                        del span.record
                    else:
                        span.record = old
            self._trace = None

    def close(self):
        self.valid = False
        self.unbind()
        self.resp = None
        self.req = None
        self.steps = []
