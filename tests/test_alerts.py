"""只用合成的原生统计和假发送器。不得主动联系真实机器人。"""

import asyncio
import hashlib
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import test_hooks as hooks
from astrbot_plugin_llm_trace import alerts, notifications, settings
from astrbot_plugin_llm_trace.ledger import RequestLedger, utc


def sample(i, at=None, model="model", provider="demo", plug="a/b", failure=True):
    ts = 10000 + i if at is None else at
    return alerts.Attempt(ts, i, ts - 1, provider, model, plug, failure)


def many(d, n, begin=10000, **args):
    for i in range(n):
        d.feed(sample(i, begin + i, **args))


class RuleTests(unittest.TestCase):
    def test_exact_limits_and_sources(self):
        for key, n in [("quiet", 10), ("balanced", 6), ("sensitive", 3)]:
            d = alerts.Detector(key)
            many(d, n, failure=False)
            many(d, n - 1, 10010)
            self.assertEqual(d.reports, 0)
            d.feed(sample(99, 10025, plug="alias/other"))
            self.assertEqual(d.reports, 1)
            e = d.events[0]
            self.assertEqual((e["errors"], e["total"], e["top_count"]), (n, 2 * n, n - 1))
            self.assertEqual(e["callers"]["alias/other"], 1)
            self.assertEqual(e["through_id"], 99)

    def test_isolation_rate_and_boundary(self):
        d = alerts.Detector("balanced")
        many(d, 5)
        many(d, 5, provider="else")
        many(d, 5, model="else")
        self.assertFalse(d.events)
        d.feed(sample(8, 10300))
        self.assertFalse(d.events)
        d.feed(sample(9, 10300))
        self.assertEqual(d.reports, 1)
        d = alerts.Detector("balanced")
        many(d, 7, failure=False)
        many(d, 6, 10010)
        self.assertFalse(d.events)
        d.feed(sample(10, 10020))
        self.assertEqual(d.events[0]["total"], 14)

    def test_persist_recover_and_cooldown(self):
        d = alerts.Detector("balanced")
        many(d, 95)
        self.assertEqual(d.events[0]["count"], 95)
        self.assertEqual(d.reports, 1)
        d = alerts.Detector("balanced", json.loads(json.dumps(d.snapshot())))
        many(d, 2, 10110, failure=False)
        d.advance(10500)
        self.assertFalse(d.recoveries)
        d.feed(sample(109, 10600, failure=False))
        self.assertEqual(d.events[0]["end"], 10600)
        self.assertEqual(d.recoveries, 1)
        many(d, 6, 10700)
        self.assertEqual(len(d.events), 1)
        many(d, 6, 11800)
        self.assertEqual(len(d.events), 2)
        d.advance(200000)
        self.assertIsNone(d.events[-1]["end"])
        many(d, 6, 200001)
        self.assertEqual(d.events[-2]["closed"], "stale")
        self.assertEqual(len(d.events), 3)

    def test_no_recovery_on_idle_and_interrupted_success(self):
        d = alerts.Detector("balanced")
        many(d, 6)
        many(d, 2, 10010, failure=False)
        d.feed(sample(20, 10020))
        many(d, 2, 10025, failure=False)
        d.advance(10320)
        self.assertIsNone(d.events[0]["end"])
        many(d, 1, 10350, failure=False)
        self.assertEqual(d.events[0]["end"], 10350)
        d = alerts.Detector("balanced")
        many(d, 6)
        many(d, 3, 10010, failure=False)
        d.advance(10304)
        self.assertFalse(d.recoveries)
        d.advance(10305)
        self.assertEqual(d.recoveries, 1)
        d.advance(10500)
        self.assertEqual(d.recoveries, 1)

    def test_shape_privacy_and_native_status(self):
        for value in ("aborted", "cancelled", "unknown", "timeout", None):
            self.assertIsNone(alerts.attempt((1, utc(10000), 1, "a", "m", None, value)))
        with self.assertRaises(alerts.Unavailable):
            alerts.attempt((1, "not a timestamp", 1, "a", "m", None, "error"))
        for raw in (
            "a\nmsg",
            "https://example.invalid/key",
            "[CQ:at,qq=all]",
            "sk-" + "A" * 30,
        ):
            self.assertNotIn(raw, alerts.label(raw))
        self.assertEqual(alerts.label("供应商 A/模型:v2"), "供应商 A/模型:v2")
        with self.assertRaises(ValueError):
            settings.validate({"alerts_enabled": True}, bool)
        self.assertNotIn("alerts_admin", settings.values({"alerts_admin": "should-not-leak"}))

    def test_model_identifiers_do_not_merge_after_masking(self):
        d = alerts.Detector("balanced")
        for i in range(6):
            d.feed(
                alerts.attempt(
                    (
                        i + 1,
                        utc(10000),
                        1,
                        "a",
                        "https://a.invalid/" + str(i % 2),
                        None,
                        "error",
                    )
                )
            )
        self.assertEqual(d.reports, 0)
        self.assertNotIn("https://", json.dumps(d.snapshot()))


