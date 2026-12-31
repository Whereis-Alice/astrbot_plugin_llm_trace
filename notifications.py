"""模型报错监测与管理员私信。与正文采集、发送给用户的回复、原生计数完全独立。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import alerts

INTERVAL = 10
FRESH = 180
RESULTS = {
    "pending": "结果待确认",
    "accepted": "已交给平台",
    "failed": "平台发送失败",
    "timeout": "发送超时，结果未知",
    "inactive": "接收人或平台不可用",
    "muted": "静默中，未发送",
    "old": "已过期，未补发",
    "changed": "设置已改变，未发送",
    "suppressed": "未发送过报错提醒，跳过恢复通知",
    "limited": "短时通知过多，已限频",
}
CONFIG = (
    "alerts_enabled",
    "alerts_preset",
    "alerts_recovery",
    "alerts_bot",
    "alerts_admin",
)
# 部分适配器会把 FriendMessage 的 session_id 直接当成群或频道地址。
# 只开放能明确区分个人收件人的平台，并按平台校验个人标识。
PERSONAL_IDS = {
    "aiocqhttp": r"[1-9][0-9]{3,19}",
    "telegram": r"[1-9][0-9]{0,18}",
    "dingtalk": r"[\w.-]{1,128}",
    "lark": r"ou_[a-zA-Z0-9_-]{1,125}",
    "line": r"U[0-9a-fA-F]{32}",
    "slack": r"[UW][A-Z0-9]{7,31}",
}


def options(config) -> dict:
    return {
        "alerts_enabled": config.get("alerts_enabled", False) is True,
        "alerts_preset": config.get("alerts_preset", "balanced"),
        "alerts_recovery": config.get("alerts_recovery", False) is True,
        "alerts_bot": str(config.get("alerts_bot") or "").strip(),
        "alerts_admin": str(config.get("alerts_admin") or "").strip(),
    }


def platforms(context) -> dict:
    result = {}
    seen = set()
    manager = getattr(context, "platform_manager", None)
    for bot in getattr(manager, "platform_insts", ()) or ():
        with contextlib.suppress(Exception):
            meta = bot.meta()
            ident, name = str(meta.id or ""), str(meta.name or "").lower()
            if ident in seen:
                result.pop(ident, None)
                continue
            seen.add(ident)
            if (
                re.fullmatch(r"[^:\x00-\x1f\x7f]{1,128}", ident)
                and ident.strip() == ident
                and name in PERSONAL_IDS
                and getattr(meta, "support_proactive_message", True) is not False
            ):
                result[ident] = name
    return result


def target(context, cfg: dict) -> str:
    bot, user = cfg["alerts_bot"], cfg["alerts_admin"]
    platform = platforms(context).get(bot)
    if not platform:
        raise ValueError("请选择已启用且支持主动私聊的机器人。")
    if not re.fullmatch(PERSONAL_IDS[platform], user):
        raise ValueError("请填写管理员的个人账号，不能填写群号、会话地址或多个接收人。")
    address = f"{bot}:FriendMessage:{user}"
    try:
        admins = context.get_config().get("admins_id") or []
    except Exception as exc:
        raise ValueError("暂时无法验证管理员身份，请检查 AstrBot 的管理员设置。") from exc
    if not isinstance(admins, (list, tuple, set)) or user not in {str(v) for v in admins}:
        raise ValueError("这个账号不在 AstrBot 管理员列表中。请核对账号和机器人。")
    return address


def hint(user: str) -> str:
    return ("***" + user[-3:] if len(user) > 4 else "***") if user else ""


def fingerprint(cfg):
    # 私信接收人变化后，旧故障的恢复通知不能发给新接收人。
    return hashlib.sha256((cfg["alerts_bot"] + "\0" + cfg["alerts_admin"]).encode()).hexdigest()


def message(kind: str, event: dict) -> str:
    if kind == "test":
        return "【LLM 输入输出记录 · 测试通知】\n模型报错通知的管理员私信通道可用。这是一条手动测试消息。"
    recovery = kind == "recovery"
    stamp = (
        datetime.fromtimestamp(event["end" if recovery else "trigger"], timezone.utc)
        .astimezone()
        .strftime("%m-%d %H:%M:%S %z")
    )
    title = "模型请求已恢复" if recovery else "模型请求集中报错"
    lines = [
        f"【{title}】{stamp}",
        f"服务商 {event['provider']}\n模型 {event['model']}",
    ]
    if recovery:
        lines.append(
            f"连续成功至少 3 次，近 5 分钟无新错误。本次事件累计报错 {event['count']} 次。"
        )
    else:
        count, total = event["errors"], event["total"]
        lines.append(f"近 5 分钟 {total} 次有效请求，{count} 次报错（{count / total:.1%}）。")
        lines.append(f"主要发起方 {event['top']}（{event['top_count']} 次报错）")
    lines.append("在「异常中心 → 模型报错」查看详情。")
    return "\n".join(lines)


def _load(path: Path) -> dict:
    if not path.exists():
        return {"history": [], "muted_until": 0}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or not isinstance(state.get("history"), list):
            raise TypeError
        for field in ("events", "history", "lanes"):
            entries = state.get(field, [])
            if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
                raise TypeError
        cursor = state.get("cursor")
        if cursor is not None and (
            not isinstance(cursor, list)
            or len(cursor) != 2
            or type(cursor[0]) is not int
            or not isinstance(cursor[1], str)
        ):
            raise ValueError
        return state
    except (OSError, ValueError, TypeError) as exc:
        raise alerts.Unavailable(
            "无法读取通知状态，已暂停发送。请检查插件数据目录中的 alerts.json。"
        ) from exc


def _save(path: Path, data: dict):
    # 先落盘检查点，再投递。若进程在投递中途退出，保留待确认状态，不盲目重发。
    path.parent.mkdir(exist_ok=True, parents=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".alerts-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


def _reset(state, cursor, recipient=None):
    for event in state.get("events", []):
        if not event.get("end") and not event.get("closed"):
            event["closed"] = "reset"
    state.update(cursor=cursor, lanes=[], recipient=recipient)
    if cursor is None:
        state["muted_until"] = 0
        state.pop("silenced_through", None)


def _log(state, cfg, now, kind, event, result):
    row = {
        "kind": kind,
        "ts": now,
        "ref": event.get("ref"),
        "result": result,
        "provider": event.get("provider"),
        "model": event.get("model"),
        "to": hint(cfg["alerts_admin"]),
        "bot": alerts.label(cfg["alerts_bot"]),
    }
    history = state["history"]
    history.append(row)
    del history[: -alerts.HISTORY_LIMIT]
    return row


def _advance(path, state, cfg, now):
    # AstrBot 自带配置页也能更换账号，热重载后不向新管理员发送旧事件。
    recipient = fingerprint(cfg)
    cursor, rows, reset = alerts.read_batch(
        path, state.get("cursor") if state.get("recipient") == recipient else None
    )
    if reset:
        _reset(state, cursor, recipient)
        return [], True, False
    detector = alerts.Detector(cfg["alerts_preset"], state)
    for attempt in sorted(a for r in rows if (a := alerts.attempt(r)) is not None):
        detector.feed(attempt)
    more = len(rows) == alerts.BATCH
    if not more:
        detector.advance(now)
    if not detector.changed and not rows:
        return [], False, False
    state.update(detector.snapshot(), cursor=cursor)
    jobs = []
    recent = state["recent_attempts"] = [
        t for t in state.get("recent_attempts", []) if t > now - 60
    ]
    for kind, event in detector.transitions:
        if kind == "recovery" and not cfg["alerts_recovery"]:
            continue
        when = event["end" if kind == "recovery" else "trigger"]
        result = "pending"
        if min(when, now) < state.get("muted_until", 0) or when <= state.get("silenced_through", 0):
            result = "muted"
        elif now - when > FRESH:
            result = "old"
        elif kind == "recovery" and event.get("reported_to") != fingerprint(cfg):
            result = "suppressed"
        elif len(recent) >= 6:
            result = "limited"
        row = _log(state, cfg, now, kind, event, result)
        if result == "pending":
            recent.append(now)
            jobs.append((row, event))
    return jobs, True, more


class Monitor:
    def __init__(self, plugin):
        self.plugin = plugin
        self.path = plugin.recorder.storage.base_dir / "alerts.json"
        self.lock = asyncio.Lock()
        self.poll_lock = asyncio.Lock()
        self.preview_lock = asyncio.Lock()
        self.cache = None
        self.task = None
        self.wake = asyncio.Event()
        self.closed = False
        self.last_check = None
        self.problem = ""
        self.generation = 0
        self._revision = secrets.token_urlsafe(16)
        self._last_options = self.cfg

    @property
    def revision(self):
        # 仅用于拒绝旧页面操作。随机标记不能被用来推测管理员账号。
        if self.cfg != self._last_options:
            self._invalidate()
        return self._revision

    def _invalidate(self):
        self._last_options = self.cfg
        self._revision = secrets.token_urlsafe(16)
        self.generation += 1

    def _check_revision(self, revision):
        if self.closed or (revision is not None and revision != self.revision):
            raise ValueError("通知设置已变更，请关闭弹窗并刷新页面后重新确认。")

    @property
    def cfg(self):
        return options(self.plugin.config)

    @property
    def source(self):
        return self.plugin.ledger.path

    def _schedule(self):
        self.wake.set()
        if not self.closed and self.cfg["alerts_enabled"] and (not self.task or self.task.done()):
            self.task = asyncio.create_task(self._run(), name="llm_trace.alerts")

    async def start(self):
        if self.cfg["alerts_enabled"]:
            self._schedule()
        elif self.path.is_file():
            try:
                async with self.lock:
                    state = await asyncio.to_thread(_load, self.path)
                    if state.get("cursor") is not None:
                        _reset(state, None)
                        await asyncio.to_thread(_save, self.path, state)
            except (OSError, alerts.Unavailable):
                self.problem = "读取通知状态失败，请检查插件数据目录。"

    async def stop(self):
        self.closed = True
        self.wake.set()
        if self.task:
            await self.task

    async def _run(self):
        while not self.closed and self.cfg["alerts_enabled"]:
            self.wake.clear()
            try:
                more = await self.poll()
                self.problem = ""
                if more:
                    await asyncio.sleep(0)
                    continue
            except alerts.Unavailable as exc:
                self.problem = str(exc)
            except Exception:  # noqa: BLE001 - 宿主适配器异常不能结束监测或泄露私信参数。
                self.problem = "检查失败，请确认插件数据目录可读写。稍后会自动重试。"
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.wake.wait(), timeout=INTERVAL)

    async def poll(self, now=None):
        """只读增量查询。发送期间不占用储存锁，也不在事件/模型回调内等待网络。"""
        async with self.poll_lock:
            async with self.lock:
                cfg = self.cfg
                if self.closed or not cfg["alerts_enabled"]:
                    return False
                clock = time.time() if now is None else now
                state = await asyncio.to_thread(_load, self.path)
                jobs, changed, more = await asyncio.to_thread(
                    _advance, self.source, state, cfg, clock
                )
                if changed:
                    await asyncio.to_thread(_save, self.path, state)
                self.last_check = clock
                generation = self.generation
            for row, event in jobs:
                await self._deliver(row, event, cfg, generation)
            return more

    async def _send(self, cfg, text):
        try:
            address = target(self.plugin.context, cfg)
        except ValueError:
            return "inactive"
        try:
            from astrbot.api.event import MessageChain

            ok = await asyncio.wait_for(
                self.plugin.context.send_message(address, MessageChain().message(text)),
                timeout=8,
            )
            return "accepted" if ok else "failed"
        except asyncio.TimeoutError:
            return "timeout"
        except Exception:  # noqa: BLE001 - 第三方适配器的错误原文可能含账号和凭据。
            return "failed"

    async def _deliver(self, job, event, cfg, generation):
        if self.closed or self.generation != generation or self.cfg != cfg:
            result = "changed"
        else:
            result = await self._send(cfg, message(job["kind"], event))
        async with self.lock:
            state = await asyncio.to_thread(_load, self.path)
            for row in reversed(state["history"]):
                if row == job:
                    row["result"] = result
                    break
            if result == "accepted" and job["kind"] == "error":
                for stored in reversed(state.get("events", [])):
                    if stored["ref"] == job["ref"]:
                        stored["reported_to"] = fingerprint(cfg)
                        break
            await asyncio.to_thread(_save, self.path, state)
        return result

    async def configure(self, body: dict, *, revision=None):
        if not body or body.keys() - set(CONFIG):
            raise ValueError("通知设置包含未知字段。")
        async with self.lock:
            self._check_revision(revision)
            old = self.cfg
            cfg = {**old, **body}
            if any(type(cfg[k]) is not bool for k in ("alerts_enabled", "alerts_recovery")):
                raise ValueError("开关值无效。")
            if (
                not isinstance(cfg["alerts_preset"], str)
                or cfg["alerts_preset"] not in alerts.PRESETS
            ):
                raise ValueError("请选择有效的提醒灵敏度。")
            for key in ("alerts_admin", "alerts_bot"):
                if not isinstance(cfg[key], str) or len(cfg[key]) > 128:
                    raise ValueError("通知目标格式无效。")
                cfg[key] = cfg[key].strip()
            if cfg["alerts_bot"] != old["alerts_bot"] and "alerts_admin" not in body:
                raise ValueError("更换机器人后请重新填写接收账号。")
            if cfg["alerts_enabled"] or (
                cfg["alerts_admin"] and fingerprint(old) != fingerprint(cfg)
            ):
                target(self.plugin.context, cfg)
            if cfg == old:
                return
            changed = old["alerts_enabled"] != cfg["alerts_enabled"] or fingerprint(
                cfg
            ) != fingerprint(old)
            original = None
            if changed and cfg["alerts_enabled"]:
                cursor, _, _ = await asyncio.to_thread(alerts.read_batch, self.source, None)
                original = await asyncio.to_thread(_load, self.path)
                state = {
                    **original,
                    "events": [dict(e) for e in original.get("events", [])],
                }
                _reset(state, cursor, fingerprint(cfg))
                await asyncio.to_thread(_save, self.path, state)
            if not self.plugin._apply_settings(cfg):
                if original is not None:
                    await asyncio.to_thread(_save, self.path, original)
                raise ValueError("保存通知配置失败，请检查配置目录权限。")
            self._invalidate()
            self.problem = ""
            self.last_check = None if changed else self.last_check
            self._schedule()
            if changed and not cfg["alerts_enabled"] and self.path.exists():
                # 状态文件损坏时也要允许管理员立刻关闭发送。
                try:
                    state = await asyncio.to_thread(_load, self.path)
                    _reset(state, None)
                    await asyncio.to_thread(_save, self.path, state)
                except (OSError, alerts.Unavailable):
                    self.problem = "私信已关闭，通知状态重置失败，请检查插件数据目录。"

    async def mute(self, minutes: int, *, revision=None):
        if type(minutes) is not int or minutes not in (0, 30, 60, 240, 1440):
            raise ValueError("静默时长无效。")
        async with self.lock:
            self._check_revision(revision)
            if not self.cfg["alerts_enabled"]:
                raise ValueError("请先启用模型报错通知。")
            state = await asyncio.to_thread(_load, self.path)
            now = time.time()
            if not minutes and state.get("muted_until", 0):
                # 手动解除前已结束、稍后才读到的请求也应静默。
                state["silenced_through"] = min(now, state["muted_until"])
            state["muted_until"] = now + minutes * 60 if minutes else 0
            await asyncio.to_thread(_save, self.path, state)
            self._invalidate()

    async def test(self, *, revision=None):
        async with self.lock:
            self._check_revision(revision)
            cfg = self.cfg
            if not cfg["alerts_enabled"]:
                raise ValueError("仅能向已启用且已保存的管理员发送测试通知。")
            target(self.plugin.context, cfg)
            state = await asyncio.to_thread(_load, self.path)
            now = time.time()
            if state.get("muted_until", 0) > now:
                raise ValueError("当前正在静默，请先解除静默。")
            if now - state.get("last_test", -60) < 60:
                raise ValueError("测试消息每分钟限发一次，请稍后再试。")
            state["last_test"] = now
            row = _log(state, cfg, now, "test", {}, "pending")
            await asyncio.to_thread(_save, self.path, state)
            generation = self.generation
        return await self._deliver(row, {}, cfg, generation)

    async def summary(self):
        async with self.lock:
            cfg = self.cfg
            warning = self.problem
            try:
                state = await asyncio.to_thread(_load, self.path)
            except alerts.Unavailable as exc:
                state = {}
                warning = str(exc)
            if cfg["alerts_enabled"]:
                try:
                    target(self.plugin.context, cfg)
                except ValueError as exc:
                    warning = str(exc)
            admin = cfg.pop("alerts_admin")
            cfg.update(admin_hint=hint(admin), platforms=platforms(self.plugin.context))
            events = list(reversed(state.get("events", [])))
            for e in events:
                e.pop("reported_to", None)
            return {
                "revision": self.revision,
                "config": cfg,
                "events": events,
                "history": list(reversed(state.get("history", []))),
                "muted_until": state.get("muted_until", 0),
                "now": time.time(),
                "last_check": self.last_check,
                "issue": warning,
                "results": RESULTS,
                "thresholds": alerts.PRESETS,
                "interval": INTERVAL,
            }

    async def preview(self, window: str):
        async with self.preview_lock:
            now = time.time()
            if (
                self.cache
                and self.cache["window"] == window
                and 0 <= now - self.cache["until"] < 15
            ):
                return self.cache
            self.cache = await asyncio.to_thread(alerts.replay, self.source, window, now)
            return self.cache
