"""模型报错规则。只消费原生请求的完成状态，不依赖聊天正文、工具结果或会话标识。"""

from __future__ import annotations

import collections
import contextlib
import hashlib
import math
import re
import sqlite3
from pathlib import Path
from typing import NamedTuple

from . import ledger, privacy

PRESETS = {"sensitive": 3, "balanced": 6, "quiet": 10}
WINDOW = 300
COOLDOWN = 1800
REOPEN = 86400
HISTORY_LIMIT = 200
MAX_REPLAY = 200_000
BATCH = 2048
COLUMNS = "id, created_at, duration, provider_id, provider_model, plugin_id, status"
HIDDEN = "已隐藏"
UNKNOWN = "未标注发起方"


class Unavailable(Exception):
    """给管理员看的可操作提示，不含数据库路径或异常原文。"""


class Attempt(NamedTuple):
    finish: float
    number: int
    start: float
    provider: str
    model: str
    caller: str
    error: bool


def label(raw: str, default: str = HIDDEN) -> str:
    """只允许单行短名称，避免把 URL、凭据、控制字符或消息平台指令带入私信。"""
    value = str(raw or "").strip()
    if not value:
        return default
    if (
        len(value) > 160
        or "://" in value
        or privacy.scrub(value) != value
        or not re.fullmatch(r"[\w .:/()（）+@#-]+", value)
        or re.search(r"(?i)(?:sk-|abk_|ghp_|github_pat_|bearer\s|[\da-zA-Z]{48,})", value)
    ):
        # 同名占位符会把本来无关的线路合并，造成错误率和提醒失真。
        suffix = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        return f"{HIDDEN} · {suffix}"
    return value


def attempt(row) -> Attempt | None:
    number, created, duration, provider, model, caller, status = row
    if status not in ("completed", "error"):
        return None
    try:
        start = ledger.stamp(created)
        elapsed = float(duration or 0)
        if not math.isfinite(elapsed) or not 0 <= elapsed <= 31536000:
            raise ValueError
        return Attempt(
            start + elapsed,
            int(number),
            start,
            label(provider),
            label(model),
            label(caller, UNKNOWN),
            status == "error",
        )
    except (ValueError, TypeError, OverflowError, OSError) as exc:
        raise Unavailable("有请求的时间或耗时格式异常，已暂停本次检查。") from exc


@contextlib.contextmanager
def reader(path: Path | None):
    if not path or not path.is_file():
        raise Unavailable("没有可读的原生请求统计，无法监测模型报错。请检查 AstrBot 的统计功能。")
    try:
        with contextlib.closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            cols = {c[1] for c in db.execute("PRAGMA table_info(chat_request_stats)")}
            if set(COLUMNS.split(", ")) - cols:
                raise Unavailable("AstrBot 缺少逐次请求统计字段，无法监测模型报错。")
            yield db
    except (OSError, sqlite3.Error) as exc:
        raise Unavailable("读取原生请求统计失败，请稍后重试。") from exc


