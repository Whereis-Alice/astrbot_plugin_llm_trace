"""验证配置升级、分组读写、失败保护和单模型计价。"""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_hooks as hooks
from astrbot_plugin_llm_trace import config_layout as layout
from astrbot_plugin_llm_trace import pricing, settings

OLD = {
    "enabled": True,
    "capture_input": True,
    "capture_output": True,
    "attribution_mode": "trace",
    "storage_dir": "",
    "retention_days": 30,
    "auto_cleanup_enabled": True,
    "auto_cleanup_interval_days": 1,
    "auto_cleanup_time": "04:00",
    "auto_cleanup_vacuum": False,
    "max_records": 10000,
    "max_record_size_kb": 200,
    "compress": True,
    "store_raw_completion": False,
    "flush_timeout_sec": 600,
    "enable_webapi": True,
    "capture_profile": "full",
    "capture_reasoning": True,
    "mask_secrets": True,
    "exclude_private": False,
    "exclude_groups": "",
    "exclude_sessions": "",
    "hidden_tools": "",
    "error_retention_days": 0,
    "max_disk_mb": 0,
    "context_window": 0,
    "price_table": "{}",
    "currency": "CNY",
    "debug_session": "",
    "debug_until": 0,
    "alerts_enabled": False,
    "alerts_bot": "",
    "alerts_admin": "",
    "alerts_preset": "balanced",
    "alerts_recovery": False,
}


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "trace_config.json"

    def test_schema_and_original_defaults(self):
        self.assertEqual(
            set(layout.SCHEMA),
            set(OLD)
            | {"per_call_prices", "alerts_channel", "alerts_group", "alerts_group_bot"},
        )
        self.assertEqual(len(layout.GROUPS), 7)
        for section in layout.GROUPS.values():
            self.assertEqual(section["type"], "object")
            self.assertIsInstance(section["collapsed"], bool)
            self.assertTrue(section["description"] and section["hint"])
            for k, field in section["items"].items():
                self.assertTrue(field["description"] and field["hint"])
                if k in OLD:
                    self.assertIs(type(field["default"]), type(OLD[k]))
                    self.assertEqual(field["default"], OLD[k])
                if "options" in field:
                    self.assertEqual(len(field["labels"]), len(field["options"]))
                for source in field.get("condition", {}):
                    self.assertIn(source, section["items"])
        self.assertFalse(layout.GROUPS["capture"]["collapsed"])
        self.assertTrue(layout.GROUPS["alerts"]["collapsed"])
        self.assertEqual(layout.SCHEMA["per_call_prices"]["default"], [])
        self.assertEqual(layout.SCHEMA["alerts_channel"]["default"], "private")
        for channel, target, bot in (
            ("private", "alerts_admin", "alerts_bot"),
            ("group", "alerts_group", "alerts_group_bot"),
        ):
            self.assertTrue(layout.SCHEMA[target]["secret"])
            for k in (target, bot):
                self.assertEqual(
                    layout.SCHEMA[k]["condition"],
                    {"alerts_enabled": True, "alerts_channel": channel},
                )
                self.assertEqual(layout.SCHEMA[k]["default"], "")
                self.assertNotIn(k, settings.PUBLIC)

    def test_grouped_private_target_and_pricing_survive_new_fields(self):
        old = layout._grouped(
            {
                **OLD,
                "alerts_enabled": True,
                "alerts_admin": "00123456",
                "alerts_bot": "primary",
                "per_call_prices": [{"model": "example", "price": 0.02}],
            }
        )
        for key in ("alerts_channel", "alerts_group", "alerts_group_bot"):
            old["alerts"].pop(key)
        upgraded = layout._grouped(old)
        for section, items in old.items():
            for name, value in items.items():
                self.assertIs(type(upgraded[section][name]), type(value))
                self.assertEqual(upgraded[section][name], value)
        self.assertEqual(upgraded["alerts"]["alerts_channel"], "private")
        self.assertEqual(upgraded["alerts"]["alerts_group"], "")
        self.assertEqual(upgraded["alerts"]["alerts_group_bot"], "")
        self.assertFalse(
            any(
                k.startswith("alerts_")
                for k in settings.values(layout.runtime_config(upgraded))
            )
        )

    def test_backup_exact_and_reload_idempotent(self):
        self.assertIsNone(layout.migrate_config_file(self.path))
        old = dict(OLD)
        for k, v in old.items():
            if type(v) is bool:
                old[k] = not v
        old.update(
            retention_days=0,
            max_records=0,
            auto_cleanup_interval_days=11,
            auto_cleanup_time="23:59",
            storage_dir="自定义/原样保留",
            exclude_sessions="a:FriendMessage:001\r\nb:GroupMessage:002",
            alerts_bot="demo",
            alerts_admin="000123",
            debug_until=1912345678,
            currency="HKD",
            price_table=' { "模型A": {"input":2,"output":3} }\n',
        )
        raw = json.dumps(old, ensure_ascii=False, indent=4).encode("utf-8-sig")
        self.path.write_bytes(raw)
        backup = layout.migrate_config_file(self.path)
        self.assertEqual(backup.read_bytes(), raw)
        migrated = self.path.read_bytes()
        view = layout.runtime_config(json.loads(migrated))
        self.assertEqual(
            dict(view),
            {
                **old,
                "per_call_prices": [],
                "alerts_channel": "private",
                "alerts_group": "",
                "alerts_group_bot": "",
            },
        )
        for k in OLD:
            self.assertIs(type(view[k]), type(old[k]))
        self.assertIsNone(layout.migrate_config_file(self.path))
        self.assertEqual(self.path.read_bytes(), migrated)
        self.assertEqual(len(list(self.path.parent.iterdir())), 2)
        shown = settings.values(view)
        self.assertNotIn("alerts_admin", shown)
        self.assertNotIn("storage_dir", shown)
        self.assertEqual(shown["price_table"], old["price_table"])

    def test_only_installed_plugin_reads_its_own_config(self):
        plugin_root = self.path.parent / "plugins"
        installed = plugin_root / "astrbot_plugin_llm_trace" / "config_layout.py"
        path = self.path.parent / "astrbot_plugin_llm_trace_config.json"
        path.write_bytes(b'{"capture_input":false}')
        helpers = SimpleNamespace(
            get_astrbot_plugin_path=lambda: plugin_root,
            get_astrbot_config_path=lambda: self.path.parent,
        )
        with patch.dict(sys.modules, {"astrbot.core.utils.astrbot_path": helpers}):
            self.assertIsNone(layout.prepare_installed_config())
            self.assertEqual(path.read_bytes(), b'{"capture_input":false}')
            with patch.object(layout, "__file__", str(installed)):
                backup = layout.prepare_installed_config()
                self.assertEqual(backup.read_bytes(), b'{"capture_input":false}')
                self.assertFalse(json.loads(path.read_bytes())["capture"]["capture_input"])
                self.assertIsNone(layout.prepare_installed_config())

    def test_partial_groups_keep_falsy_values_and_preserve_rules(self):
        values = {
            "capture": {"enabled": False},
            "capture_input": False,
            "enabled": False,
            "alerts": {"alerts_admin": ""},
            "cleanup": {"retention_days": 0},
            "pricing": {"per_call_prices": [{"model": "a", "price": 0.123}]},
        }
        self.path.write_text(json.dumps(values))
        layout.migrate_config_file(self.path)
        grouped = json.loads(self.path.read_bytes())
        self.assertIs(grouped["capture"]["enabled"], False)
        self.assertIs(grouped["capture"]["capture_input"], False)
        self.assertEqual(grouped["cleanup"]["retention_days"], 0)
        self.assertEqual(
            grouped["pricing"]["per_call_prices"], values["pricing"]["per_call_prices"]
        )
        self.assertEqual(grouped["alerts"]["alerts_admin"], "")

    def test_config_conflicts_or_unsupported_data_never_overwritten(self):
        for raw in (
            b'{"enabled":true,"capture":{"enabled":false}}',
            b'{"enabled":true,"capture":{"enabled":1}}',
            b'{"capture":{"unexpected":1}}',
            b'{"enabled":null}',
            b'{"capture":[]}',
            b'{"unknown":true}',
            b'{"enabled":true,"enabled":false}',
            b"[]",
            b"{invalid",
        ):
            self.path.write_bytes(raw)
            with self.assertRaises(ValueError):
                layout.migrate_config_file(self.path)
            self.assertEqual(self.path.read_bytes(), raw)
            self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_concurrent_edit_rename_failure_and_failed_backup(self):
        raw = b'{"enabled":true}'
        new = b'{"enabled":false}'
        self.path.write_bytes(raw)
        write = layout._write_next_to

        def racing(*args):
            self.path.write_bytes(new)
            return write(*args)

        with patch.object(layout, "_write_next_to", racing), self.assertRaises(RuntimeError):
            layout.migrate_config_file(self.path)
        self.assertEqual(self.path.read_bytes(), new)
        with (
            patch.object(layout.os, "replace", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            layout.migrate_config_file(self.path)
        self.assertEqual(self.path.read_bytes(), new)
        with patch.object(layout.os, "fsync", side_effect=OSError), self.assertRaises(OSError):
            layout.migrate_config_file(self.path)
        self.assertEqual(self.path.read_bytes(), new)
        self.assertFalse(list(self.path.parent.glob("*.tmp")))
        self.assertEqual({p.read_bytes() for p in self.path.parent.glob("*.bak")}, {raw, new})

    def test_grouped_saves_and_rollback(self):
        class Config(dict):
            def save_config(self):
                self.saved = copy.deepcopy(dict(self))

        cfg = Config(layout._grouped(OLD))
        plugin = object.__new__(hooks.main.LlmTracePlugin)
        plugin.config = layout.runtime_config(cfg)
        self.assertTrue(plugin._apply_settings({"enabled": False, "alerts_admin": "0123"}))
        self.assertIs(cfg.saved["capture"]["enabled"], False)
        self.assertEqual(cfg.saved["alerts"]["alerts_admin"], "0123")
        self.assertNotIn("enabled", cfg.saved)
        cfg["pricing"]["currency"] = "USD"
        self.assertEqual(plugin.config["currency"], "USD")
        del plugin.config["alerts_bot"]
        before = copy.deepcopy(dict(cfg))
        with (
            patch.object(cfg, "save_config", side_effect=OSError),
            patch.object(hooks.main, "logger"),
        ):
            self.assertFalse(plugin._apply_settings({"currency": "CNY", "alerts_bot": "other"}))
        self.assertEqual(dict(cfg), before)
        self.assertIs(layout.runtime_config(OLD), OLD)


class PriceTests(unittest.TestCase):
    def test_round_trip_and_native_template(self):
        updates = settings.validate(
            {
                "per_call_prices": [
                    {"model": " small ", "price": 0.02},
                    {"model": "small", "provider": " other ", "price": 0, "charge": "all"},
                ]
            },
            bool,
        )
        rules = updates["per_call_prices"]
        self.assertEqual(
            rules[0],
            {
                "__template_key": "per_call",
                "model": "small",
                "provider": "",
                "price": 0.02,
                "charge": "completed",
            },
        )
        self.assertEqual(rules[1]["provider"], "other")
        self.assertEqual(pricing.validate_rules(rules), rules)
        self.assertEqual(
            settings.validate({"per_call_prices": []}, bool)["per_call_prices"], []
        )
        defaults = layout.SCHEMA["per_call_prices"]["templates"]["per_call"]["items"]
        self.assertEqual(set(defaults), rules[0].keys() - {"__template_key"})

    def test_invalid_or_duplicate_rules(self):
        valid = {"model": "demo", "price": 0.01}
        for invalid in [
            None,
            {},
            "[]",
            [None],
            [{}],
            [valid, {**valid, "provider": "  "}],
            *[
                [{**valid, "price": bad}]
                for bad in (None, True, "2", -1, 1e-10, 1e10, float("nan"), float("inf"))
            ],
            *[
                [{**valid, **change}]
                for change in (
                    {"model": "*"},
                    {"model": "  "},
                    {"provider": "*"},
                    {"provider": []},
                    {"charge": "wrong"},
                    {"__template_key": "other"},
                    {"unknown": 1},
                )
            ],
        ]:
            with self.assertRaises((ValueError, TypeError)):
                settings.validate({"per_call_prices": invalid, "enabled": False}, bool)
        prices = pricing.Pricing(
            {
                "per_call_prices": [valid, valid],
                "price_table": '{"*":{"input":10,"output":20}}',
            }
        )
        self.assertTrue(prices.warnings)
        self.assertIsNone(prices.quote("demo", "p", 42, 9, 0, status="completed").cost)


class SettingsAPI(unittest.IsolatedAsyncioTestCase):
    async def test_stale_dashboard_rejected_without_overwrite(self):
        cfg = layout._grouped(OLD)
        plugin = object.__new__(hooks.main.LlmTracePlugin)
        plugin.config = layout.runtime_config(cfg)
        before = pricing.revision(plugin.config)
        plugin.config["currency"] = "EUR"
        request = SimpleNamespace(
            method="POST",
            json=AsyncMock(
                return_value={
                    "pricing_revision": before,
                    "currency": "CNY",
                    "per_call_prices": [],
                    "enabled": False,
                }
            ),
        )
        plugin._web = SimpleNamespace(
            request=request, error_response=lambda msg, status_code: status_code
        )
        self.assertEqual(await plugin.api_settings(), 409)
        self.assertEqual(plugin.config["currency"], "EUR")
        self.assertTrue(plugin.config["enabled"])
