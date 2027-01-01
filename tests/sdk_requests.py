"""使用 AstrBot 4.30.5 原生请求上下文和异步写入器做隔离验收，不连接模型或读取生产数据库。

仅在安装了 AstrBot 的独立 Python 进程中运行。请设置临时目录，运行 python -B tests/sdk_requests.py。
"""

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, patch


async def check(folder):
    from astrbot.core.db.chat_usage_writer import ChatUsageWriter
    from astrbot.core.db.po import ChatRequestStat
    from astrbot.core.provider.entities import TokenUsage
    from astrbot.core.provider.sources import chat_request as source
    from astrbot.core.utils.astrbot_path import get_astrbot_root
    from astrbot.core.utils.plugin_scope import plugin_scope
    from astrbot_plugin_llm_trace.ledger import RequestLedger
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    assert Path(get_astrbot_root()) == folder
    path = folder / "attempts.db"
    engine = create_async_engine("sqlite+aiosqlite:///" + path.as_posix())
    async with engine.begin() as conn:
        await conn.run_sync(ChatRequestStat.__table__.create)
    sessions = async_sessionmaker(engine)
    writer = ChatUsageWriter(SimpleNamespace(get_db=sessions))
    ledger = RequestLedger({}, path=path, writer=writer)
    provider = SimpleNamespace(provider_config={"id": "fake"})
    tries = 0

    class Retryable(Exception):
        status_code = 503

    async def factory():
        nonlocal tries
        tries += 1
        if tries == 1:
            raise Retryable("expected test failure")
        return object()

    async def stream():
        for i in range(75):
            yield i

    def call(model, factory=factory, streaming=False):
        return source.chat_request(
            provider,
            "mock",
            model,
            factory,
            conversation_id="synthetic",
            max_attempts=2,
            streaming=streaming,
        )

    async def small(i):
        with plugin_scope(f"demo/plugin{i % 3}"):
            async with call("bursts") as (_, a):
                await asyncio.sleep(0)
                a.usage = TokenUsage(3, 1, 2)

    try:
        with patch.object(source, "db_helper", SimpleNamespace(chat_usage_writer=writer)):
            with plugin_scope("demo/retry"):
                async with call("retry") as (_, a):
                    a.usage = TokenUsage(10, 3, 4)
                assert tries == 2
            with plugin_scope("demo/stream"):
                async with call("stream", stream, True) as (parts, a):
                    values = []
                    async for tok in parts:
                        a.mark_first_token()
                        values.append(tok)
                    assert values == list(range(75))
                    a.usage = TokenUsage(7, 2, 5)
                try:
                    async with call("stream", stream, True) as (parts, a):
                        async for _tok in parts:
                            a.mark_first_token()
                            raise asyncio.CancelledError()
                except asyncio.CancelledError:
                    pass
            async with call("no_usage"):
                pass
            first = await ledger.fetch({"window": "all", "page_size": 100})
            assert first["checked"] and first["flushed"]
            assert first["total"] == 5 and first["totals"]["plugin_calls"] == 4
            assert first["statuses"] == {"completed": 3, "error": 1, "aborted": 1}
            assert first["totals"]["known"] == 2
            assert first["totals"]["tokens"] == 31
            assert (
                len(
                    [
                        r
                        for r in first["items"]
                        if r["model"] == "stream" and r["status"] == "completed"
                    ]
                )
                == 1
            )
            assert [c["calls"] for c in first["callers"] if c["name"] == "demo/retry"] == [2]
            print(
                "REAL_HOST_ATTEMPTS",
                first["total"],
                first["statuses"],
                "plugin calls",
                first["totals"]["plugin_calls"],
                "tokens",
                first["totals"]["tokens"],
            )
            await asyncio.gather(*(small(i) for i in range(600)))
            after = await ledger.fetch({"window": "all", "page_size": 200})
            assert after["checked"] and after["flushed"]
            assert after["total"] == 605 and after["totals"]["plugin_calls"] == 604
            assert after["statuses"] == {"completed": 603, "error": 1, "aborted": 1}
            assert after["totals"]["tokens"] == 3631
            assert sorted(c["calls"] for c in after["callers"]) == [1, 2, 2, 200, 200, 200]
            pin = await ledger.fetch(
                {
                    "window": "all",
                    "through_id": first["through_id"],
                    "anchor": first["anchor"],
                    "page_size": 100,
                }
            )
            assert first == pin
            ledger.config.update(
                per_call_prices=[
                    {"model": "retry", "price": 0.02, "charge": "all"},
                    {"model": "stream", "price": 0.03},
                    {"model": "no_usage", "price": 0.04},
                    {"model": "bursts", "price": 0.001},
                ],
                price_table='{"*":{"input":100,"output":200}}',
            )
            priced = await ledger.fetch({"window": "all"})
            assert priced["checked"] and priced["total"] == 605
            assert priced["totals"]["per_call_matched"] == 605
            assert priced["totals"]["per_call_billed"] == 604
            assert priced["totals"]["token_priced"] == 0
            assert priced["totals"]["cost"] == 0.71
            assert sorted(c["cost"] for c in priced["callers"]) == [
                0.03,
                0.04,
                0.04,
                0.2,
                0.2,
                0.2,
            ]
            print("REAL_HOST_BILLING", priced["total"], "requests, 604 billable, 0.71 verified")
            print(
                "REAL_HOST_CONCURRENCY",
                after["total"],
                "verified plugin calls",
                after["totals"]["plugin_calls"],
                "historic snapshot",
                pin["total"],
                "stable",
            )
            await check_alerts(folder, ledger, call, plugin_scope)
    finally:
        await writer.close()
        await engine.dispose()