def latest(db) -> list:
    row = db.execute(
        "SELECT id,created_at FROM chat_request_stats ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return list(row) if row else [0, ""]


def read_batch(path: Path | None, cursor: list | None) -> tuple[list, list, bool]:
    """用已提交的主键推进。首次启用或宿主重建统计时只确定起点，不补发旧消息。"""
    with reader(path) as db:
        top = latest(db)
        if cursor is None or cursor[0] > top[0]:
            return top, [], True
        if cursor[0]:
            old = db.execute(
                "SELECT created_at FROM chat_request_stats WHERE id=?", (cursor[0],)
            ).fetchone()
            if (old and old[0] != cursor[1]) or (not old and top[0] == cursor[0]):
                return top, [], True
        if cursor == top:
            return cursor, [], False
        rows = db.execute(
            f"SELECT {COLUMNS} FROM chat_request_stats WHERE id>? ORDER BY id LIMIT ?",
            (cursor[0], BATCH),
        ).fetchall()
        return list(rows[-1][:2]), rows, False


class Detector:
    """离线试算与实时监测共享同一组规则。每个服务商和模型独立计算。"""

    def __init__(self, preset: str, state: dict | None = None):
        if preset not in PRESETS:
            raise ValueError("提醒灵敏度无效")
        self.preset = preset
        self.minimum = PRESETS[preset]
        self.lanes = {}
        self.events = list((state or {}).get("events", []))
        self.open = {}
        self.reports = 0
        self.recoveries = 0
        self.changed = False
        self.transitions = []
        for lane in (state or {}).get("lanes", []):
            lane = dict(lane)
            lane["recent"] = collections.deque(lane["recent"])
            key = lane["provider"], lane["model"]
            self.lanes[key] = lane
        for e in self.events:
            if not e.get("end") and not e.get("closed"):
                self.open[(e["provider"], e["model"])] = e

    def snapshot(self) -> dict:
        # 保留全部未结事件和最近的已结束事件。只在保存时序列化近期窗口。
        recent = self.events[-HISTORY_LIMIT:]
        older = [
            e for e in self.events[:-HISTORY_LIMIT] if not e.get("end") and not e.get("closed")
        ]
        return {
            "lanes": [dict(l, recent=list(l["recent"])) for l in self.lanes.values()],
            "events": older + recent,
        }

    def _check(self, key, lane, now):
        current = self.open.get(key)
        if current and lane.get("third") and now >= lane["last_error"] + WINDOW:
            current["end"] = max(lane["third"], lane["last_error"] + WINDOW)
            self.recoveries += 1
            self.transitions.append(("recovery", current))
            del self.open[key]
            self.changed = True
        queue = lane["recent"]
        while queue and queue[0][0] <= now - WINDOW:
            lane["errors"] -= queue.popleft()[1]
            self.changed = True

    def advance(self, now: float) -> None:
        """时间流逝可以结束观察期，但没有三次真实成功绝不报恢复。"""
        for key, lane in list(self.lanes.items()):
            self._check(key, lane, now)
            if key not in self.open and not lane["recent"] and lane["last_sent"] + COOLDOWN <= now:
                del self.lanes[key]
                self.changed = True

    def feed(self, a: Attempt) -> None:
        key = a.provider, a.model
        lane = self.lanes.get(key)
        if lane is None:
            lane = self.lanes[key] = {
                "provider": a.provider,
                "model": a.model,
                "recent": collections.deque(),
                "errors": 0,
                "last_sent": -COOLDOWN,
                "last_error": 0,
                "good": 0,
                "at": 0,
            }
        # 正常情况下写入顺序即完成顺序。跨批次晚入库的记录按观测顺序处理，不回拨时钟。
        now = lane["at"] = max(a.finish, lane["at"])
        self.changed = True
        self._check(key, lane, now)
        q = lane["recent"]
        q.append((now, a.error, a.caller if a.error else "", a.start, a.number))
        if not a.error:
            lane["good"] += 1
            if lane["good"] == 3:
                lane["third"] = now
                self._check(key, lane, now)
            return
        lane["errors"] += 1
        lane["good"] = 0
        lane.pop("third", None)
        lane["last_error"] = now
        current = self.open.get(key)
        if current and now - current["latest"] >= REOPEN:
            current["closed"] = "stale"
            del self.open[key]
            current = None
        if current:
            counts = current["callers"]
            counts[a.caller] = counts.get(a.caller, 0) + 1
            current["count"] += 1
            current["latest"] = now
            current["first_start"] = min(current["first_start"], a.start)
            current["last_start"] = max(current["last_start"], a.start)
            current["through_id"] = max(current["through_id"], a.number)
            return
        n = lane["errors"]
        if n < self.minimum or 2 * n < len(q) or now - lane["last_sent"] < COOLDOWN:
            return
        failed = [r for r in q if r[1]]
        counts = collections.Counter(r[2] for r in failed)
        top, num = counts.most_common(1)[0]
        event = {
            "ref": f"{a.number}-{int(a.finish)}",
            "provider": a.provider,
            "model": a.model,
            "preset": self.preset,
            "first": failed[0][0],
            "trigger": now,
            "latest": now,
            "end": None,
            "errors": n,
            "total": len(q),
            "top": top,
            "top_count": num,
            "count": n,
            "callers": dict(counts),
            "first_start": min(r[3] for r in failed),
            "last_start": max(r[3] for r in failed),
            "through_id": max(r[4] for r in failed),
        }
        lane["last_sent"] = now
        self.open[key] = event
        self.events.append(event)
        self.reports += 1
        self.transitions.append(("error", event))


def overview(path: Path | None, now: float) -> dict:
    """只在打开「模型报错」时读取。关闭私信也能定位未达到提醒条件的零星错误。"""
    with reader(path) as db:
        through = latest(db)[0]
        rows = db.execute(
            """SELECT provider_id, provider_model, COUNT(*), SUM(status='error'),
                      SUM(status='completed'), SUM(status='aborted')
               FROM chat_request_stats WHERE created_at BETWEEN ? AND ? AND id<=?
               GROUP BY provider_id, provider_model
               ORDER BY SUM(status='error') DESC, provider_id, provider_model""",
            (ledger.utc(now - 86400), ledger.utc(now), through),
        ).fetchall()
    affected = [row for row in rows if row[3]]
    return {
        "available": True,
        "anchor": now,
        "through_id": through,
        "total": sum(r[2] for r in rows),
        "errors": sum(r[3] or 0 for r in rows),
        "completed": sum(r[4] or 0 for r in rows),
        "aborted": sum(r[5] or 0 for r in rows),
        "affected": len(affected),
        "groups": [
            {
                "provider": label(provider),
                "model": label(model),
                "errors": errors,
                "valid": errors + (ok or 0),
                "can_filter": bool(provider and model)
                and label(provider) == provider
                and label(model) == model,
            }
            for provider, model, _, errors, ok, _ in affected[:5]
        ],
    }


def replay(path: Path | None, window: str, now: float) -> dict:
    """在只读事务中固定数据集。避免后台长时间持有宿主读取锁，查询后再试算。"""
    if window not in ("24h", "3d", "7d"):
        raise ValueError("只支持 24 小时、3 天或 7 天的试算")
    since = now - ledger.WINDOWS[window] * 86400
    with reader(path) as db:
        query = f"SELECT {COLUMNS} FROM chat_request_stats WHERE created_at>=? AND created_at<=? LIMIT ?"
        rows = db.execute(query, (ledger.utc(since), ledger.utc(now), MAX_REPLAY + 1)).fetchall()
    if len(rows) > MAX_REPLAY:
        raise Unavailable("本次试算超过 20 万次请求，请缩短时间范围。没有使用抽样结果。")
    counts = collections.Counter(r[-1] for r in rows)
    attempts = sorted(a for r in rows if (a := attempt(r)) is not None)
    result = {}
    for preset in PRESETS:
        d = Detector(preset)
        for a in attempts:
            d.feed(a)
        d.advance(now)
        result[preset] = {
            "reports": d.reports,
            "recoveries": d.recoveries,
            "events": list(reversed(d.events[-HISTORY_LIMIT:])),
        }
    return {
        "window": window,
        "since": since,
        "until": now,
        "total": len(rows),
        "errors": counts["error"],
        "aborted": counts["aborted"],
        "completed": counts["completed"],
        "presets": result,
    }