class PrivateChain:
    def message(self, text):
        self.text = text
        return self


class LiveTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        f = tempfile.TemporaryDirectory()
        self.addCleanup(f.cleanup)
        self.folder = Path(f.name)
        self.path = self.folder / "requests.db"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute("""CREATE TABLE chat_request_stats(id INTEGER PRIMARY KEY, created_at TEXT,
            duration REAL,provider_id TEXT,provider_model TEXT,plugin_id TEXT,status TEXT,
            umo TEXT,conversation_id TEXT,token_input_other INTEGER,token_input_cached INTEGER,
            token_output INTEGER,time_to_first_token REAL)""")
        self.admin = "123456789"
        self.admins = [self.admin, "88442211"]
        self.ctx = NS(
            send_message=AsyncMock(return_value=True),
            get_config=lambda: {"admins_id": self.admins},
            platform_manager=NS(
                platform_insts=[
                    NS(meta=lambda: NS(id="demo", name="aiocqhttp")),
                    NS(meta=lambda: NS(id="notdm", name="qq_official")),
                ]
            ),
        )
        self.plugin = hooks.main.LlmTracePlugin(
            self.ctx, {"storage_dir": str(self.folder), "enable_webapi": False}
        )
        self.addAsyncCleanup(self.plugin.terminate)
        self.plugin.ledger = RequestLedger({}, path=self.path)
        self.m = self.plugin.monitor
        self.m._schedule = lambda: None
        self.web = self.plugin._web = NS(
            json_response=lambda d: d,
            error_response=lambda message, status_code: {
                "error": status_code,
                "message": message,
            },
        )
        mock = patch.dict(sys.modules, {"astrbot.api.event": NS(MessageChain=PrivateChain)})
        mock.start()
        self.addCleanup(mock.stop)
        self.config = {
            "alerts_enabled": True,
            "alerts_bot": "demo",
            "alerts_admin": self.admin,
            "alerts_recovery": True,
        }
        self.group = "987654321"
        self.group_config = {
            "alerts_channel": "group",
            "alerts_group": self.group,
            "alerts_enabled": True,
            "alerts_recovery": True,
        }
        self.now = time.time() - 1000
        self.additions = 0

    def add(
        self,
        n=6,
        at=None,
        model="demo-model",
        state="error",
        caller="vendor/other_plugin",
    ):
        ts = self.now if at is None else at
        self.db.executemany(
            """INSERT INTO chat_request_stats
               (created_at,duration,provider_id,provider_model,plugin_id,status,umo,conversation_id)
               VALUES(?,?,?,?,?,?,?,?)""",
            [
                (
                    utc(ts),
                    0,
                    "demo-provider",
                    model,
                    caller,
                    state,
                    "test:FriendMessage:private",
                    "chat_id_do_not_send",
                )
            ]
            * n,
        )
        self.db.commit()
        self.additions += n

    async def api(self, body=None):
        if body is not None:
            body = {"revision": self.m.revision, **body}
        self.web.request = NS(
            method="POST" if body is not None else "GET",
            query={},
            json=AsyncMock(return_value=body),
        )
        return await self.plugin.api_alerts()

    async def test_off_does_not_poll_or_write_replay_never_sends(self):
        self.add(10)
        self.add(9, state="aborted")
        self.add(4, state="completed")
        self.add(1, model="other", caller=None)
        await self.m.start()
        self.assertIsNone(self.m.task)
        self.assertFalse(await self.m.poll())
        self.assertFalse(self.m.path.exists())
        original = self.path.read_bytes()
        self.web.request = NS(query={"window": "7d"}, method="GET")
        d = await self.plugin.api_alert_preview()
        self.assertEqual((d["total"], d["errors"], d["aborted"]), (24, 11, 9))
        self.assertEqual(d["presets"]["balanced"]["events"][0]["count"], 10)
        self.assertEqual(d["presets"]["balanced"]["recoveries"], 1)
        self.assertEqual(d["presets"]["quiet"]["reports"], 1)
        self.assertFalse(self.m.path.exists())
        self.ctx.send_message.assert_not_awaited()
        self.assertEqual(self.path.read_bytes(), original)

    async def test_disabled_overview_native_totals_and_masking(self):
        self.add(7, model="visible")
        self.add(3, model="visible", state="completed")
        self.add(4, model="visible", state="aborted")
        self.add(2, model="https://hidden.invalid/token")
        self.add(11, at=self.now - 86400)
        self.web.request = NS(query={"overview": "1"}, method="GET")
        result = (await self.plugin.api_alerts())["recent"]
        self.assertEqual((result["total"], result["errors"], result["aborted"]), (16, 9, 4))
        self.assertEqual((result["groups"][0]["valid"], result["affected"]), (10, 2))
        self.assertTrue(result["groups"][0]["can_filter"])
        self.assertFalse(result["groups"][1]["can_filter"])
        self.assertNotIn("hidden.invalid", json.dumps(result))
        self.add(10)
        snapshot = await self.plugin.ledger.fetch(
            {
                "window": "24h",
                "through_id": result["through_id"],
                "anchor": result["anchor"],
                "status": "error",
            }
        )
        self.assertEqual(snapshot["total"], result["errors"])
        self.assertFalse(self.m.path.exists())
        self.ctx.send_message.assert_not_awaited()

    async def test_enabled_baseline_hot_reload_and_recovery(self):
        self.add(75, at=self.now - 600)
        d = await self.api({"action": "configure", **self.config})
        self.assertNotIn(self.admin, json.dumps(d))
        self.assertTrue(d["config"]["alerts_enabled"])
        self.assertNotIn("notdm", d["config"]["platforms"])
        self.add(5)
        self.add(18, state="aborted")
        await self.m.poll(self.now)
        self.ctx.send_message.assert_not_awaited()
        self.add(1, caller=None)
        await asyncio.gather(*(self.m.poll(self.now) for _ in range(3)))
        self.ctx.send_message.assert_awaited_once()
        to, chain = self.ctx.send_message.await_args.args
        self.assertEqual(to, "demo:FriendMessage:" + self.admin)
        self.assertIn("6 次报错", chain.text)
        self.assertIn("vendor/other_plugin", chain.text)
        self.assertNotIn("chat_id", chain.text)
        resumed = notifications.Monitor(self.plugin)
        self.add(739, at=self.now + 60)
        self.add(3, state="completed", at=self.now + 92)
        await resumed.poll(self.now + 120)
        self.ctx.send_message.assert_awaited_once()
        await resumed.poll(self.now + 360)
        await resumed.poll(self.now + 400)
        self.assertEqual(self.ctx.send_message.await_count, 2)
        self.assertIn("已恢复", self.ctx.send_message.await_args.args[1].text)
        result = await resumed.summary()
        self.assertEqual(result["events"][0]["count"], 745)
        self.assertEqual(result["events"][0]["top_count"], 5)
        self.assertEqual(result["events"][0]["callers"][alerts.UNKNOWN], 1)
        self.assertEqual([r["result"] for r in result["history"]], ["accepted", "accepted"])
        state = resumed.path.read_text(encoding="utf8")
        self.assertNotIn(self.admin, state)
        self.assertNotIn("FriendMessage", state)
        self.assertNotIn("chat_id_do_not_send", state)

    async def test_mute_and_no_late_replay(self):
        await self.m.configure(self.config)
        with patch.object(notifications.time, "time", return_value=self.now - 1):
            await self.m.mute(30)
        self.add()
        await self.m.poll(self.now)
        self.assertEqual((await self.api())["history"][0]["result"], "muted")
        with self.assertRaises(ValueError):
            await self.m.test()
        with patch.object(notifications.time, "time", return_value=self.now + 1):
            await self.m.mute(0)
        self.add(3, state="completed", at=self.now + 5)
        await self.m.poll(self.now + 305)
        self.assertEqual((await self.api())["history"][0]["result"], "suppressed")
        self.ctx.send_message.assert_not_awaited()
        self.add(model="new", at=self.now + 10)
        await self.m.poll(self.now + 600)
        self.assertEqual((await self.api())["history"][0]["result"], "old")
        self.ctx.send_message.assert_not_awaited()

    async def test_permission_rechecked_and_unsafe_targets_rejected(self):
        for k, v in [
            ("alerts_admin", "demo:GroupMessage:42"),
            ("alerts_admin", "11111111"),
            ("alerts_bot", "notdm"),
            ("alerts_bot", "demo:GroupMessage:42"),
            ("alerts_enabled", "true"),
            ("alerts_admin", ""),
            ("alerts_preset", "all"),
            ("other", 1),
        ]:
            body = {**self.config, k: v, "action": "configure"}
            self.assertEqual((await self.api(body))["error"], 400)
        await self.m.configure(self.config)
        self.admins.clear()
        self.add()
        await self.m.poll(self.now + 10)
        d = await self.api()
        self.assertTrue(d["issue"])
        self.assertEqual(d["history"][0]["result"], "inactive")
        self.ctx.send_message.assert_not_awaited()
        await self.m.configure({"alerts_enabled": False})
        self.assertFalse(self.m.cfg["alerts_enabled"])

    async def test_qq_group_only_and_test_require_confirmation(self):
        self.admins.clear()
        self.ctx.platform_manager.platform_insts.append(
            NS(meta=lambda: NS(id="tg", name="telegram"))
        )
        d = await self.api({"action": "configure", **self.group_config})
        self.assertEqual(d["config"]["group_platforms"], {"demo": "aiocqhttp"})
        self.assertEqual(d["config"]["selected_bots"], {"group": "demo", "private": ""})
        self.assertEqual(d["config"]["group_hint"], "***321")
        self.assertNotIn("alerts_group", d["config"])
        self.assertNotIn("alerts_admin", d["config"])
        self.assertNotIn(self.group, json.dumps(d))
        self.assertEqual(d["issue"], "")
        for data in ({}, {"confirm": 1}, {"confirm": True, "alerts_group": "456789"}):
            self.assertEqual((await self.api({"action": "test", **data}))["error"], 400)
        self.ctx.send_message.assert_not_awaited()
        self.assertEqual(
            (await self.api({"action": "test", "confirm": True}))["test_result"], "accepted"
        )
        self.add()
        await self.m.poll(self.now)
        self.add(3, at=self.now + 60, state="completed")
        restarted = notifications.Monitor(self.plugin)
        await restarted.poll(self.now + 305)
        self.assertEqual(self.ctx.send_message.await_count, 3)
        for call in self.ctx.send_message.await_args_list:
            address, chain = call.args
            self.assertEqual(address, "demo:GroupMessage:" + self.group)
            self.assertNotIn("chat_id_do_not_send", chain.text)
            self.assertNotIn(self.group, chain.text)
            self.assertNotIn("管理员私信", chain.text)
        self.assertIn("已恢复", self.ctx.send_message.await_args.args[1].text)
        status = await restarted.summary()
        self.assertEqual([e["kind"] for e in status["history"]], ["recovery", "error", "test"])
        self.assertTrue(
            all(e["channel"] == "group" and e["to"] == "***321" for e in status["history"])
        )
        self.assertNotIn(self.group, json.dumps(status))
        self.assertNotIn(self.group, self.m.path.read_text(encoding="utf8"))
        with self.assertRaises(ValueError):
            await restarted.test()

    async def test_group_rejects_other_adapters_invalid_values_and_cross_channel_fields(self):
        self.ctx.platform_manager.platform_insts.append(
            NS(meta=lambda: NS(id="tg", name="telegram"))
        )
        for extra in (
            {"alerts_channel": ["group"]},
            {"alerts_channel": "unknown"},
            {"alerts_group_bot": "notdm"},
            {"alerts_group_bot": "tg"},
            {"alerts_bot": "demo"},
            {"alerts_admin": self.admin},
            *(
                {"alerts_group": x}
                for x in (
                    None,
                    123456789,
                    {},
                    "",
                    "0",
                    "0000",
                    "123",
                    "1234_5678",
                    "１２３４５",
                    "11111,22222",
                    "1234 5678",
                    "demo:GroupMessage:123456789",
                    "-100012345",
                    "9" * 21,
                )
            ),
        ):
            result = await self.api({"action": "configure", **self.group_config, **extra})
            self.assertEqual(result.get("error"), 400, extra)
        self.ctx.platform_manager.platform_insts = [
            NS(meta=lambda: NS(id="tg", name="telegram")),
            NS(
                meta=lambda: NS(
                    id="inactive", name="aiocqhttp", support_proactive_message=False
                )
            ),
        ]
        self.assertEqual(
            (await self.api({"action": "configure", **self.group_config}))["error"], 400
        )
        self.assertFalse(self.m.cfg["alerts_enabled"])
        self.assertFalse(self.m.path.exists())
        self.ctx.send_message.assert_not_awaited()

    async def test_switch_same_digits_does_not_cross_send_or_drop_prior_account(self):
        await self.m.configure(self.config)
        self.add()
        await self.m.poll(self.now)
        previous = json.loads(self.m.path.read_bytes())
        self.assertEqual(
            previous["recipient"],
            hashlib.sha256(("demo\0" + self.admin).encode()).hexdigest(),
        )
        previous.pop("bindings", None)
        previous["history"][0].pop("channel")
        notifications._save(self.m.path, previous)
        self.add(1, at=self.now + 3)
        restored = notifications.Monitor(self.plugin)
        await restored.poll(self.now + 3)
        self.assertEqual((await restored.summary())["events"][0]["count"], 7)
        await self.m.configure({"alerts_channel": "group", "alerts_group": self.admin})
        self.assertEqual(self.m.cfg["alerts_admin"], self.admin)
        self.assertNotEqual(
            previous["recipient"], json.loads(self.m.path.read_bytes())["recipient"]
        )
        self.add(3, at=self.now + 60, state="completed")
        await self.m.poll(self.now + 320)
        self.ctx.send_message.assert_awaited_once()
        self.add(6, at=self.now + 370)
        await self.m.poll(self.now + 371)
        self.assertEqual(
            self.ctx.send_message.await_args.args[0], "demo:GroupMessage:" + self.admin
        )
        await self.m.configure({"alerts_channel": "private"})
        self.assertEqual(self.m.cfg["alerts_group"], self.admin)
        self.add(3, at=self.now + 400, state="completed")
        await self.m.poll(self.now + 700)
        self.assertEqual(self.ctx.send_message.await_count, 2)
        self.add(6, at=self.now + 720)
        await self.m.poll(self.now + 725)
        self.assertEqual(
            self.ctx.send_message.await_args.args[0], "demo:FriendMessage:" + self.admin
        )
        self.assertNotIn(self.admin, json.dumps(await self.api()))

    async def test_native_auto_selection_pins_robot_across_reload_and_outage(self):
        self.plugin.config.update(self.group_config)
        await self.m.poll(self.now)
        self.assertFalse(self.m.cfg["alerts_group_bot"])
        old = (await self.api())["revision"]
        adapter = NS(meta=lambda: NS(id="replacement", name="aiocqhttp"))
        self.ctx.platform_manager.platform_insts = [adapter]
        self.assertEqual(
            (await self.api({"action": "test", "confirm": True, "revision": old}))["error"], 400
        )
        self.add()
        restored = notifications.Monitor(self.plugin)
        await restored.poll(self.now + 10)
        result = await restored.summary()
        self.assertEqual(result["config"]["selected_bots"]["group"], "demo")
        self.assertTrue(result["issue"])
        self.assertEqual(result["history"][0]["result"], "inactive")
        self.ctx.send_message.assert_not_awaited()
        with self.assertRaises(ValueError):
            await self.m.configure({"alerts_group_bot": "replacement"})
        await self.m.configure({"alerts_group_bot": "replacement", "alerts_group": self.group})
        self.add(6, at=self.now + 60)
        await self.m.poll(self.now + 65)
        self.assertEqual(
            self.ctx.send_message.await_args.args[0], "replacement:GroupMessage:" + self.group
        )
        self.ctx.platform_manager.platform_insts = []
        await self.m.configure({"alerts_enabled": False})
        await self.m.configure({"alerts_group": "", "alerts_group_bot": ""})
        self.assertFalse(self.m.cfg["alerts_group"])

    async def test_multiple_or_duplicate_robots_require_selection_and_recheck(self):
        manager = self.ctx.platform_manager
        manager.platform_insts.append(NS(meta=lambda: NS(id="two", name="aiocqhttp")))
        with self.assertRaises(ValueError):
            await self.m.configure(self.group_config)
        with self.assertRaises(ValueError):
            await self.m.configure({"alerts_enabled": True, "alerts_admin": self.admin})
        await self.m.configure({**self.group_config, "alerts_group_bot": "two"})
        manager.platform_insts.pop()
        self.add()
        await self.m.poll(self.now + 5)
        self.assertEqual((await self.api())["history"][0]["result"], "inactive")
        manager.platform_insts.append(manager.platform_insts[0])
        self.assertFalse((await self.api())["config"]["group_platforms"])
        self.ctx.send_message.assert_not_awaited()

    async def test_group_write_failure_and_settings_are_isolated(self):
        self.plugin.config["per_call_prices"] = [{"model": "demo", "price": 0.025}]
        await self.m.configure(self.config)
        before = self.m.path.read_bytes()
        with (
            patch.object(self.plugin, "_apply_settings", return_value=False),
            self.assertRaises(ValueError),
        ):
            await self.m.configure(self.group_config)
        self.assertEqual(self.m.path.read_bytes(), before)
        self.assertEqual(self.m.cfg["alerts_channel"], "private")
        await self.m.configure(self.group_config)
        self.assertEqual(self.m.cfg["alerts_admin"], self.admin)
        self.assertEqual(
            self.plugin.config["per_call_prices"], [{"model": "demo", "price": 0.025}]
        )
        self.assertNotIn(self.group, json.dumps(settings.values(self.plugin.config)))
        self.assertNotIn(self.admin, json.dumps(settings.values(self.plugin.config)))
        with self.assertRaises(ValueError):
            settings.validate({"alerts_group": "111111111"}, bool)

    async def test_unconfigured_upgrade_and_confirming_same_bot_do_not_reset_window(self):
        self.plugin.config.update(alerts_enabled=True)
        await self.m.poll(self.now)
        self.add(5)
        await self.m.poll(self.now)
        status = await self.api()
        self.assertTrue(status["issue"])
        self.assertEqual(status["config"]["selected_bots"]["group"], "demo")
        self.assertEqual(
            json.loads(self.m.path.read_bytes())["recipient"], hashlib.sha256(b"\0").hexdigest()
        )
        await self.m.configure(self.group_config)
        self.add(5, at=self.now + 1)
        await self.m.poll(self.now + 2)
        await self.m.configure({"alerts_group_bot": "demo", "alerts_group": self.group})
        self.add(1, at=self.now + 3)
        await self.m.poll(self.now + 4)
        self.ctx.send_message.assert_awaited_once()
        self.assertEqual((await self.api())["events"][0]["count"], 6)

    async def test_robot_changes_during_checkpoint_restore_old_state(self):
        await self.m.configure(self.config)
        original = self.m.path.read_bytes()
        read_batch = hooks.main.alerts.read_batch

        def update_platforms(path, cursor):
            self.ctx.platform_manager.platform_insts = []
            return read_batch(path, cursor)

        with patch.object(hooks.main.alerts, "read_batch", side_effect=update_platforms):
            response = await self.api({"action": "configure", **self.group_config})
        self.assertEqual(response["error"], 400)
        self.assertIn("刷新", response["message"])
        self.assertEqual(self.m.path.read_bytes(), original)
        self.assertEqual(self.m.cfg["alerts_channel"], "private")
        self.ctx.send_message.assert_not_awaited()

    async def test_test_button_requires_confirmation_and_rate_limit(self):
        await self.m.configure(self.config)
        for body in (
            {},
            {"action": "test"},
            {"action": "test", "confirm": 1},
            {"action": "test", "confirm": True, "to": "other"},
            {"action": "mute", "minutes": 1},
        ):
            self.assertEqual((await self.api(body))["error"], 400)
        self.ctx.send_message.assert_not_awaited()
        body = {"action": "test", "confirm": True}
        self.assertEqual((await self.api(body))["test_result"], "accepted")
        self.assertEqual((await self.api(body))["error"], 400)
        self.ctx.send_message.assert_awaited_once()
        self.assertIn("手动测试", self.ctx.send_message.await_args.args[1].text)

    async def test_no_resend_on_new_recipient_or_reset(self):
        await self.m.configure(self.config)
        self.add()
        await self.m.poll(self.now + 10)
        await self.m.configure({"alerts_admin": self.admins[1]})
        self.add(3, at=self.now + 60, state="completed")
        await self.m.poll(self.now + 320)
        self.ctx.send_message.assert_awaited_once()
        self.db.execute("DELETE FROM chat_request_stats")
        self.db.commit()
        self.add(6, at=self.now + 500)
        await self.m.poll(self.now + 500)
        self.ctx.send_message.assert_awaited_once()
        self.add(6, at=self.now + 600)
        await self.m.poll(self.now + 600)
        self.assertEqual(
            self.ctx.send_message.await_args.args[0],
            "demo:FriendMessage:" + self.admins[1],
        )
        self.assertEqual(self.ctx.send_message.await_count, 2)
        await self.m.configure({"alerts_enabled": False})
        self.add(10, at=self.now + 610)
        await self.m.configure({"alerts_enabled": True})
        await self.m.poll(self.now + 620)
        self.assertEqual(self.ctx.send_message.await_count, 2)

    async def test_error_sanitized_no_fallback_and_global_cap(self):
        await self.m.configure(self.config)
        self.ctx.send_message.side_effect = RuntimeError("private details here")
        for i in range(10):
            self.add(6, model=f"model-{i}")
        await self.m.poll(self.now + 10)
        self.assertEqual(self.ctx.send_message.await_count, 6)
        result = await self.api()
        self.assertEqual(sum(x["result"] == "limited" for x in result["history"]), 4)
        self.assertNotIn("private details here", json.dumps(result))
        self.ctx.send_message.side_effect = None
        self.ctx.send_message.return_value = False
        self.add(6, at=self.now + 100, model="new")
        await self.m.poll(self.now + 100)
        self.assertEqual((await self.api())["history"][0]["result"], "failed")

    async def test_cannot_read_stats_or_persist_never_send(self):
        self.plugin.ledger.path = self.folder / "missing.db"
        body = {"action": "configure", **self.config}
        self.assertEqual((await self.api(body))["error"], 503)
        self.assertFalse(self.m.cfg["alerts_enabled"])
        self.assertFalse((await self.plugin.api_alert_preview())["available"])
        self.plugin.ledger.path = self.path
        await self.m.configure(self.config)
        self.add()
        with (
            patch.object(notifications.os, "replace", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            await self.m.poll(self.now)
        self.ctx.send_message.assert_not_awaited()
        await self.m.poll(self.now)
        self.ctx.send_message.assert_awaited_once()

    async def test_many_in_one_batch_count_each_primary_key(self):
        await self.m.configure(self.config)
        self.add(4201)
        while await self.m.poll(self.now):
            pass
        stats = await self.m.summary()
        self.assertEqual(stats["events"][0]["count"], 4201)
        self.assertEqual(stats["events"][0]["through_id"], 4201)
        self.ctx.send_message.assert_awaited_once()
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM chat_request_stats").fetchone()[0],
            4201,
        )

    async def test_old_dialog_cannot_test_or_overwrite_new_admin(self):
        await self.m.configure(self.config)
        old = (await self.api())["revision"]
        await self.m.configure({"alerts_admin": self.admins[1]})
        for action in (
            {"action": "test", "confirm": True},
            {"action": "configure", "alerts_enabled": False},
            {"action": "mute", "minutes": 60},
        ):
            resp = await self.api({"revision": old, **action})
            self.assertEqual(resp["error"], 400)
            self.assertIn("刷新", resp["message"])
        self.ctx.send_message.assert_not_awaited()
        self.assertEqual(self.m.cfg["alerts_admin"], self.admins[1])
        self.assertTrue(self.m.cfg["alerts_enabled"])
        self.assertEqual((await self.api())["muted_until"], 0)

    async def test_host_config_change_and_reload_reset_before_sending(self):
        await self.m.configure(self.config)
        self.add(5)
        await self.m.poll(self.now)
        self.add(1)
        self.plugin.config["alerts_admin"] = self.admins[1]
        restored = notifications.Monitor(self.plugin)
        await restored.poll(self.now + 2)
        self.ctx.send_message.assert_not_awaited()
        self.add(6, at=self.now + 10)
        await restored.poll(self.now + 11)
        self.ctx.send_message.assert_awaited_once()
        self.assertEqual(
            self.ctx.send_message.await_args.args[0],
            "demo:FriendMessage:" + self.admins[1],
        )
        self.assertEqual((await restored.summary())["events"][0]["count"], 6)

    async def test_personal_routes_only(self):
        for platform, allowed, denied in (
            ("aiocqhttp", "12345678", "12345,67890"),
            ("telegram", "12345", "-100012345"),
            ("lark", "ou_123abc", "oc_group"),
            ("line", "U" + "1" * 32, "C" + "1" * 32),
            ("slack", "U12345678", "C12345678"),
            ("dingtalk", "staff_id", "user1,user2"),
        ):
            self.admins.extend((allowed, denied))
            bot = NS(meta=lambda p=platform: NS(id="private", name=p))
            self.ctx.platform_manager.platform_insts = [bot]
            cfg = {"alerts_bot": "private", "alerts_admin": allowed}
            self.assertEqual(
                notifications.target(self.ctx, cfg), "private:FriendMessage:" + allowed
            )
            with self.assertRaises(ValueError):
                notifications.target(self.ctx, {**cfg, "alerts_admin": denied})
            self.ctx.platform_manager.platform_insts.append(bot)
            with self.assertRaises(ValueError):
                notifications.target(self.ctx, cfg)
        self.ctx.platform_manager.platform_insts = [
            NS(meta=lambda: NS(id="channel", name="discord")),
            NS(
                meta=lambda: NS(
                    id="inactive", name="aiocqhttp", support_proactive_message=False
                )
            ),
        ]
        self.assertFalse(notifications.platforms(self.ctx))

    async def test_unmute_before_next_poll_and_database_reset(self):
        await self.m.configure(self.config)
        await self.m.mute(60)
        self.add(at=time.time() - 10)
        await self.m.mute(0)
        await self.m.poll()
        self.assertEqual((await self.api())["history"][0]["result"], "muted")
        await self.m.mute(30)
        until = (await self.api())["muted_until"]
        self.db.execute("DELETE FROM chat_request_stats")
        self.db.commit()
        await self.m.poll()
        self.assertEqual((await self.api())["muted_until"], until)
        self.ctx.send_message.assert_not_awaited()

    async def test_no_delivery_on_timeout_and_no_duplicate_after_restart(self):
        await self.m.configure(self.config)
        self.ctx.send_message.side_effect = asyncio.TimeoutError()
        self.add()
        await self.m.poll(self.now)
        restarted = notifications.Monitor(self.plugin)
        await restarted.poll(self.now + 1)
        self.add(3, at=self.now + 20, state="completed")
        await restarted.poll(self.now + 302)
        self.ctx.send_message.assert_awaited_once()
        self.assertEqual(
            [e["result"] for e in (await restarted.summary())["history"]],
            ["suppressed", "timeout"],
        )

    async def test_write_failure_keeps_previous_cursor_and_corruption_allows_stop(self):
        await self.m.configure(self.config)
        self.add(5)
        await self.m.poll(self.now)
        old = self.m.path.read_bytes()
        with (
            patch.object(self.plugin, "_apply_settings", return_value=False),
            self.assertRaises(ValueError),
        ):
            await self.m.configure({"alerts_admin": self.admins[1]})
        self.assertEqual(self.m.path.read_bytes(), old)
        self.add(1)
        await self.m.poll(self.now)
        self.ctx.send_message.assert_awaited_once()
        self.m.path.write_text('{"history":[],"cursor":"incomplete"}', encoding="utf-8")
        self.assertTrue((await self.m.summary())["issue"])
        await self.m.configure({"alerts_enabled": False})
        self.assertFalse(self.m.cfg["alerts_enabled"])
        self.assertFalse(await self.m.poll(self.now + 1))

    async def test_throttling_survives_a_full_history(self):
        await self.m.configure(self.config)
        self.db.executemany(
            """INSERT INTO chat_request_stats(created_at, duration, provider_id, provider_model, status)
               VALUES(?,0,'many',?,'error')""",
            [(utc(self.now), f"batch-{i}") for i in range(212) for _ in range(6)],
        )
        self.db.commit()
        await self.m.poll(self.now)
        self.add(6, model="new")
        await self.m.poll(self.now + 10)
        status = await self.m.summary()
        self.assertEqual(self.ctx.send_message.await_count, 6)
        self.assertEqual(len(status["history"]), alerts.HISTORY_LIMIT)
        self.assertEqual(status["history"][0]["result"], "limited")
        self.assertEqual(len(status["events"]), 213)

    async def test_running_monitor_stops_without_repeating_an_alert(self):
        self.m = notifications.Monitor(self.plugin)
        self.addAsyncCleanup(self.m.stop)
        with patch.object(notifications, "INTERVAL", 0.02):
            await self.m.configure(self.config)
            self.add(6, at=time.time() - 1)
            for _ in range(100):
                if self.ctx.send_message.await_count:
                    break
                await asyncio.sleep(0.02)
            await self.m.stop()
            self.assertTrue(self.m.task.done())
            self.ctx.send_message.assert_awaited_once()
            self.add(6, at=time.time(), model="another")
            self.assertFalse(await self.m.poll())
            self.ctx.send_message.assert_awaited_once()