async def check_alerts(folder, ledger, call, plugin_scope):
    """复用宿主的请求写入、会话解析、消息链和平台选择，末端只连接本地列表。"""
    from astrbot.core.star.context import Context
    from astrbot_plugin_llm_trace.notifications import Monitor

    sent = []

    async def collect(session, chain):
        sent.append((str(session), chain.get_plain_text()))

    adapter = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="demo", name="aiocqhttp"), send_by_session=collect
    )
    context = SimpleNamespace(
        platform_manager=SimpleNamespace(platform_insts=[adapter]),
        get_config=lambda umo=None: {"admins_id": ["12345678"]},
    )
    context.send_message = MethodType(Context.send_message, context)
    plugin = SimpleNamespace(
        context=context,
        config={
            "alerts_enabled": True,
            "alerts_admin": "12345678",
            "alerts_bot": "demo",
            "alerts_recovery": True,
        },
        ledger=ledger,
        recorder=SimpleNamespace(storage=SimpleNamespace(base_dir=folder)),
    )
    monitor = Monitor(plugin)
    await monitor.poll()
    with plugin_scope("demo/summary"):
        for _ in range(6):
            try:
                async with call("sample-model"):
                    raise ValueError("private_example")
            except ValueError as exc:
                assert str(exc) == "private_example"
        await ledger.writer.flush()
        await monitor.poll()
        assert len(sent) == 1 and sent[0][0] == "demo:FriendMessage:12345678"
        assert "6 次报错" in sent[0][1] and "demo/summary" in sent[0][1]
        assert "private_example" not in sent[0][1]
        await monitor.stop()
        monitor = Monitor(plugin)
        for _ in range(3):
            async with call("sample-model"):
                pass
        await ledger.writer.flush()
        await monitor.poll()
        assert len(sent) == 1
        await monitor.poll(time.time() + 301)
        assert len(sent) == 2 and "已恢复" in sent[1][1]
    simulated = await monitor.preview("24h")
    assert simulated["total"] == 614 and simulated["errors"] == 7 and simulated["aborted"] == 1
    assert simulated["presets"]["balanced"]["reports"] == 1
    assert len(sent) == 2
    await monitor.stop()
    await check_group(plugin, call, plugin_scope)
    print(
        "REAL_HOST_ALERTS",
        simulated["total"],
        "requests, one error and one recovery to fake adapter",
    )


async def check_group(plugin, call, plugin_scope):
    """运行真实的 QQ 会话分派和消息转换。协议端和指标上报全部替换为本地模拟。"""
    from astrbot.core.platform.platform import Platform
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )
    from astrbot_plugin_llm_trace.notifications import Monitor

    adapter = object.__new__(AiocqhttpAdapter)
    adapter.meta = lambda: SimpleNamespace(id="test-qq", name="aiocqhttp")
    adapter.bot = SimpleNamespace(send_group_msg=AsyncMock(), send_private_msg=AsyncMock())
    plugin.context.platform_manager.platform_insts = [adapter]
    plugin.config.update(alerts_channel="group", alerts_group="987654321")
    monitor = Monitor(plugin)
    with (
        patch.object(Platform, "send_by_session", new_callable=AsyncMock),
        plugin_scope("demo/group"),
    ):
        await monitor.poll()
        for _ in range(6):
            try:
                async with call("group-model"):
                    raise ValueError("synthetic_failure")
            except ValueError as exc:
                assert str(exc) == "synthetic_failure"
        await plugin.ledger.writer.flush()
        await monitor.poll()
        adapter.bot.send_group_msg.assert_awaited_once()
        for _ in range(3):
            async with call("group-model"):
                pass
        await plugin.ledger.writer.flush()
        await monitor.poll(time.time() + 301)
        assert await monitor.test() == "accepted"
        assert adapter.bot.send_group_msg.await_count == 3
        for args, marker in zip(
            adapter.bot.send_group_msg.await_args_list,
            ("集中报错", "已恢复", "手动测试"),
            strict=True,
        ):
            assert args.kwargs["group_id"] == 987654321
            assert all(part["type"] == "text" for part in args.kwargs["message"])
            assert marker in str(args.kwargs["message"])
            assert "synthetic_failure" not in str(args.kwargs["message"])
        adapter.bot.send_private_msg.assert_not_awaited()
        assert "987654321" not in str(await monitor.summary())
        assert (await monitor.preview("24h"))["total"] == 623
        print(
            "REAL_HOST_ONEBOT_GROUP",
            "623 requests, error/recovery/test routed to fake group only",
        )
    await monitor.stop()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp).resolve()
        os.environ["ASTRBOT_ROOT"] = str(folder)
        asyncio.run(check(folder))
