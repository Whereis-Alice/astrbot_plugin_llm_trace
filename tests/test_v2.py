"""v2 回归。所有路径指向隔离测试库。"""

import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import test_hooks as hooks
from astrbot_plugin_llm_trace import privacy, settings
from astrbot_plugin_llm_trace.storage import Storage
from astrbot_plugin_llm_trace.writer import WriteQueue
from astrbot_plugin_llm_trace.ledger import RequestLedger, utc


def example(i):
    names = [f"plug_{n}" for n in range(12)]
    return {
        "id": str(i),
        "ts": time.time() - i * 10,
        "event_id": "evt" + str(i),
        "trace_id": "trace" + str(i),
        "status": "completed",
        "duration_ms": 900,
        "provider": {"model": "test", "id": "p"},
        "meta": {"capture_profile": "full", "schema": 2},
        "input": {
            "prompt": "完整请求 猫咪",
            "system_prompt": {"text": "🐱很长的提示词" * 16000},
            "available_tools": [
                {
                    "name": "example",
                    "owner": "sample",
                    "parameters": {"type": "object"},
                    "description": "天气查询" * 900,
                }
            ],
            "messages": [
                {
                    "role": "assistant",
                    "content": "历史正文",
                    "tool_calls": [
                        {"function": {"name": "example", "arguments": "sensitive argument"}}
                    ],
                }
            ],
            "plugin_changes": [
                {"plugin": p, "op": "新增", "fragment": "相同的测试片段" * 20} for p in names
            ],
        },
        "output": {
            "role": "assistant",
            "text": "完整响应",
            "reasoning": "reason",
            "usage": {"prompt_tokens": 23, "completion_tokens": 6},
            "raw_completion": {"x": "secret value"},
        },
        "agent": {
            "usage": {"input_other": 30, "input_cached": 20, "output": 7},
            "steps": 3,
            "first_token_ms": 35,
        },
        "session": {
            "sender_id": "sender1",
            "sender_name": "小李",
            "umo": "demo:FriendMessage:354",
            "conversation_id": "cid",
        },
        "tool_turns": [
            {
                "tool": "example",
                "args": {"q": "sensitive argument"},
                "result": "合成结果",
                "duration_ms": 100,
            }
            for _ in range(3)
        ],
        "timeline": [{"label": "已处理"}],
    }


class DataTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = {
            "storage_dir": folder.name,
            "max_record_size_kb": 200,
            "capture_profile": "full",
        }
        self.db = Storage(None, self.cfg)
        self.addCleanup(self.db.close)

    def test_roundtrip_and_refs(self):
        a = example(1)
        a["input"]["prompt"] = "🐱" * 80000 + "结尾"
        b = {**a, "id": "2"}
        self.db.write_many([(a, False), (b, False)])
        self.assertEqual(self.db.get_record("1"), a)
        self.assertEqual(self.db.get_record("2"), b)
        self.assertEqual(len(self.db.get_detail("2")["analysis"]["plugins_all"]), 12)
        self.assertGreater(self.db.maintenance_info()["avoided_bytes"], 200 * 1024)
        self.assertEqual(self.db.delete(["1"]), 1)
        self.assertEqual(self.db.get_record("2"), b)
        self.assertEqual(self.db.maintenance_info()["avoided_bytes"], 0)
        self.db.mark("2", True, "测试备注")
        c = {**b, "input": {"prompt": "新内容"}}
        self.db.write_many([(c, True)])
        self.assertEqual(self.db.get_detail("2")["mark"]["note"], "测试备注")
        self.assertEqual(self.db.maintenance_info()["part_count"], 0)
        self.db.delete(["2"])
        self.db.write_many([(c, True)])
        self.assertIsNone(self.db.get_record("2"))

    def test_aux_usage_and_drilldown(self):
        self.cfg["price_table"] = '{"test":{"input":2,"cached":1,"output":4,"limit":128000}}'
        self.db.write(example(1))
        detail = self.db.get_detail("1")
        a = detail["analysis"]
        self.assertEqual(a["context_limit"], 128000)
        self.assertEqual(a["usage"]["total_tokens"], 57)
        self.assertAlmostEqual(a["usage"]["cost"], 108 / 1e6)
        self.assertEqual(detail["output"]["usage"]["prompt_tokens"], 23)
        self.assertEqual(a["duplicates"], [list(range(12))])
        for kwargs in [
            {"issues": True},
            {"event_id": "evt1"},
            {"tool": "example"},
            {"exposed": "example"},
            {"flag": "tool_loop"},
            {"flag": "duplicate"},
            {"umo_exact": "demo:FriendMessage:354"},
            {"status": "completed"},
            {"min_duration": 900},
            {"plugin": "plug_11"},
        ]:
            self.assertEqual(self.db.selection(**kwargs), ["1"], kwargs)
        self.assertEqual(self.db.selection(truncated=True), [])
        stats = self.db.dashboard("all")
        self.assertEqual(stats["tools"][0]["calls"], 3)
        self.assertEqual(stats["tools"][0]["exposed"], 1)
        self.assertEqual(stats["tools"][0]["streak"], 3)
        self.assertEqual(stats["models"][0]["tokens"], 57)
        self.assertEqual(stats["totals"]["p99"], 900)
        self.assertEqual(stats["models"][0]["cache"], 20)
        self.assertEqual(self.db.dashboard("all", "other")["totals"]["calls"], 0)

    def test_per_call_is_not_estimated_from_record_count_or_shared_with_modifiers(self):
        self.cfg["price_table"] = '{"test":{"input":2,"cached":1,"output":4,"limit":128000}}'
        self.db.write(example(1))
        self.assertEqual(self.db.dashboard("all")["totals"]["priced"], 1)
        self.cfg["per_call_prices"] = [{"model": "test", "provider": "p", "price": 0.03}]
        detail = self.db.get_detail("1")["analysis"]
        self.assertEqual(detail["context_limit"], 128000)
        self.assertEqual(detail["usage"]["unit_price"], 0.03)
        self.assertIsNone(detail["usage"]["cost"])
        stats = self.db.dashboard("all")
        self.assertEqual(stats["totals"]["priced"], 0)
        self.assertEqual(stats["totals"]["per_call_records"], 1)
        self.assertTrue(all(item["priced"] == 0 for item in stats["plugins"]))
        self.cfg["per_call_prices"][0]["provider"] = "other"
        self.assertEqual(self.db.dashboard("all")["totals"]["priced"], 1)

    def test_policy(self):
        self.cfg.update(retention_days=7, error_retention_days=21)
        self.db.write_many(
            [
                ({**example(i), "ts": time.time() - 86400 * 10, "status": state}, False)
                for i, state in enumerate(["completed", "cancelled", "completed", "error"])
            ]
        )
        self.assertTrue(self.db.mark("2", True, "收藏"))
        self.assertEqual(self.db.cleanup()["expired"], 1)
        self.assertEqual(self.db.selection(pinned=True), ["2"])
        self.assertEqual(set(self.db.selection()), {"1", "2", "3"})
        self.cfg["max_records"] = 1
        self.assertEqual(self.db.cleanup()["trimmed"], 2)
        self.assertEqual(self.db.selection(), ["2"])
        self.cfg["max_disk_mb"] = 1
        self.db.cleanup()
        self.assertEqual(self.db.selection(), ["2"])

    def test_backfill_and_fts_repair(self):
        a = example(5)
        self.db.write(a)
        with self.db._connect(write=True) as c:
            data = c.execute("SELECT payload_blob FROM records").fetchone()[0]
            c.execute("DELETE FROM trace_aux")
            c.execute("DELETE FROM meta WHERE key='trace_fts_verified'")
            if self.db._has_fts5:
                c.execute("INSERT INTO records_fts(records_fts) VALUES('delete-all')")
        self.db.close()
        db = Storage(None, self.cfg)
        self.addCleanup(db.close)
        if db._fts_pending:
            self.assertEqual(db.query(keyword="完整请求")[1], 1)
            self.assertEqual(db.verify_search_index(), "rebuilt")
            self.assertTrue(db._has_fts5)
        self.assertEqual(db.backfill(), 1)
        self.assertEqual(db.backfill(), 0)
        with db._connect() as c:
            self.assertEqual(c.execute("SELECT payload_blob FROM records").fetchone()[0], data)
        self.assertEqual(db.query(keyword="完整请求")[1], 1)
        self.assertEqual(db.get_record("5"), a)

    def test_profiles(self):
        a = example(1)
        a["meta"]["capture_profile"] = "standard"
        self.cfg["max_record_size_kb"] = 12
        a["agent_messages"] = [{"role": "user", "content": "x" * 17000}]
        self.db.write(a)
        rec = self.db.get_detail("1")
        self.assertTrue(rec["truncated"])
        self.assertTrue(rec["truncation"]["fields"])
        self.assertLessEqual(rec["analysis"]["raw_bytes"], 12288)
        self.assertGreater(rec["analysis"]["original_bytes"], 200 * 1024)
        a["meta"]["capture_profile"] = "lean"
        self.db.write(a)
        rec = self.db.get_record("1")
        self.assertNotIn("agent_messages", rec)
        self.assertNotIn("messages", rec["input"])
        self.assertNotIn("args", rec["tool_turns"][0])
        self.assertTrue(rec["truncated"])

    def test_redacted_export_and_no_mutation(self):
        a = example(1)
        self.db.write(a)
        self.db.mark("1", True, "personal note")
        for obj in (
            self.db.export_batch(["1"], True)[0],
            json.loads(b"".join(self.db.iter_export(limit=1, fmt="jsonl", redacted=True))),
        ):
            raw = json.dumps(obj)
            self.assertNotIn("personal note", raw)
            self.assertNotIn("sender1", raw)
            self.assertNotIn("sensitive argument", raw)
            self.assertNotIn("secret value", raw)
            self.assertEqual(obj["input"]["prompt"], a["input"]["prompt"])
            self.assertEqual(obj["input"]["available_tools"], a["input"]["available_tools"])
        self.assertEqual(self.db.get_record("1"), a)
        self.assertEqual(self.db.export_batch(["1"])[0]["mark"]["note"], "personal note")

    def test_pricing_and_hiding(self):
        for raw in [
            "[]",
            '{"a":{"input":-1,"output":1}}',
            '{"a":{"input":1}}',
            '{"a":{"input":0,"output":true}}',
        ]:
            with self.assertRaises(ValueError):
                privacy.pricing_table(raw)
        a = example(1)
        self.cfg.update(hidden_tools="example", capture_reasoning=False)
        a["output_changes"] = [{"plugin": "test", "before": {"reasoning": "sensitive thought"}}]
        a["input"]["prompt"] = "password=synthetic42"
        self.db.write(a)
        raw = json.dumps(self.db.get_record("1"))
        for value in ["synthetic42", "sensitive thought", "secret value", "sensitive argument"]:
            self.assertNotIn(value, raw)

    def test_modes_and_exclusions(self):
        updates = settings.validate({"debug_session": "test", "debug_minutes": 3}, bool)
        self.assertEqual(privacy.mode_for(updates, "test"), "debug")
        self.assertEqual(privacy.mode_for(updates, "other"), "full")
        self.assertEqual(privacy.mode_for({**updates, "debug_until": 1}, "test"), "full")
        with self.assertRaises(ValueError):
            settings.validate({"debug_minutes": 10}, bool)
        with self.assertRaises(ValueError):
            settings.validate({"storage_dir": "fake"}, bool)
        event = NS(unified_msg_origin="g:GroupMessage:1", get_group_id=lambda: "1")
        self.assertFalse(privacy.allowed(event, {"exclude_groups": "1,2"}))
        self.assertTrue(privacy.allowed(event, {"exclude_private": True}))
        self.assertFalse(privacy.allowed(hooks.Event(1), {"exclude_private": True}))


