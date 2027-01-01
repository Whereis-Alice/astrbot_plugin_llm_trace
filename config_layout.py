"""在 AstrBot 按新结构补默认值之前，迁移插件自己的旧配置。"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import MutableMapping
from pathlib import Path

GROUPS = json.loads(Path(__file__).with_name("_conf_schema.json").read_bytes())
SCHEMA = {}
SECTION = {}
for group, meta in GROUPS.items():
    for key, field in meta["items"].items():
        if key in SECTION or key in GROUPS:
            raise ValueError(f"配置项名称重复：{key}")
        SECTION[key] = group
        SCHEMA[key] = field


class ConfigView(MutableMapping):
    """保留宿主的分组配置和保存方法，让插件各入口共用同一份实时数据。"""

    def __init__(self, source):
        self.source = source

    def __getitem__(self, key):
        return self.source[SECTION[key]][key]

    def __setitem__(self, key, value):
        self.source.setdefault(SECTION[key], {})[key] = value

    def __delitem__(self, key):
        del self.source[SECTION[key]][key]

    def __iter__(self):
        return (k for k, section in SECTION.items() if k in self.source.get(section, {}))

    def __len__(self):
        return sum(1 for _ in self)

    def save_config(self):
        save = getattr(self.source, "save_config", None)
        if callable(save):
            save()


def runtime_config(config):
    if config is None:
        return {}
    # 支持测试、脚本和旧版直接传入的扁平配置。
    if any(section in config for section in GROUPS):
        return ConfigView(config)
    return config


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("插件配置包含重名字段，已停止迁移并保留原文件")
        result[key] = value
    return result


def _grouped(old):
    if not isinstance(old, dict) or old.keys() - GROUPS.keys() - SCHEMA.keys():
        raise ValueError("插件配置含未知字段或格式异常，已保留原文件，请核对后重载")
    result = {}
    for section, meta in GROUPS.items():
        nested = old.get(section, {})
        if not isinstance(nested, dict) or nested.keys() - meta["items"].keys():
            raise ValueError(f"配置分组 {section} 异常，已保留原文件，请核对后重载")
        result[section] = {}
        for name, item in meta["items"].items():
            value = nested.get(name, old.get(name, item["default"]))
            if value is None or (
                name in old and (type(old[name]) is not type(value) or value != old[name])
            ):
                raise ValueError(f"配置项 {name} 为空值或新旧值冲突，已保留原文件，请核对后重载")
            result[section][name] = value
    return result


def _write_next_to(path, content, suffix):
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.", suffix=suffix, delete=False
    ) as file:
        target = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        except OSError:
            file.close()
            target.unlink(missing_ok=True)
            raise
    return target


def migrate_config_file(path: Path) -> Path | None:
    """保留原始字节备份。失败时必须中止导入，不能让宿主清掉旧字段。"""
    try:
        original = path.read_bytes()
    except FileNotFoundError:
        return None
    old = json.loads(original, object_pairs_hook=_unique)
    grouped = _grouped(old)
    if not old.keys() & SCHEMA.keys():
        return None
    encoded = (json.dumps(grouped, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode(
        "utf-8-sig"
    )
    backup = _write_next_to(path, original, ".before-groups.bak")
    pending = _write_next_to(path, encoded, ".tmp")
    try:
        if backup.read_bytes() != original or json.loads(pending.read_bytes()) != grouped:
            raise OSError("插件配置备份或待写入文件校验失败，已停止迁移")
        if path.read_bytes() != original:
            raise RuntimeError("插件配置在迁移过程中发生变更，已停止写入，请重载插件")
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)
    if path.read_bytes() != encoded:
        raise OSError("插件配置迁移后校验失败，请检查原配置备份")
    return backup


def prepare_installed_config() -> Path | None:
    # 测试和离线导入源码时，不能访问其他安装目录的配置。
    try:
        from astrbot.core.utils.astrbot_path import (
            get_astrbot_config_path,
            get_astrbot_plugin_path,
        )
    except ImportError:
        return None
    folder = Path(__file__).parent
    if (Path(get_astrbot_plugin_path()) / folder.name).resolve() != folder.resolve():
        return None
    return migrate_config_file(Path(get_astrbot_config_path()) / f"{folder.name}_config.json")
