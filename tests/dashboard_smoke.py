"""独立浏览器验收。仅使用本地插件、临时 SQLite 和合成请求，不访问真实会话。"""

import asyncio
import json
import logging
import sqlite3
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from playwright.async_api import expect, async_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
from test_hooks import main

NAMES = [
    "alice_image_assistant",
    "anamnesis",
    "animetrace_llm",
    "astrbot_plugin_context",
    "astrbot_plugin_calendar",
    "astrbot_plugin_chat_memory",
    "astrbot_plugin_knowledge",
    "astrbot_plugin_mood",
    "astrbot_plugin_persona",
    "astrbot_plugin_weather",
    "astrbot_plugin_web_search",
    "astrbot_plugin_world_book",
]
TOOLSET = [
    {
        "name": f"lookup_{i}",
        "description": f"检索参考资料 {i}，返回指定日期的天气和风力信息。",
        "parameters": {
            "type": "object",
            "properties": {"城市": {"type": "string", "description": f"参数说明{i}"}},
        },
        "owner": NAMES[i % 12],
    }
    for i in range(270)
]
PROMPT = "🐱请帮我整理周末徒步路线，标出沿途补给点和预计步行时间。"
LONG = "请保留所有请求上下文。" + ("海拔、天气和路线详情。\n" * 8500) + "长文终点🌲"
NOW = time.time()
INDEX = ROOT / "pages" / "records" / "index.html"
BRIDGE = """
window.AstrBotPluginView={
  ready:async()=>({isDark:window.innerWidth>600}),
  apiGet:async(path,q={})=>{const v=await window.traceApi("GET",path,q);if(v?.status==="error")throw Error("Bridge error");return v?.data??v;},
  apiPost:(path,q={})=>window.traceApi("POST",path,q)
};"""


def rec(i):
    names = NAMES if i == 0 else NAMES[i % 9 : i % 9 + 2]
    if i == 2:
        names = names + ["astrbot_plugin_" + "long_plugin_name_" * 9]
    query = [
        PROMPT,
        "明天早上的天气适合跑步吗？",
        "上次记录的阅读计划还剩哪些章节？",
        "整理今天的讨论，生成一个简短摘要。",
    ][i % 4]
    changes = [
        {
            "plugin": n,
            "op": "修改系统提示",
            "fragment": "补充路线与天气信息 · " + n,
            "before": "原始片段",
            "elapsed_ms": k * 10,
        }
        for k, n in enumerate(names)
    ]
    status = ["completed", "responded", "timeout", "error"][i % 4]
    tools = i % 3 == 0
    out = {
        "text": [
            "全程约 11.8 公里，预计 4 小时 20 分钟。经过两处补给点，建议在山脚和观景台各休息一次。",
            "明早多云，适合晨跑。",
            "",
            "模型异常",
        ][i % 4],
        "usage": {"prompt_tokens": 16384, "completion_tokens": 1000, "input_cached": 8192},
        "reasoning": "合成的思考摘要",
        "role": "assistant",
        "captured_before_decorate": True,
    }
    return {
        "id": "test" + str(i),
        "event_id": str(1000 + i),
        "ts": NOW - 45 - i * 3601,
        "duration_ms": [18243, 3618, 600234, 12659][i % 4],
        "session": {
            "umo": "demo:GroupMessage:100" + str(i % 2),
            "sender_name": ["林深", "小北", "书友会", "周末徒步群"][i % 4],
            "platform": "AstrBot",
        },
        "provider": {"id": "demo", "model": ["gemini-2.5-pro", "deepseek-chat", "gpt-4.1"][i % 3]},
        "meta": {"capture_profile": "full", "attribution_mode": "trace", "schema": 2},
        "status": status,
        "agent": {
            "reason": "completed" if i == 0 else None,
            "steps": 2,
            "first_token_ms": 918,
            "current_context_tokens": 17384,
        },
        "input": {
            "system_prompt": {"text": LONG if i == 0 else "系统提示", "before": "旧系统提示"},
            "prompt": query,
            "prompt_before": "🐱我想去徒步",
            "prompt_annotations": [{"start": 1, "end": 4, "plugin": names[0]}] if i == 0 else [],
            "plugin_changes": changes,
            "available_tools": TOOLSET if i == 0 else TOOLSET[:3],
            "messages": [
                {"role": "user", "content": "第一条历史消息 <script>window.unsafe=1</script>"}
            ],
            "extra_parts": [{"source": names[-1], "text": "附加内容"}],
        },
        "agent_messages": [{"role": "assistant", "content": "示例上下文"}],
        "output": out if status != "timeout" else None,
        "note": "输出超时未关联" if status == "timeout" else "",
        "stages": {
            "after_response": {"text": "处理后回复"},
            "before_decorate": {"text": "装饰前"},
            "decorated": {"text": "装饰后"},
            "sent": [{"text": "发送通知样例", "elapsed_ms": 18342}],
        }
        if i == 0
        else {},
        "timeline": [
            {"label": label, "elapsed_ms": k * 3200}
            for k, label in enumerate(
                [
                    "请求基线",
                    "请求就绪",
                    "Agent 开始运行",
                    "开始 · lookup_0",
                    "返回 · lookup_0",
                    "Agent 结束",
                    "框架发送通知",
                ]
            )
        ],
        "tool_turns": [
            {
                "id": "demo1",
                "tool": "lookup_0",
                "args": {"城市": "杭州"},
                "result": "天气晴朗",
                "duration_ms": 432,
                "elapsed_ms": 501,
            }
        ]
        if tools
        else [],
    }


