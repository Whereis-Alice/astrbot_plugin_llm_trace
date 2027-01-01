"""隔离模拟 AstrBot 的钩子接口，不启动机器人、不连接模型。"""

import gc
import logging
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class Request:
    def __init__(self, prompt="示例"):
        self.prompt = prompt
        self.system_prompt = "系统"
        self.contexts = [{"role": "user", "content": "测试历史消息"}]
        self.extra_user_content_parts = []


class Event:
    def __init__(self, message_id):
        self.unified_msg_origin = "synthetic"
        self.message_obj = SimpleNamespace(message_id=message_id)


class Star:
    def __init__(self, context):
        self.context = context


def decorator(*args, **kwargs):
    def decorate(fn):
        fn.command = decorator
        return fn

    return decorate


filters = SimpleNamespace(
    on_llm_request=decorator,
    on_llm_response=decorator,
    on_llm_tool_respond=decorator,
    on_agent_begin=decorator,
    on_agent_done=decorator,
    on_using_llm_tool=decorator,
    on_decorating_result=decorator,
    after_message_sent=decorator,
    command_group=decorator,
    permission_type=decorator,
    PermissionType=SimpleNamespace(ADMIN=1),
)
provider = SimpleNamespace(ProviderRequest=Request, LLMResponse=object)
sdk = {
    "astrbot.api": SimpleNamespace(AstrBotConfig=dict, logger=logging.getLogger("trace.tests")),
    "astrbot.api.event": SimpleNamespace(AstrMessageEvent=Event, filter=filters),
    "astrbot.api.provider": provider,
    "astrbot.api.star": SimpleNamespace(Context=object, Star=Star),
    "astrbot.core.provider.entities": provider,
    "astrbot.core.star.star": SimpleNamespace(star_map={}),
    # 本机可能安装了完整 AstrBot。模拟导入时不要触发真实宿主的目录和配置初始化。
    "astrbot.core.utils.astrbot_path": None,
}
with patch.dict(sys.modules, sdk):
    from astrbot_plugin_llm_trace import attribution, main


class AttributionTests(unittest.TestCase):
    def setUp(self):
        self.original = Request.__setattr__
        self.addCleanup(attribution.reset)

    def test_sibling_module_and_reload(self):
        names = {
            "data.plugins.foo.main": SimpleNamespace(name="foo"),
            "data.plugins.bar.main": SimpleNamespace(name="bar"),
        }
        with patch.dict(attribution.star_map, names):
            lookup = attribution._plugin_name_from_module_path
            self.assertEqual(lookup("data.plugins.bar.utils"), "bar")
            self.assertIsNone(lookup("data.plugins.bar2.utils"))
            attribution.star_map["data.plugins.bar.main"] = SimpleNamespace(name="renamed")
            self.assertEqual(lookup("data.plugins.bar.utils"), "renamed")

    def test_trace_and_diff_do_not_mix(self):
        a, b = Request(), Request()
        attribution.begin(a, "trace")
        attribution.begin(b, "diff")
        with patch.object(attribution, "resolve_caller_plugin", return_value="example"):
            a.prompt += "追加"
            a.contexts[0]["content"] += "变更"
            a.extra_user_content_parts.append({"type": "text", "text": "额外内容"})
            b.prompt += "未追踪"
        result = attribution.finish(a, "trace")
        self.assertIs(Request.__setattr__, self.original)
        self.assertIs(type(a.contexts[0]), dict)
        self.assertEqual(result["prompt_annotations"][0]["plugin"], "example")
        self.assertEqual(result["context_annotations"][0]["before"], "测试历史消息")
        self.assertEqual(result["extra_part_annotations"][0]["source"], "example")
        self.assertIsNone(attribution.finish(b, "diff")["prompt_annotations"][0]["plugin"])

    def test_failed_analysis_restores_class(self):
        r = Request()
        attribution.begin(r, "trace")
        with patch.object(attribution, "_analyze", side_effect=ValueError):
            with self.assertRaises(ValueError):
                attribution.finish(r, "trace")
        self.assertIs(Request.__setattr__, self.original)
        self.assertIs(type(r.contexts), list)

    def test_stale_and_parallel_sessions(self):
        a, b = Request(), Request()
        attribution.begin(a, "trace")
        attribution.begin(b, "trace")
        attribution._sessions[id(a)].ts -= 700
        attribution.sweep_stale()
        self.assertIs(type(a.contexts), list)
        self.assertIs(type(b.contexts), attribution.TraceList)
        self.assertIsNot(Request.__setattr__, self.original)
        self.assertIsNone(attribution.finish(b, "off"))
        self.assertIs(Request.__setattr__, self.original)

    def test_preserve_prior_setter(self):
        calls = []

        def setter(req, k, v):
            calls.append(k)
            object.__setattr__(req, k, v)

        r = Request()
        with patch.object(Request, "__setattr__", setter):
            attribution.begin(r, "trace")
            r.prompt = "变化"
            attribution.finish(r, "off")
            self.assertIn("prompt", calls)
            self.assertIs(Request.__setattr__, setter)


class HooksTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = {"storage_dir": folder.name, "enable_webapi": False}
        context = SimpleNamespace(
            get_current_chat_provider_id=AsyncMock(return_value="demo"),
            conversation_manager=SimpleNamespace(
                get_curr_conversation_id=AsyncMock(return_value="fake")
            ),
        )
        self.plugin = main.LlmTracePlugin(context, self.config)
        self.rec = self.plugin.recorder
        self.store = self.rec.storage
        self.plugin._web = SimpleNamespace(
            request=SimpleNamespace(query={}, method="POST", json=AsyncMock()),
            json_response=lambda data: data,
            error_response=lambda message, status_code: {"error": status_code},
        )
        await self.plugin.initialize()
        self.addAsyncCleanup(self.plugin.terminate)

    async def submit(self, event, text="示例"):
        req = Request(text)
        await self.plugin.on_request_base(event, req)
        await self.plugin.on_request_final(event, req)

    async def respond(self, event, text="示例输出"):
        await self.plugin.on_response(
            event,
            SimpleNamespace(
                completion_text=text,
                raw_completion={
                    "model": "example",
                    "usage": {"input_tokens": 5, "output_tokens": 3},
                },
            ),
        )

    async def test_hot_reload_routes_and_unload(self):
        old = self.plugin
        ctx = old.context
        prefix = "/" + main.PLUGIN_NAME + "/records/"
        foreign = ("/other/records", old.api_records, ["GET"], "")
        unrelated = (prefix + "other", lambda: None, ["GET"], "")
        registry = ctx.registered_web_apis = [
            foreign,
            (prefix + "<record_id>", old.api_record_detail, ["GET"], ""),
            unrelated,
        ]

        def register(route, handler, methods, description):
            item = (route, handler, methods, description)
            for i, entry in enumerate(registry):
                if (entry[0], entry[2]) == (route, methods):
                    registry[i] = item
                    return
            registry.append(item)

        ctx.register_web_api = register
        with patch.dict(sys.modules, {"astrbot.api": SimpleNamespace(web=old._web)}):
            plugin = main.LlmTracePlugin(ctx, {**self.config, "enable_webapi": True})
        self.addAsyncCleanup(plugin.terminate)
        old._remove_web_apis()
        self.assertEqual(registry[:2], [foreign, unrelated])
        paths = [r[0] for r in registry]
        self.assertEqual(paths.count(prefix + "<record_id>"), 1)
        self.assertLess(paths.index(prefix + "selection"), paths.index(prefix + "<record_id>"))
        handler = registry[paths.index(prefix + "selection")][1]
        self.assertIs(handler.__self__, plugin)
        self.assertEqual(await handler(), {"ids": []})
        plugin._remove_web_apis()
        self.assertEqual(registry, [foreign, unrelated])

    async def test_full_round_trip(self):
        e = Event(123)
        await self.submit(e)
        await self.plugin.on_tool_respond(e, "demo", {}, "测试工具")
        await self.respond(e)
        record = self.store.query()[0][0]
        self.assertEqual(record["event_id"], "123")
        self.assertEqual(record["tool_turns"][0]["result"], "测试工具")
        self.assertEqual(record["output"]["usage"]["total_tokens"], 8)
        self.assertEqual(record["provider"]["model"], "example")
        self.assertEqual(self.rec.pending_count, 0)

    async def test_mode_change_during_request(self):
        r, e = Request(), Event(1)
        original = Request.__setattr__
        await self.plugin.on_request_base(e, r)
        self.config["enabled"] = False
        await self.plugin.on_request_final(e, r)
        self.assertIs(Request.__setattr__, original)
        self.assertIs(type(r.contexts), list)
        self.assertEqual(self.rec.pending_count, 0)

    async def test_reused_object_id(self):
        old, current = Event(10), Event(20)
        await self.submit(old, "old")
        # 模拟两次事件在同一地址先后创建，不能错配旧输入和新输出。
        self.rec._pending[id(current)] = self.rec._pending.pop(id(old))
        del old
        gc.collect()
        await self.submit(current, "current")
        await self.plugin.on_tool_respond(current, "demo", {}, "工具")
        await self.respond(current)
        await self.rec._flush_pending()
        rows = {r["event_id"]: r for r in self.store.query()[0]}
        self.assertIsNone(rows["10"]["output"])
        self.assertEqual(rows["10"]["tool_turns"], [])
        self.assertEqual(rows["20"]["output"]["text"], "示例输出")
        self.assertEqual(len(rows["20"]["tool_turns"]), 1)
        self.assertEqual(self.rec.pending_count, 0)

    async def test_output_only(self):
        self.config["capture_input"] = False
        e = Event(0)
        await self.submit(e)
        await self.respond(e)
        record = self.store.query()[0][0]
        self.assertIsNone(record["input"])
        self.assertEqual(record["event_id"], "0")

    async def test_stop_flushes_all(self):
        e = Event(1)
        await self.submit(e, "a")
        await self.submit(e, "b")
        await self.plugin.terminate()
        self.assertEqual(self.store.query(has_output=False)[1], 2)
        self.assertIsNone(self.rec._sweep_task)

    async def test_invalid_settings_do_not_partially_apply(self):
        before = dict(self.config)
        req = self.plugin._web.request
        req.json.return_value = {"enabled": False, "attribution_mode": "bad"}
        self.assertEqual((await self.plugin.api_runtime_config())["error"], 400)
        self.assertEqual(self.config, before)
        req.json.return_value = {
            "enabled": False,
            "retention_days": 1,
            "max_records": -1,
        }
        self.assertEqual((await self.plugin.api_cleanup_config())["error"], 400)
        self.assertEqual(self.config, before)
        req.json.return_value = {"enabled": "false", "interval_days": 3, "time": "6:07"}
        cfg = await self.plugin.api_cleanup_config()
        self.assertEqual((cfg["time"], cfg["enabled"], cfg["interval_days"]), ("06:07", False, 3))

    async def test_validate_delete(self):
        await self.respond(Event(1))
        req = self.plugin._web.request
        for body in (
            {"filters": {"start_ts": 0, "has_tools": "oops"}},
            {"filters": {"start_ts": 0, "typo": False}},
            {"ids": ["abc"], "clear_all": True},
            {"filters": {"sort": "ts_desc"}},
        ):
            req.json.return_value = body
            self.assertEqual((await self.plugin.api_delete())["error"], 400)
        self.assertEqual(self.store.query()[1], 1)
        req.json.return_value = {"filters": {"has_tools": "false"}}
        self.assertEqual(await self.plugin.api_delete(), {"deleted": 1})
        req.json.return_value = {}
        self.assertEqual((await self.plugin.api_maintenance())["error"], 400)


if __name__ == "__main__":
    unittest.main()
