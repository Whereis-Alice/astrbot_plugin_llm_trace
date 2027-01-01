"""AstrBot 插件入口：注册捕获钩子、管理指令与 Dashboard 查看 API。

捕获链路（优先级保证“基线在插件之前、终态在插件之后、响应在装饰之前”）：
- ``on_llm_request(priority=10000)``   基线快照与事件追踪
- 其他插件 on_llm_request（默认优先级 0）
- ``on_llm_request(priority=-10000)``  终态快照 + 归属分析 + 构建输入记录
- ``on_llm_tool_respond``              记录工具调用轮次与耗时
- ``on_llm_response(priority=10000)``  关联并记录模型原始输出（其他插件修改前）
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from typing import Any

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star

from . import alerts, config_layout, insights, pricing, privacy, settings
from .ledger import RequestLedger
from .notifications import Monitor
from .recorder import LLMRecorder

try:
    from astrbot.api import AstrBotConfig, logger
except Exception:
    AstrBotConfig = dict  # type: ignore[misc, assignment]
    import logging

    logger = logging.getLogger("astrbot_plugin_llm_trace")

PLUGIN_NAME = "astrbot_plugin_llm_trace"

# StarManager 在导入 main 后、实例化插件前加载并规范化配置。
_config_backup = config_layout.prepare_installed_config()
if _config_backup:
    logger.info("[llm_trace] 原配置已按组迁移，备份文件 %s", _config_backup.name)


def optional_hook(name, **kwargs):
    hook = getattr(filter, name, None)
    return hook(**kwargs) if callable(hook) else (lambda fn: fn)


def _fmt_bytes(n: int) -> str:
    val = float(max(0, n))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024 or unit == "GB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024
    return f"{val:.1f} GB"


class LlmTracePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | dict | None = None):
        super().__init__(context)
        self.config: Any = config_layout.runtime_config(config)
        self._web = None
        self.recorder = LLMRecorder(self, self.config)
        self.ledger = RequestLedger(self.config)
        self.monitor = Monitor(self)
        self._remove_web_apis(include_previous=True)
        if self.config.get("enable_webapi", True):
            try:
                self._register_web_apis()
            except Exception:
                self._remove_web_apis()
                logger.exception("[llm_trace] 注册 Web API 失败")

    # ------------------------------------------------------------ 生命周期

    async def initialize(self) -> None:
        self.recorder.start()
        await self.monitor.start()

    async def terminate(self) -> None:
        self._remove_web_apis()
        try:
            await self.monitor.stop()
        finally:
            await self.recorder.stop()

    # ------------------------------------------------------------ 捕获钩子

    async def _observe(self, hook, *args):
        try:
            await hook(*args)
        except Exception:
            logger.exception("[llm_trace] 采集阶段 %s 异常", hook.__name__)

    @filter.on_llm_request(priority=10000)
    async def on_request_base(self, event: AstrMessageEvent, req: ProviderRequest):
        await self._observe(self.recorder.on_request_base, event, req)

    @filter.on_llm_request(priority=-10000)
    async def on_request_final(self, event: AstrMessageEvent, req: ProviderRequest):
        await self._observe(self.recorder.on_request_final, event, req)

    @filter.on_llm_response(priority=10000)
    async def on_response(self, event: AstrMessageEvent, response: LLMResponse):
        await self._observe(self.recorder.on_response, event, response)

    @filter.on_llm_response(priority=-10000)
    async def response_final(self, event: AstrMessageEvent, response: LLMResponse):
        await self._observe(self.recorder.response_final, event, response)

    @optional_hook("on_agent_begin", priority=-10000)
    async def agent_begin(self, event: AstrMessageEvent, run_context):
        await self._observe(self.recorder.agent_begin, event, run_context)

    @optional_hook("on_agent_done", priority=-10000)
    async def agent_done(self, event: AstrMessageEvent, run_context, llm_response):
        await self._observe(self.recorder.agent_done, event, run_context, llm_response)

    @optional_hook("on_using_llm_tool", priority=10000)
    async def tool_start(self, event: AstrMessageEvent, tool, tool_args):
        await self._observe(self.recorder.on_tool_start, event, tool, tool_args)

    @filter.on_llm_tool_respond(priority=10000)
    async def on_tool_respond(self, event: AstrMessageEvent, tool, tool_args, tool_result):
        await self._observe(self.recorder.on_tool_respond, event, tool, tool_args, tool_result)

    @optional_hook("on_decorating_result", priority=10000)
    async def decorate_begin(self, event: AstrMessageEvent):
        await self._observe(self.recorder.decorate, event, False)

    @optional_hook("on_decorating_result", priority=-10000)
    async def decorate_end(self, event: AstrMessageEvent):
        await self._observe(self.recorder.decorate, event, True)

    @optional_hook("after_message_sent", priority=-10000)
    async def after_sent(self, event: AstrMessageEvent):
        await self._observe(self.recorder.after_sent, event)

    # ------------------------------------------------------------ 管理员指令

    def _save_config_safely(self) -> bool:
        save_fn = getattr(self.config, "save_config", None)
        if callable(save_fn):
            try:
                save_fn()
            except Exception:
                logger.exception("[llm_trace] 保存配置失败")
                return False
        return True

    def _apply_settings(self, updates: dict[str, Any]) -> bool:
        """校验整组参数后才应用，保存失败时恢复原值。"""
        previous = {key: self.config[key] for key in updates if key in self.config}
        self.config.update(updates)
        if self._save_config_safely():
            return True
        for key in updates:
            if key not in previous:
                self.config.pop(key, None)
        self.config.update(previous)
        return False

    @filter.command_group("llmtrace")
    def llmtrace_group(self):
        """LLM 输入输出追踪管理指令组。"""

    @filter.permission_type(filter.PermissionType.ADMIN)
    @llmtrace_group.command("status")
    async def cmd_status(self, event: AstrMessageEvent):
        """查看当前记录状态与存储统计。"""
        st = await asyncio.to_thread(self.recorder.storage.stats, 7)
        enabled = bool(self.config.get("enabled", True))
        avg_ms = f"{st['avg_duration_ms']} ms" if st["avg_duration_ms"] is not None else "-"
        lines = [
            "【LLM 输入输出记录状态】",
            f"状态：{'已开启' if enabled else '已暂停'}（模式：{self.recorder.mode}）",
            f"记录总数：{st['total']} 条（今日 +{st['today']}）",
            f"累计 Token：{st['total_tokens']}（输入 {st['prompt_tokens']} / 输出 {st['completion_tokens']}）",
            f"平均耗时：{avg_ms} ｜ 待关联队列：{self.recorder.pending_count}",
            f"存储占用：{_fmt_bytes(st['storage_bytes'])}（FTS5：{'启用' if st['fts5_enabled'] else '回退'}）",
        ]
        reqs = await self.ledger.fetch({"window": "today", "page_size": 1})
        if reqs.get("available"):
            usage = reqs["totals"]
            lines.append(
                f"今日模型请求 {usage['calls']} 次（完成 {usage['completed']} / 错误 {usage['error']} / 中断 {usage['aborted']}，插件发起 {usage['plugin_calls']}）"
            )
        if st["plugins"]:
            top_plugins = ", ".join(f"{p['name']}({p['count']})" for p in st["plugins"][:5])
            lines.append(f"高频插件改动：{top_plugins}")
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @llmtrace_group.command("on")
    async def cmd_on(self, event: AstrMessageEvent):
        """开启 LLM 输入输出记录。"""
        if not self._apply_settings({"enabled": True}):
            yield event.plain_result("保存失败，记录状态未更改。")
            return
        yield event.plain_result("LLM 输入输出记录已开启。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @llmtrace_group.command("off")
    async def cmd_off(self, event: AstrMessageEvent):
        """暂停 LLM 输入输出记录。"""
        if not self._apply_settings({"enabled": False}):
            yield event.plain_result("保存失败，记录状态未更改。")
            return
        yield event.plain_result("LLM 输入输出记录已暂停。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @llmtrace_group.command("mode")
    async def cmd_mode(self, event: AstrMessageEvent, mode: str = ""):
        """切换插件归属标注模式：trace / diff / off。"""
        mode = mode.strip().lower()
        if mode not in ("trace", "diff", "off"):
            yield event.plain_result(
                f"当前归属模式：{self.recorder.mode}\n可选模式：trace（精确归属）、diff（仅差异）、off（关闭）"
            )
            return
        if not self._apply_settings({"attribution_mode": mode}):
            yield event.plain_result("保存失败，归属模式未更改。")
            return
        yield event.plain_result(f"插件归属标注模式已切换为：{mode}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @llmtrace_group.command("last")
    async def cmd_last(self, event: AstrMessageEvent):
        """查看最近一条 LLM 调用摘要。"""
        items, _ = await asyncio.to_thread(
            self.recorder.storage.query, page=1, page_size=1, summary=True
        )
        if not items:
            yield event.plain_result("暂无 LLM 调用记录。")
            return
        r = items[0]
        prov = r.get("provider") or {}
        counts = r.get("counts") or {}
        usage = r.get("usage") or {}
        plugins = r.get("plugins") or []
        lines = [
            f"【最近一次 LLM 调用】ID: {r['id'][:10]}",
            f"模型：{prov.get('model') or prov.get('id') or '-'} ｜ 耗时：{r.get('duration_ms') or '-'} ms",
            f"上下文：{counts.get('messages', 0)} 条消息 · {counts.get('tools', 0)} 次工具 · 输入 {counts.get('input_chars', 0)} 字",
            f"Token：{usage.get('total_tokens', '-') if usage else '-'} ｜ 插件改动：{', '.join(plugins) if plugins else '无'}",
            f"输入摘要：{(r.get('prompt_preview') or '（无）')[:80]}",
            f"输出摘要：{(r.get('output_preview') or '（无）')[:80]}",
        ]
        yield event.plain_result("\n".join(lines))

    # ------------------------------------------------------------ Web API

    def _remove_web_apis(self, *, include_previous: bool = False) -> None:
        """4.30 热重载保留旧路由的下标，会让旧 <record_id> 先匹配新增的 selection。"""
        registry = getattr(self.context, "registered_web_apis", None)
        if not isinstance(registry, list):
            return

        def owned(entry):
            if not isinstance(entry, (tuple, list)) or len(entry) < 2:
                return False
            if not isinstance(entry[0], str) or not entry[0].startswith(f"/{PLUGIN_NAME}/"):
                return False
            owner = getattr(entry[1], "__self__", None)
            return owner is self or (
                include_previous
                and type(owner).__module__ == __name__
                and type(owner).__qualname__ == type(self).__qualname__
            )

        # 仅移除本插件实例的绑定方法。迟到的 terminate 不得清除新版实例的路由。
        registry[:] = [entry for entry in registry if not owned(entry)]

    def _register_web_apis(self) -> None:
        from astrbot.api import web

        self._web = web
        for path, handler, methods, description in (
            ("requests", self.api_requests, ["GET"], "AstrBot 原生模型请求与发起插件统计"),
            ("alerts", self.api_alerts, ["GET", "POST"], "模型报错事件、通知配置与静默"),
            ("alerts/preview", self.api_alert_preview, ["GET"], "按历史逐次请求试算提醒频率"),
            ("analysis", self.api_analysis, ["GET"], "用量、异常与归属分析"),
            ("live", self.api_live, ["GET"], "进行中的请求与写入队列"),
            ("settings", self.api_settings, ["GET", "POST"], "采集、存储、调试与隐私设置"),
            ("pricing/options", self.api_price_options, ["GET"], "按次计价的模型选项与近七天次数"),
            ("records/selection", self.api_selection, ["GET"], "固定导出范围与顺序"),
            ("records/batch", self.api_batch, ["POST"], "批量还原完整记录"),
            ("records/mark", self.api_mark, ["POST"], "收藏记录或保存备注"),
        ):
            self.context.register_web_api(f"/{PLUGIN_NAME}/{path}", handler, methods, description)
        # 静态路由先于动态参数路由 <record_id> 注册，避免任何路由歧义
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/records",
            self.api_records,
            ["GET"],
            "查询 LLM 输入输出记录（分页/多维过滤/排序）",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/records/stats",
            self.api_stats,
            ["GET"],
            "记录统计看板与实时状态",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/records/models/usage",
            self.api_model_usage,
            ["GET"],
            "模型调用明细与用量分析（24h / 3d / 7d / 30d / all）",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/config/cleanup",
            self.api_cleanup_config,
            ["GET", "POST"],
            "读取或更新定时自动清理策略",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/records/export",
            self.api_export,
            ["GET"],
            "按当前过滤条件导出记录（JSON / JSONL）",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/records/delete",
            self.api_delete,
            ["POST"],
            "批量删除、按条件删除或清空记录",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/records/maintenance",
            self.api_maintenance,
            ["POST"],
            "执行存储清理或数据库压缩（VACUUM）",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/config/runtime",
            self.api_runtime_config,
            ["POST"],
            "运行时快速切换记录开关或归属模式",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/records/<record_id>",
            self.api_record_detail,
            ["GET"],
            "查询单条记录完整详情",
        )

    def _q(self, key: str, default=None):
        value = self._web.request.query.get(key, default)
        if value is None or value == "" or value == "undefined" or value == "null":
            return default
        return value

    def _parse_bool_q(self, key: str) -> bool | None:
        raw = self._q(key)
        if raw is None:
            return None
        return self._parse_bool(raw)

    @staticmethod
    def _parse_bool(raw: Any) -> bool:
        s = str(raw).strip().lower()
        if s in ("1", "true", "yes"):
            return True
        if s in ("0", "false", "no"):
            return False
        raise ValueError("布尔参数无效")

    @classmethod
    def _delete_filters(cls, filters: dict) -> dict:
        """拒绝会被忽略的删除条件，避免缩小条件失效后扩大删除范围。"""
        checked = {}
        for key, value in filters.items():
            if key in ("has_output", "has_tools", "has_changes", "pinned", "truncated", "issues"):
                checked[key] = cls._parse_bool(value)
            elif key in ("start_ts", "end_ts"):
                if isinstance(value, bool) or not math.isfinite(float(value)):
                    raise ValueError("时间条件无效")
                checked[key] = float(value)
            elif key == "min_duration" and str(value).isdigit():
                checked[key] = int(value)
            elif (
                key
                in (
                    "umo",
                    "model",
                    "plugin",
                    "keyword",
                    "day",
                    "tool",
                    "event_id",
                    "flag",
                    "status",
                    "umo_exact",
                    "exposed",
                )
                and isinstance(value, str)
                and value.strip()
            ):
                checked[key] = value
            elif key != "sort":
                raise ValueError("删除条件无效")
        if not checked:
            raise ValueError("缺少删除条件")
        return checked

    def _parse_filter_params(self) -> dict[str, Any]:
        start_raw = self._q("start_ts")
        end_raw = self._q("end_ts")
        return {
            "start_ts": float(start_raw) if start_raw is not None else None,
            "end_ts": float(end_raw) if end_raw is not None else None,
            "umo": self._q("umo") or None,
            "plugin": self._q("plugin") or None,
            "model": self._q("model") or None,
            "keyword": self._q("keyword") or None,
            "has_output": self._parse_bool_q("has_output"),
            "has_tools": self._parse_bool_q("has_tools"),
            "has_changes": self._parse_bool_q("has_changes"),
            **{key: self._parse_bool_q(key) for key in ("pinned", "truncated", "issues")},
            **{
                key: self._q(key)
                for key in ("status", "tool", "event_id", "flag", "day", "umo_exact", "exposed")
            },
            "min_duration": int(self._q("min_duration"))
            if self._q("min_duration") is not None
            else None,
            "sort": str(self._q("sort", "ts_desc")),
        }

    async def api_requests(self):
        keys = (
            "window",
            "anchor",
            "through_id",
            "start_ts",
            "end_ts",
            "scope",
            "model",
            "provider",
            "caller",
            "status",
            "page",
            "page_size",
            "rows_only",
        )
        params = {k: self._q(k) for k in keys}
        try:
            data = await self.ledger.fetch(params)
        except (TypeError, ValueError, OverflowError):
            return self._web.error_response("逐次请求统计参数或数据格式无效", status_code=400)
        return self._web.json_response(data)

    async def api_alerts(self):
        result = None
        try:
            if str(self._web.request.method).upper() == "POST":
                body = await self._web.request.json(default=None)
                if not isinstance(body, dict):
                    raise ValueError("需要通知操作参数。")
                body = dict(body)
                revision = body.pop("revision", None)
                if not isinstance(revision, str) or not revision:
                    raise ValueError("请刷新页面后重新确认通知设置。")
                action = body.get("action")
                if action == "configure":
                    await self.monitor.configure(
                        {k: v for k, v in body.items() if k != "action"}, revision=revision
                    )
                elif action == "mute" and set(body) == {"action", "minutes"}:
                    await self.monitor.mute(body["minutes"], revision=revision)
                elif body == {"action": "test", "confirm": True} and body["confirm"] is True:
                    result = await self.monitor.test(revision=revision)
                else:
                    raise ValueError("未知操作或缺少明确的发送确认。")
            data = await self.monitor.summary()
            if str(self._web.request.method).upper() == "GET" and self._q("overview") == "1":
                try:
                    data["recent"] = await asyncio.to_thread(
                        alerts.overview, self.monitor.source, data["now"]
                    )
                except alerts.Unavailable as exc:
                    data["recent"] = {"available": False, "reason": str(exc)}
            if result:
                data["test_result"] = result
            return self._web.json_response(data)
        except ValueError as exc:
            return self._web.error_response(str(exc), status_code=400)
        except alerts.Unavailable as exc:
            return self._web.error_response(str(exc), status_code=503)
        except OSError:
            return self._web.error_response("无法读写通知状态，请检查插件数据目录。", status_code=503)

    async def api_alert_preview(self):
        try:
            data = await self.monitor.preview(str(self._q("window", "7d")))
        except ValueError as exc:
            return self._web.error_response(str(exc), status_code=400)
        except alerts.Unavailable as exc:
            return self._web.json_response({"available": False, "reason": str(exc)})
        return self._web.json_response({"available": True, **data})

    async def api_analysis(self):
        self.recorder.ensure_started()
        window = str(self._q("window", "7d"))
        if window not in insights.WINDOWS:
            return self._web.error_response("时间范围无效", status_code=400)
        data = await asyncio.to_thread(
            self.recorder.storage.dashboard, window, str(self._q("model", ""))
        )
        data["unit"] = "trace_records"
        data["live"] = self.recorder.live()
        return self._web.json_response(data)

    async def api_live(self):
        return self._web.json_response(self.recorder.live())

    async def api_price_options(self):
        return self._web.json_response(await asyncio.to_thread(self.ledger.price_options))

    async def api_settings(self):
        if str(self._web.request.method).upper() == "POST":
            try:
                body = await self._web.request.json(default=None)
                if isinstance(body, dict) and "pricing_revision" in body:
                    body = dict(body)
                    if body.pop("pricing_revision") != pricing.revision(self.config):
                        return self._web.error_response(
                            "价格设置已在别处更改，请刷新并核对后再保存。", status_code=409
                        )
                updates = settings.validate(body, self._parse_bool)
            except (TypeError, ValueError, OverflowError) as exc:
                return self._web.error_response(str(exc), status_code=400)
            if not self._apply_settings(updates):
                return self._web.error_response("保存配置失败，已恢复原值", status_code=500)
        data = settings.values(self.config)
        data["schedule"], data["storage"] = await asyncio.gather(
            asyncio.to_thread(self.recorder.get_cleanup_schedule_info),
            asyncio.to_thread(self.recorder.storage.maintenance_info),
        )
        data["live"] = self.recorder.live()
        return self._web.json_response(data)

    async def api_selection(self):
        try:
            filters = self._parse_filter_params()
            ids = await asyncio.to_thread(self.recorder.storage.selection, **filters)
        except (ValueError, TypeError, OverflowError):
            return self._web.error_response("导出过滤条件无效", status_code=400)
        return self._web.json_response({"ids": ids})

    async def api_batch(self):
        body = await self._web.request.json(default=None)
        ids = body.get("ids") if isinstance(body, dict) else None
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= 30
            or not all(isinstance(k, str) and k for k in ids)
            or not isinstance(body.get("redacted", False), bool)
        ):
            return self._web.error_response(
                "请提供 1 至 30 个记录 ID 和有效脱敏选项", status_code=400
            )
        records = await asyncio.to_thread(
            self.recorder.storage.export_batch, ids, body.get("redacted", False)
        )
        return self._web.json_response({"items": records})

    async def api_mark(self):
        body = await self._web.request.json(default=None)
        if (
            not isinstance(body, dict)
            or not isinstance(body.get("id"), str)
            or not isinstance(body.get("pinned"), bool)
            or not isinstance(body.get("note"), str)
            or len(body["note"]) > 8000
        ):
            return self._web.error_response(
                "请提供记录 ID、收藏状态和备注（最多 8000 字）", status_code=400
            )
        if not await asyncio.to_thread(
            self.recorder.storage.mark, body["id"], body["pinned"], body["note"]
        ):
            return self._web.error_response("记录不存在", status_code=404)
        return self._web.json_response(
            {
                "id": body["id"],
                "pinned": body["pinned"],
                "note": privacy.scrub(body["note"])
                if self.config.get("mask_secrets", True)
                else body["note"],
            }
        )

    async def api_records(self):
        self.recorder.ensure_started()
        try:
            page = max(1, int(self._q("page", 1)))
            page_size = max(1, min(int(self._q("page_size", 20)), 200))
            filters = self._parse_filter_params()
            detail_mode = self._parse_bool_q("full") is True
            redacted = self._parse_bool_q("redacted") is True
        except (TypeError, ValueError):
            return self._web.error_response("参数格式错误", status_code=400)

        items, total = await asyncio.to_thread(
            self.recorder.storage.query,
            page=page,
            page_size=page_size,
            summary=not detail_mode,
            **filters,
        )
        if redacted:
            items = (
                await asyncio.to_thread(
                    lambda: [privacy.prepare(it, self.config, export=True) for it in items]
                )
                if detail_mode
                else []
            )
            if not detail_mode:
                return self._web.error_response("脱敏导出需要 full=true", status_code=400)
        return self._web.json_response(
            {"total": total, "page": page, "page_size": page_size, "items": items}
        )

    async def api_record_detail(self, record_id: str):
        self.recorder.ensure_started()
        record = await asyncio.to_thread(self.recorder.storage.get_detail, record_id)
        if record is None:
            return self._web.error_response("记录不存在", status_code=404)
        if self._q("redacted") in ("true", "1", True):
            record = await asyncio.to_thread(privacy.prepare, record, self.config, export=True)
        # 宿主桥接会把顶层 status=error 识别成 API 失败，因此页面请求明确使用成功信封。
        if self._q("envelope") in ("true", "1", True):
            return self._web.json_response({"status": "ok", "data": record})
        return self._web.json_response(record)

    async def api_stats(self):
        self.recorder.ensure_started()
        try:
            days = max(1, min(int(self._q("days", 30)), 365))
        except (TypeError, ValueError):
            days = 30
        data = await asyncio.to_thread(self.recorder.storage.stats, days)
        data["runtime"] = {
            "enabled": bool(self.config.get("enabled", True)),
            "capture_input": bool(self.config.get("capture_input", True)),
            "capture_output": bool(self.config.get("capture_output", True)),
            "attribution_mode": self.recorder.mode,
            "pending_count": self.recorder.pending_count,
        }
        return self._web.json_response(data)

    async def api_export(self):
        self.recorder.ensure_started()
        try:
            limit = max(1, min(int(self._q("limit", 5000)), 50000))
            filters = self._parse_filter_params()
            fmt = str(self._q("format", "json")).lower()
            redacted = self._parse_bool_q("redacted") is True
        except (TypeError, ValueError):
            return self._web.error_response("参数格式错误", status_code=400)

        if fmt not in ("json", "jsonl"):
            return self._web.error_response("仅支持 json 或 jsonl", status_code=400)
        if callable(getattr(self._web, "stream_response", None)):
            # AstrBot 的同步流迭代器在工作线程执行，避免大批导出阻塞主循环。
            content = self.recorder.storage.iter_export(
                limit=limit, fmt=fmt, redacted=redacted, **filters
            )
            return self._web.stream_response(
                content,
                content_type="application/x-ndjson" if fmt == "jsonl" else "application/json",
                headers={"Content-Disposition": f'attachment; filename="llm_trace_export.{fmt}"'},
            )

        # 旧版 AstrBot 不提供 stream_response。
        items, total = await asyncio.to_thread(
            self.recorder.storage.query,
            page=1,
            page_size=limit,
            summary=False,
            **filters,
        )
        if redacted:
            items = await asyncio.to_thread(
                lambda: [privacy.prepare(it, self.config, export=True) for it in items]
            )
        if fmt == "jsonl":
            body = "\n".join(json.dumps(it, ensure_ascii=False) for it in items)
            try:
                from quart import Response

                return Response(
                    body,
                    mimetype="application/x-ndjson; charset=utf-8",
                    headers={
                        "Content-Disposition": 'attachment; filename="llm_trace_export.jsonl"'
                    },
                )
            except Exception:
                return self._web.json_response(
                    {"format": "jsonl", "count": len(items), "total": total, "content": body}
                )
        return self._web.json_response(
            {
                "exported_at": time.time(),
                "count": len(items),
                "total": total,
                "items": items,
            }
        )

    async def api_delete(self):
        self.recorder.ensure_started()
        try:
            body = await self._web.request.json(default=None)
        except Exception:
            body = None
        if not isinstance(body, dict):
            return self._web.error_response("请求体须为 JSON 对象", status_code=400)

        if sum(key in body for key in ("ids", "filters")) + (body.get("clear_all") is True) != 1:
            return self._web.error_response("请明确指定一种删除方式", status_code=400)
        if body.get("clear_all") is True:
            count = await asyncio.to_thread(self.recorder.storage.delete, clear_all=True)
            return self._web.json_response({"deleted": count})

        filters = body.get("filters")
        if isinstance(filters, dict):
            try:
                filters = self._delete_filters(filters)
            except (TypeError, ValueError, OverflowError):
                return self._web.error_response("删除条件无效", status_code=400)
            count = await asyncio.to_thread(self.recorder.storage.delete, filters=filters)
            return self._web.json_response({"deleted": count})

        record_ids = body.get("ids")
        if not isinstance(record_ids, list) or not record_ids:
            return self._web.error_response("请提供待删除的 ids 数组或过滤条件", status_code=400)
        if len(record_ids) > 1000 or not all(isinstance(i, str) and i.strip() for i in record_ids):
            return self._web.error_response("ids 须为不超过 1000 项的数组", status_code=400)
        count = await asyncio.to_thread(self.recorder.storage.delete, record_ids=record_ids)
        return self._web.json_response({"deleted": count})

    async def api_maintenance(self):
        self.recorder.ensure_started()
        try:
            body = await self._web.request.json(default=None)
        except Exception:
            body = None
        if not isinstance(body, dict) or not body.get("action"):
            return self._web.error_response("请明确指定维护操作", status_code=400)
        action = body["action"]
        if action == "vacuum":
            res = await asyncio.to_thread(self.recorder.storage.vacuum)
            return self._web.json_response({"action": "vacuum", **res})
        if action == "cleanup":
            res = await asyncio.to_thread(self.recorder.storage.cleanup)
            return self._web.json_response({"action": "cleanup", **res})
        return self._web.error_response("不支持的维护操作", status_code=400)

    async def api_runtime_config(self):
        self.recorder.ensure_started()
        try:
            body = await self._web.request.json(default=None)
        except Exception:
            body = None
        if not isinstance(body, dict):
            return self._web.error_response("请求体须为 JSON 对象", status_code=400)
        updates = {}
        if "enabled" in body:
            try:
                updates["enabled"] = self._parse_bool(body["enabled"])
            except ValueError:
                return self._web.error_response("无效的 enabled", status_code=400)
        if "attribution_mode" in body:
            mode = str(body["attribution_mode"]).lower()
            if mode not in ("trace", "diff", "off"):
                return self._web.error_response("无效的 attribution_mode", status_code=400)
            updates["attribution_mode"] = mode
        if not self._apply_settings(updates):
            return self._web.error_response("保存配置失败", status_code=500)
        return self._web.json_response(
            {
                "enabled": bool(self.config.get("enabled", True)),
                "attribution_mode": self.recorder.mode,
            }
        )

    async def api_model_usage(self):
        self.recorder.ensure_started()
        window = str(self._q("window", "24h")).strip().lower()
        model = self._q("model") or None
        try:
            limit = max(1, min(int(self._q("limit", 60)), 200))
        except (TypeError, ValueError):
            limit = 60
        data = await asyncio.to_thread(
            self.recorder.storage.model_usage,
            window=window,
            model=model,
            limit=limit,
        )
        data["unit"] = "trace_records"
        return self._web.json_response(data)

    async def api_cleanup_config(self):
        self.recorder.ensure_started()
        method = str(getattr(self._web.request, "method", "GET") or "GET").upper()
        if method == "POST":
            try:
                body = await self._web.request.json(default=None)
            except Exception:
                body = None
            if not isinstance(body, dict):
                return self._web.error_response("请求体须为 JSON 对象", status_code=400)

            updates = {}
            try:
                for key, setting in (
                    ("enabled", "auto_cleanup_enabled"),
                    ("auto_vacuum", "auto_cleanup_vacuum"),
                ):
                    if key in body:
                        updates[setting] = self._parse_bool(body[key])
                for key, setting, lower, upper in (
                    ("interval_days", "auto_cleanup_interval_days", 1, 365),
                    ("retention_days", "retention_days", 0, 3650),
                    ("max_records", "max_records", 0, 1000000),
                ):
                    if key in body:
                        val = int(str(body[key]))
                        if not lower <= val <= upper:
                            return self._web.error_response(
                                f"{key} 须在 {lower}~{upper} 之间", status_code=400
                            )
                        updates[setting] = val
                if "time" in body:
                    parts = str(body["time"]).strip().split(":")
                    if len(parts) != 2 or not all(p.isdecimal() and len(p) <= 2 for p in parts):
                        return self._web.error_response("清理时间格式须为 HH:MM", status_code=400)
                    hh, mm = map(int, parts)
                    if hh > 23 or mm > 59:
                        return self._web.error_response(
                            "清理时间须在 00:00~23:59 之间", status_code=400
                        )
                    updates["auto_cleanup_time"] = f"{hh:02d}:{mm:02d}"
            except (TypeError, ValueError):
                return self._web.error_response("自动清理设置格式错误", status_code=400)

            if not self._apply_settings(updates):
                return self._web.error_response("保存配置失败", status_code=500)

        info = await asyncio.to_thread(self.recorder.get_cleanup_schedule_info)
        return self._web.json_response(info)