class FakeSpan:
    trace_id = "trace"

    def record(self, action, **kw):
        return action


class FlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.cfg = {
            "storage_dir": self.folder.name,
            "enable_webapi": False,
            "auto_cleanup_enabled": False,
        }
        self.p = hooks.main.LlmTracePlugin(
            NS(get_current_chat_provider_id=AsyncMock(return_value="provider")), self.cfg
        )
        self.r = self.p.recorder
        self.db = self.r.storage
        await self.p.initialize()
        self.addAsyncCleanup(self.p.terminate)
        self.e = hooks.Event("a")
        self.e.trace = FakeSpan()
        self.ctx = NS(
            messages=[{"role": "user", "content": "agent"}],
            run_end_reason="completed",
            run_error=None,
        )

    async def submit(self, event=None):
        event = event or self.e
        req = hooks.Request("🐱你好")
        await self.p.on_request_base(event, req)
        for i in range(15):
            req.prompt += str(i)
            req.system_prompt += f"添加{i}"
            event.trace.record(
                "handler_end", plugin=f"plug_{i}", hook="OnLLMRequestEvent", status="success"
            )
        await self.p.on_request_final(event, req)
        await self.p.agent_begin(event, self.ctx)
        return req

    async def test_phases(self):
        req = await self.submit()
        arg = {"location": "abc"}
        await self.p.tool_start(self.e, "weather", arg)
        self.assertEqual(self.r.live()["pending"][0]["tool"], "weather")
        arg["location"] = "def"
        await self.p.on_tool_respond(
            self.e,
            "weather",
            arg,
            NS(isError=False, structuredContent={"unit": "C"}, content=[NS(text="晴")]),
        )
        response = NS(
            role="assistant",
            completion_text="原始回复",
            tools_call_args=[],
            usage={"input_cached": 1, "input_other": 2, "output": 3},
        )
        await self.p.on_response(self.e, response)
        response.completion_text = "更新"
        self.e.trace.record("handler_end", hook="OnLLMResponseEvent", plugin="format")
        await self.p.response_final(self.e, response)
        self.ctx.messages.append({"role": "assistant", "content": "更新"})
        await self.p.agent_done(self.e, self.ctx, response)
        self.e.get_result = lambda: NS(chain=[NS(text="结果")])
        await self.p.decorate_begin(self.e)
        await self.p.decorate_end(self.e)
        self.e.trace.record("response_sent", message="结果", streaming=True, truncated=True)
        await self.p.after_sent(self.e)
        item = self.db.query()[0][0]
        self.assertEqual(item["input"]["prompt"], req.prompt)
        self.assertEqual(len(item["input"]["plugin_changes"]), 30)
        self.assertEqual(len(self.db.query(summary=True)[0][0]["plugins"]), 16)
        self.assertEqual(item["status"], "completed")
        self.assertEqual(item["tool_turns"][0]["args"]["location"], "abc")
        self.assertEqual(item["tool_turns"][0]["final_args"]["location"], "def")
        self.assertNotIn("arg_id", item["tool_turns"][0])
        self.assertEqual(item["output"]["text"], "原始回复")
        self.assertEqual(len(item["agent_final_messages"]), 2)
        self.assertEqual(item["stages"]["after_response"]["text"], "更新")
        self.assertTrue(item["stages"]["sent"][0]["truncated"])
        self.db.delete([item["id"]])
        await self.p.after_sent(self.e)
        self.assertEqual(self.db.selection(), [])
        await self.p.terminate()
        self.assertNotIn("record", vars(self.e.trace))

    async def test_failure_reasons(self):
        for i, reason in enumerate(["error", "max_steps", "cancelled"]):
            e = hooks.Event(i)
            e.trace = FakeSpan()
            await self.submit(e)
            self.ctx.run_end_reason = reason
            await self.p.agent_done(
                e, self.ctx, NS(role="err", completion_text="错误内容") if i == 0 else None
            )
        rows = self.db.query()[0]
        self.assertEqual({r["status"] for r in rows}, {"error", "max_steps", "cancelled"})
        self.assertEqual(self.r.pending_count, 0)
        self.assertEqual(len(self.db.selection(issues=True)), 3)

    async def test_stopped_before_final(self):
        req = hooks.Request("被中止的输入")
        await self.p.on_request_base(self.e, req)
        self.e.is_stopped = lambda: True
        await self.r._flush_pending()
        self.assertEqual(self.db.query()[0][0]["status"], "stopped")
        self.assertNotIn("record", vars(self.e.trace))

    async def test_timeout_and_late_reply(self):
        await self.submit()
        self.r._pending_for(self.e).perf_start -= 700
        await self.r._flush_pending()
        rid = self.db.selection(status="timeout")[0]
        self.assertEqual(len(self.db.selection()), 1)
        reply = NS(completion_text="延迟")
        await self.p.on_response(self.e, reply)
        await self.p.agent_done(self.e, self.ctx, reply)
        self.assertEqual(self.db.selection(), [rid])
        self.assertEqual(self.db.get_record(rid)["status"], "completed")
        self.assertEqual(self.db.get_record(rid)["output"]["text"], "延迟")

    async def test_multiple_responses_same_event(self):
        await self.submit()
        for label in ("第一轮", "第二轮"):
            reply = NS(completion_text=label)
            await self.p.on_response(self.e, reply)
            await self.p.response_final(self.e, reply)
        await self.p.agent_done(self.e, self.ctx, reply)
        item = self.db.query()[0][0]
        self.assertEqual(self.db.selection(), [item["id"]])
        self.assertEqual(item["output"]["text"], "第二轮")
        self.assertEqual(item["responses"][0]["output"]["text"], "第一轮")
        await self.submit()
        await self.p.on_response(self.e, reply)
        await self.p.terminate()
        self.assertEqual(len(self.db.selection()), 2)
        self.assertNotIn("record", vars(self.e.trace))

    async def test_hidden_thoughts_and_tool_args(self):
        self.cfg.update(hidden_tools="example", capture_reasoning=False)
        req = hooks.Request("普通输入")
        await self.p.on_request_base(self.e, req)
        req.contexts[0]["content"] = [
            {"type": "text", "text": "正常"},
            {"type": "think", "think": "test-thought"},
        ]
        req.contexts[0]["tool_calls"] = [
            {"function": {"name": "example", "arguments": "test-argument"}}
        ]
        self.ctx.messages = req.contexts
        self.e.trace.record("handler_end", hook="OnLLMRequestEvent", plugin="extra")
        await self.p.on_request_final(self.e, req)
        await self.p.agent_begin(self.e, self.ctx)
        await self.p.agent_done(
            self.e,
            self.ctx,
            NS(role="assistant", completion_text="普通输出", reasoning_content="test-thought"),
        )
        data = json.dumps(self.db.query()[0], ensure_ascii=False)
        for v in ["test-thought", "test-argument"]:
            self.assertNotIn(v, data)
        self.assertIn("普通输入", data)
        self.assertIn("正常", data)

    async def test_batch_retry(self):
        calls = []

        def flaky(items):
            calls.append(len(items))
            if len(calls) == 1:
                raise sqlite3.OperationalError("busy")

        writer = WriteQueue(NS(write_many=flaky), lambda m: None)
        results = await asyncio.gather(*(writer.save({"id": str(i)}) for i in range(32)))
        await writer.close()
        self.assertTrue(all(results))
        self.assertEqual(writer.health["retries"], 1)
        self.assertEqual(writer.health["writes"], 32)
        self.assertLess(writer.health["batches"], 32)


class LedgerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "native.db"
        con = sqlite3.connect(self.path)
        self.addCleanup(con.close)
        con.executescript("""CREATE TABLE chat_request_stats(id INTEGER PRIMARY KEY, created_at TEXT, provider_id TEXT, provider_model TEXT, umo TEXT, conversation_id TEXT, plugin_id TEXT, status TEXT, token_input_other INTEGER, token_input_cached INTEGER, token_output INTEGER, duration REAL, time_to_first_token REAL);
           CREATE TABLE provider_stats(agent_type TEXT, created_at TEXT);
           INSERT INTO provider_stats VALUES('internal','2025-11-01 01:01:01');""")
        self.ts = time.time() - 300
        rows = [
            (
                i,
                utc(self.ts),
                "source" + str(i % 2),
                "test",
                "p:FriendMessage:user",
                "cid",
                "org/plug" if i % 2 == 0 else None,
                state,
                10 if i != 2 else None,
                4 if i != 2 else None,
                5 if i != 2 else None,
                0.6,
                None,
            )
            for i, state in enumerate(
                ("completed", "error", "completed", "aborted", "completed"), 1
            )
        ]
        con.executemany("INSERT INTO chat_request_stats VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
        self.reader = RequestLedger(
            {"exclude_private": True}, path=self.path, writer=NS(flush=AsyncMock())
        )
        self.con = con

    async def test_exact_counts_without_tokens_or_timestamp_dedup(self):
        r = await self.reader.fetch({"window": "all", "page_size": 1})
        self.assertTrue(r["flushed"])
        self.assertEqual(r["total"], 5)
        self.assertEqual(r["coverage"]["legacy_turns"], 1)
        self.assertEqual(r["totals"]["known"], 4)
        self.assertEqual(r["totals"]["plugin_calls"], 2)
        self.assertEqual(r["statuses"], {"completed": 3, "error": 1, "aborted": 1})
        self.assertEqual(r["totals"]["tokens"], 76)
        self.assertEqual(r["items"][0]["umo"], privacy.MASK)
        self.assertEqual(self.reader.read({"scope": "unassigned"})["total"], 3)
        self.assertEqual(self.reader.read({"caller": "org/plug"})["total"], 2)
        self.assertEqual(self.reader.read({"status": "error"})["total"], 1)
        self.assertEqual(self.reader.read({"provider": "source0"})["total"], 2)
        self.assertEqual(
            self.reader.read({"window": "custom", "start_ts": self.ts - 1, "end_ts": self.ts + 1})[
                "total"
            ],
            5,
        )
        self.assertEqual(
            self.con.execute("SELECT COUNT(*) FROM chat_request_stats").fetchone()[0], 5
        )

    def test_price_without_usage_and_filtered_group_totals(self):
        self.reader.config.update(
            price_table='{"*":{"input":2,"output":6,"cached":1}}',
            per_call_prices=[
                {"model": "test", "price": 0.02},
                {"model": "test", "provider": "source0", "price": 0.07, "charge": "all"},
            ],
        )
        result = self.reader.read({"window": "all"})
        self.assertEqual(result["total"], 5)
        self.assertEqual(result["totals"]["per_call_billed"], 5)
        self.assertEqual(result["totals"]["per_call_matched"], 5)
        self.assertEqual(result["totals"]["token_priced"], 0)
        self.assertEqual(result["totals"]["cost"], 0.2)
        self.assertTrue(result["checked"])
        self.assertEqual([r["cost"] for r in result["items"]], [0.02, 0.07, 0.02, 0.07, 0.02])
        for key in ("series", "models", "providers", "callers", "combinations"):
            self.assertAlmostEqual(sum(row["cost"] for row in result[key]), 0.2)
        error = self.reader.read({"status": "error"})["items"][0]
        self.assertIsNone(error["token_output"])
        self.assertEqual(error["cost"], 0.07)
        self.assertEqual(error["currency"], "CNY")
        self.assertTrue(error["billable"])
        self.assertEqual(self.reader.read({"scope": "plugin"})["totals"]["cost"], 0.14)
        self.assertEqual(self.reader.read({"scope": "unassigned"})["totals"]["cost"], 0.06)
        options = self.reader.price_options()
        self.assertTrue(options["available"])
        self.assertEqual(sum(x["calls"] for x in options["items"]), 5)
        self.assertEqual(sum(x["completed"] for x in options["items"]), 3)
        self.assertEqual(set(options["items"][0]), {"model", "provider", "calls", "completed"})

    def test_only_completed_mixed_rates_and_precise_export(self):
        self.reader.config.update(
            currency="USD",
            price_table='{"*":{"input":2,"output":6,"cached":1}}',
            per_call_prices=[{"model": "test", "price": 0.000000001}],
        )
        self.con.execute("UPDATE chat_request_stats SET provider_model='other' WHERE id=1")
        self.con.execute("UPDATE chat_request_stats SET token_output=NULL WHERE id=3")
        self.con.commit()
        full = self.reader.read({})
        totals = full["totals"]
        self.assertEqual(totals["cost"], 0.000054002)
        self.assertEqual(totals["per_call_cost"], 0.000000002)
        self.assertEqual(totals["token_cost"], 0.000054)
        self.assertEqual(totals["per_call_matched"], 4)
        self.assertEqual(totals["per_call_billed"], 2)
        self.assertEqual(totals["token_priced"], 1)
        self.assertEqual(totals["priced"], 5)
        for i in (1, 3):
            self.assertFalse(full["items"][i]["billable"])
            self.assertEqual(full["items"][i]["cost"], 0)
        exp = self.reader.read(
            {"anchor": full["anchor"], "through_id": full["through_id"], "rows_only": True}
        )
        self.assertEqual(exp["items"], full["items"])
        self.assertEqual(exp["pricing_revision"], full["pricing_revision"])
        self.assertTrue(all(row["currency"] == "USD" for row in exp["items"]))
        self.reader.config["per_call_prices"][0]["price"] = 0
        free = self.reader.read({"model": "test"})
        self.assertNotEqual(exp["pricing_revision"], free["pricing_revision"])
        self.assertEqual(free["totals"]["cost"], 0)
        self.assertEqual(free["totals"]["priced"], 4)
        self.assertEqual(free["total"], 4)

    def test_pages_are_fixed_and_no_dupes(self):
        params = {"window": "all", "page_size": 2}
        r = self.reader.read(params)
        params.update(through_id=r["through_id"], anchor=r["anchor"], rows_only=True)
        self.con.execute(
            "INSERT INTO chat_request_stats(id,created_at,provider_id,provider_model,status) VALUES(6,?,'p','m','completed')",
            (utc(self.ts),),
        )
        self.con.commit()
        ids = [
            row["id"] for i in (1, 2, 3) for row in self.reader.read({**params, "page": i})["items"]
        ]
        self.assertEqual(ids, [5, 4, 3, 2, 1])
        self.assertEqual(self.reader.read({"window": "all"})["total"], 6)

    def test_missing_native_source_never_uses_trace_count(self):
        self.assertFalse(RequestLedger({}, path=self.path.parent / "missing").read({})["available"])
