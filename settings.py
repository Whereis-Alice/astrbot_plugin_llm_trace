"""页面可更改的设置白名单。整包校验后再交给 AstrBot 持久化。"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import privacy

with Path(__file__).with_name("_conf_schema.json").open(encoding="utf-8-sig") as source:
    SCHEMA = json.load(source)
# 通知需要私聊目标和管理员校验。普通采集接口不能绕过专用接口修改，或读出个人账号。
PUBLIC = {k for k in SCHEMA if not k.startswith("alerts_")} - {"storage_dir", "enable_webapi"}
BOUNDS = {
    "retention_days": (0, 3650),
    "error_retention_days": (0, 3650),
    "auto_cleanup_interval_days": (1, 365),
    "max_records": (0, 1000000),
    "max_disk_mb": (0, 1048576),
    "max_record_size_kb": (0, 1048576),
    "context_window": (0, 100000000),
    "flush_timeout_sec": (5, 86400),
}


def values(config):
    result = {key: config.get(key, SCHEMA[key]["default"]) for key in sorted(PUBLIC)}
    result["server_time"] = int(time.time())
    result["debug_active"] = privacy.mode_for(config, result["debug_session"]) == "debug"
    return result


def validate(body, parse_bool):
    if (
        not isinstance(body, dict)
        or not body
        or body.keys() - (PUBLIC | {"debug_minutes"})
        or "debug_until" in body
    ):
        raise ValueError("缺少设置或包含不可修改的字段")
    updates = {}
    for key, raw in body.items():
        if key == "debug_minutes":
            continue
        info = SCHEMA[key]
        if info["type"] == "bool":
            value = parse_bool(raw)
        elif info["type"] == "int":
            if not re.fullmatch(r"[0-9]+", str(raw)):
                raise ValueError(f"{info['description']} 需要非负整数")
            value = int(raw)
            lo, hi = BOUNDS[key]
            if not lo <= value <= hi:
                raise ValueError(f"{info['description']} 范围为 {lo} 至 {hi}")
        else:
            if not isinstance(raw, str) or len(raw) > 65536:
                raise ValueError("文本数据格式或长度不正确")
            value = raw.strip()
            if "options" in info and value not in info["options"]:
                raise ValueError(f"{info['description']} 选项无效")
            if key == "price_table":
                value = json.dumps(privacy.pricing_table(value), ensure_ascii=False, indent=2)
            if key == "auto_cleanup_time" and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
                raise ValueError("清理时间须为 00:00 到 23:59")
        updates[key] = value
    if "debug_session" in body or "debug_minutes" in body:
        minutes = int(str(body.get("debug_minutes", -1)))
        if not 0 <= minutes <= 1440:
            raise ValueError("调试时长范围为 1 至 1440 分钟，0 表示停止")
        if minutes and not updates.get("debug_session"):
            raise ValueError("请填写一个会话 UMO")
        if not minutes:
            updates["debug_session"] = ""
        updates["debug_until"] = int(time.time()) + minutes * 60 if minutes else 0
    return updates