class Bridge:
    def __init__(self, folder):
        self.plugin = main.LlmTracePlugin(
            SimpleNamespace(),
            {
                "storage_dir": folder,
                "enable_webapi": False,
                "max_record_size_kb": 200,
                "retention_days": 7,
                "auto_cleanup_enabled": False,
            },
        )
        self.plugin.logger = logging.getLogger("ui")
        self.plugin.recorder.storage.write_many([(rec(i), False) for i in range(25)])
        self.plugin.recorder.storage.mark("test1", True, "用于复查")
        from astrbot_plugin_llm_trace.ledger import RequestLedger, utc

        path = Path(folder) / "native.db"
        con = sqlite3.connect(path)
        con.execute(
            """CREATE TABLE chat_request_stats(id INTEGER PRIMARY KEY, created_at TEXT, provider_id TEXT, provider_model TEXT, umo TEXT, conversation_id TEXT, plugin_id TEXT, status TEXT, token_input_other INTEGER, token_input_cached INTEGER, token_output INTEGER, duration REAL, time_to_first_token REAL)"""
        )
        con.executemany(
            "INSERT INTO chat_request_stats VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    i,
                    utc(NOW - i * 500),
                    "primary",
                    "gemini-2.5-pro" if i % 2 else "deepseek-chat",
                    "demo:GroupMessage:1000",
                    None,
                    "Example Team/" + NAMES[i % 12] if i % 4 else None,
                    "aborted" if i % 19 == 0 else "error" if i % 7 == 0 else "completed",
                    2500,
                    320,
                    65,
                    0.72,
                    0.24,
                )
                for i in range(1, 127)
            ],
        )
        con.commit()
        con.close()
        self.plugin.ledger = RequestLedger(self.plugin.config, path=path)
        self.routes = {}
        self.plugin.context.register_web_api = lambda path, fn, m, d: self.routes.update(
            {path.split("/", 2)[2]: fn}
        )
        from unittest.mock import patch

        web = SimpleNamespace(
            json_response=lambda d: d,
            error_response=lambda message, status_code: {"status": "error", "message": message},
        )
        with patch.dict(sys.modules, {"astrbot.api": SimpleNamespace(web=web)}):
            self.plugin._register_web_apis()
        self.lock = asyncio.Lock()

    async def request(self, method, path, body):
        async with self.lock:
            self.plugin._web.request = SimpleNamespace(
                method=method,
                query=body if method == "GET" else {},
                json=AsyncMock(return_value=body),
            )
            if path in self.routes:
                return await self.routes[path]()
            assert path.startswith("records/"), path
            return await self.plugin.api_record_detail(path.split("/")[-1])


async def run(browser, width, height, tmp, shots):
    bridge = Bridge(str(tmp))
    page = await browser.new_page(
        viewport={"width": width, "height": height}, locale="zh-CN", accept_downloads=True
    )
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.set_default_timeout(4200)
    await page.expose_function("traceApi", bridge.request)
    await page.add_init_script(BRIDGE)

    async def snap(label):
        if shots:
            await page.screenshot(path=str(shots / f"{label}-{width}.png"), animations="disabled")
        assert await page.evaluate("document.documentElement.scrollWidth<=window.innerWidth+1"), (
            label
        )
        assert not errors, errors

    async def switch(view):
        if width <= 740:
            await page.locator("#mobileNav select").select_option(view)
        else:
            await page.locator('[data-view="' + view + '"]').click()

    async def tab(k):
        await page.locator('[data-tab="' + k + '"]').click()
        await expect(page.locator(".detail-body:not([hidden]) h2").first).to_be_visible()

    try:
        await page.goto(INDEX.as_uri())
        await expect(page.locator(".record")).to_have_count(20)
        await snap("01-list")
        tags = page.locator("#row-test0 .owner")
        await expect(tags).to_have_count(12)
        assert sorted(await tags.all_text_contents()) == sorted(NAMES)
        assert await page.locator(".record .owner").evaluate_all(
            """els=>els.every(e=>e.clientWidth>=e.scrollWidth-1&&e.clientHeight>=e.scrollHeight-1&&e.getBoundingClientRect().right<=innerWidth&&getComputedStyle(e).overflow!=='hidden')"""
        )
        await tags.last.click()
        await expect(page.locator("#detail .owner.chosen")).to_have_text(sorted(NAMES)[-1])
        await snap("02-owner")
        await page.get_by_role("button", name="筛选该插件的记录").click()
        await expect(page.locator(".chip").first).to_contain_text(sorted(NAMES)[-1])
        await page.get_by_role("button", name="全部重置").click()
        await expect(page.locator(".record")).to_have_count(20)
        await page.locator(".row-check").first.check()
        assert await page.locator("#selectBar input").evaluate("el=>el.indeterminate")
        await page.locator("#selectBar input").check()
        await expect(page.locator("#selectBar")).to_contain_text("已选 20")
        await page.locator("#selectBar input").uncheck()
        await page.locator("#row-test0 .detail-link").click()
        await expect(page.locator("#detail .annotated mark")).to_have_text("请帮我")
        await expect(page.locator("#detail .owners .owner")).to_have_count(12)
        await snap("03-detail")
        await page.locator("#detail textarea").fill("重点跟进")
        await page.get_by_role("button", name="保存备注").click()
        await expect(page.locator("#detail .notice").last).to_contain_text("备注已保存")
        await page.get_by_role("button", name="收藏此记录").click()
        await expect(page.locator("#detail").get_by_role("button", name="取消收藏")).to_be_visible()
        await tab("system")
        await page.get_by_text("字 · 展开全文", exact=False).first.click()
        assert await page.locator("#detail .text").first.text_content() == LONG
        await page.locator(".find input").fill("长文终点")
        await expect(page.locator("mark.hit")).to_have_text("长文终点")
        await page.locator(".find input").fill("杭州")
        await expect(page.locator("mark.hit")).to_have_text("杭州")
        await page.get_by_role("button", name="下一处", exact=True).click()
        await page.get_by_role("button", name="退出搜索").click()
        for k in [
            "timeline",
            "prompt",
            "history",
            "extras",
            "agent",
            "output",
            "stages",
            "usage",
            "turns",
            "tools",
        ]:
            await tab(k)
            if k == "turns":
                await expect(page.locator(".detail-body:not([hidden])")).to_contain_text("432 ms")
        await expect(page.locator("#detail details")).to_have_count(270)
        await page.get_by_label("搜索工具清单").fill("参数说明269")
        await expect(page.locator("#detail details")).to_have_count(1)
        await page.locator("#detail details summary").click()
        await expect(page.locator("#detail")).to_contain_text("lookup_269")
        await snap("04-tools")
        await tab("json")
        await page.get_by_label("JSON 显示").select_option("raw")
        obj = json.loads(await page.locator(".text.raw").text_content())
        assert obj["input"]["system_prompt"]["text"] == LONG
        assert len(obj["input"]["available_tools"]) == 270
        assert obj["mark"]["pinned"] and obj["mark"]["note"] == "重点跟进"
        await tab("summary")
        await page.keyboard.press("Alt+ArrowRight")
        await expect(page.locator("#detail")).to_contain_text("test1")
        await page.keyboard.press("Alt+ArrowLeft")
        await expect(page.locator("#detail")).to_contain_text("test0")
        await page.keyboard.press("Escape")
        await expect(page.locator("#detail")).not_to_be_visible()
        await page.locator(".row-check").first.check()
        await page.get_by_role("button", name="导出", exact=True).click()
        async with page.expect_download() as download:
            await page.get_by_role("button", name="导出文件").click()
        file = await download.value
        exported = json.loads((await file.path()).read_text(encoding="utf-8"))
        assert exported["count"] == 1
        assert exported["items"][0]["input"]["system_prompt"]["text"] == LONG
        await page.get_by_role("button", name="取消选择").click()
        await page.locator("#row-test3 .detail-link").click()
        await expect(page.locator("#detail")).to_contain_text("模型错误")
        await page.keyboard.press("Escape")
        await page.locator("#row-test3 .row-check").check()
        await page.get_by_role("button", name="删除所选").click()
        await page.get_by_role("button", name="确认删除").click()
        await expect(page.locator("#row-test3")).to_have_count(0)
        await page.locator("#query").fill("阅读计划")
        await page.get_by_role("button", name="查询", exact=True).click()
        await expect(page.locator(".record")).to_have_count(6)
        await page.get_by_role("button", name="全部重置").click()
        await expect(page.locator(".record")).to_have_count(20)
        for i, v in enumerate(["overview", "plugins", "models", "tools", "issues", "settings"], 5):
            await switch(v)
            await expect(page.locator(".panel:visible").first).to_be_visible()
            await snap(f"{i:02}-{v}")
            if v == "models":
                await expect(page.locator(".kpi").first).to_contain_text("126")
                await page.get_by_role("button", name="按发起插件", exact=True).click()
                await expect(page.locator("table tbody tr")).to_have_count(10)
                await page.locator("table .owner").first.click()
                await expect(page.locator("#content")).to_contain_text("逐次请求")
                await page.get_by_role("button", name="重置条件").click()
                await expect(page.locator("table tbody tr")).to_have_count(30)
                await page.get_by_role("button", name="请求下一页").click()
                await expect(page.locator(".pager")).to_contain_text("2 / 5")
                await page.locator("table tbody tr").first.locator("button").first.click()
                await expect(page.locator("#prompt")).to_contain_text("原生请求统计")
                await page.keyboard.press("Escape")
                async with page.expect_download() as event:
                    await page.get_by_role("button", name="导出逐次明细").click()
                path = await (await event.value).path()
                rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
                assert len(rows) == 126 and len({r["id"] for r in rows}) == 126
                assert all("umo" not in r for r in rows)
                await page.get_by_role("button", name="对话用量").click()
                await expect(page.locator("#content")).to_contain_text("返回逐次统计")
                await page.get_by_role("button", name="返回逐次统计").click()
                await expect(page.locator("#content")).to_contain_text("分组对账通过")
                # 对话分析有独立数据源，过去会将 traces 留在原生分组，返回后整页报错。
                await page.get_by_role("button", name="对话用量", exact=True).click()
                await expect(page.locator("#content")).to_contain_text("返回逐次统计")
                await switch("overview")
                await expect(page.locator("#content")).to_contain_text("对话与追踪")
                await switch("models")
                await expect(page.locator("#content")).to_contain_text("分组对账通过")
                await expect(page.locator("#content")).not_to_contain_text("读取失败")
                await page.locator("#refreshNow").click()
                await expect(page.locator("#content")).to_contain_text("模型请求次数")
        await page.get_by_role("button", name="清理", exact=True).click()
        await expect(page.locator("[name=retention_days]")).to_have_value("7")
        await page.locator("[name=retention_days]").fill("21")
        await page.get_by_role("button", name="保存设置").click()
        await expect(page.locator("#notices")).to_contain_text("设置已保存")
        assert bridge.plugin.config["retention_days"] == 21
        assert not await page.evaluate("window.unsafe || false")
        assert not errors, errors
        print(
            width,
            "OK · 全部归属 / 200+ KiB / 270 工具 / 查找 / 收藏 / 导出 / 筛选 / 7 页 / 14 章节",
        )
    except Exception:
        if shots:
            await page.screenshot(path=str(shots / f"error-{width}.png"))
        print("browser errors", errors, await page.locator(".notice").all_text_contents())
        raise
    finally:
        await page.close()
        await bridge.plugin.terminate()


async def go():
    shots = Path(os.environ["TRACE_SHOTS"]) if os.getenv("TRACE_SHOTS") else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            for width, height in [(1440, 960), (390, 844), (768, 1024)]:
                with tempfile.TemporaryDirectory() as tmp:
                    await run(browser, width, height, Path(tmp), shots)
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(go())
