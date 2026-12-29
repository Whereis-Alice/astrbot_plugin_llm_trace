"""独立浏览器测试。故障、延迟、并发、快照和键盘操作均使用合成数据。"""

import asyncio
import json
import os
import tempfile
from pathlib import Path

from playwright.async_api import async_playwright, expect
from dashboard_smoke import Bridge, BRIDGE, INDEX


async def check(browser, folder, shots):
    api = Bridge(folder)
    page = await browser.new_page(
        viewport={"width": 1380, "height": 880}, locale="zh-CN", accept_downloads=True
    )
    page.set_default_timeout(6000)
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    fail = {"records"}
    hold = asyncio.Event()
    entered = asyncio.Event()
    sent = asyncio.Event()
    slow = None
    unavailable = False
    large = False

    async def controlled(method, path, params):
        nonlocal slow
        if path in fail:
            fail.remove(path)
            return {"status": "error", "message": "测试连接暂时不可用"}
        if path == "requests" and unavailable:
            return {"available": False, "reason": "未接入原生账本"}
        if path == "requests" and slow and not params.get("rows_only"):
            slow = False
            entered.set()
            await hold.wait()
            sent.set()
        result = await api.request(method, path, params)
        if large and path == "requests" and "totals" in result:
            # 布局压力样本，不用于精度断言。
            result["totals"].update(
                calls=1082346, error=56752, aborted=14323, completed=1011271, plugin_calls=987654
            )
            result["models"][0]["name"] = "model/" + "exceptionally_long_name_" * 10
            result["callers"][0]["name"] = "developer/" + "plugin_identifier_" * 12
        return result

    await page.expose_function("traceApi", controlled)
    await page.add_init_script(BRIDGE)

    def click(label):
        return page.get_by_role("button", name=label, exact=True).click()

    async def settled():
        await expect(page.locator("#content")).to_have_attribute("aria-busy", "false")
        assert not errors, errors

    async def shot(name):
        if shots:
            await page.screenshot(path=str(shots / (name + ".png")), animations="disabled")

    try:
        await page.goto(INDEX.as_uri())
        await expect(page.locator(".load-failure")).to_contain_text("暂时无法读取调用记录")
        await page.locator(".load-details summary").click()
        await expect(page.locator(".load-details p")).to_contain_text("Bridge error")
        await shot("17-first-error")
        await click("重试")
        await expect(page.locator(".record")).to_have_count(20)
        fail.add("records")
        await page.locator("#refreshNow").click()
        await expect(page.locator("#refreshState")).to_contain_text("仍显示上次")
        await expect(page.locator(".record")).to_have_count(20)
        await shot("18-refresh")
        await click("重试")
        await expect(page.locator("#refreshState")).to_be_empty()
        fail.add("requests")
        await click("模型分析")
        await expect(page.locator(".load-failure")).to_contain_text("暂时无法读取模型分析")
        unavailable = True
        await click("重试")
        await expect(page.locator("#content")).to_contain_text("未接入原生账本")
        unavailable = False
        await click("重试")
        await expect(page.locator(".stat-total")).to_contain_text("126")
        await page.locator("[data-ledger-tab=models]").focus()
        await page.keyboard.press("ArrowRight")
        await expect(page.locator("[data-ledger-tab=callers]")).to_be_focused()
        await expect(page.locator("[data-ledger-tab=models]")).to_have_attribute(
            "aria-pressed", "true"
        )
        await page.keyboard.press("Enter")
        await expect(page.locator("[data-ledger-tab=callers]")).to_have_attribute(
            "aria-pressed", "true"
        )
        await click("全部指标")
        await expect(page.locator(".scroll-help")).to_be_visible()
        await click("查看右侧指标")
        await page.wait_for_function('document.querySelector(".table-scroll").scrollLeft>0')
        await page.set_viewport_size({"width": 390, "height": 844})
        await expect(page.locator(".scroll-help")).not_to_be_visible()
        await expect(page.locator("thead button").first).to_have_attribute("tabindex", "-1")
        await page.set_viewport_size({"width": 1380, "height": 880})
        await expect(page.locator("thead button").first).to_have_attribute("tabindex", "0")
        await click("概况")
        await click("逐次明细")
        await page.locator(".page-input").fill("3")
        await page.locator(".page-input").press("Enter")
        await expect(page.locator(".page-position")).to_contain_text("3 / 5")
        await page.get_by_label("每页请求数").select_option("50")
        await expect(page.locator(".page-position")).to_contain_text("1 / 3")
        slow = True
        await page.get_by_label("请求结束状态").select_option("error")
        await asyncio.wait_for(entered.wait(), timeout=4)
        async with page.expect_download() as event:
            await click("导出逐次明细")
        output = await (await event.value).path()
        rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
        assert sorted(row["id"] for row in rows) == list(range(1, 127))
        await click("总览")
        await expect(page.locator("#content")).to_contain_text("对话与追踪")
        hold.set()
        await asyncio.wait_for(sent.wait(), timeout=4)
        await click("模型分析")
        await settled()
        await expect(page.locator(".stat-total")).to_contain_text("18")
        await click("重置条件")
        await settled()
        await expect(page.locator(".stat-total")).to_contain_text("126")
        large = True
        await page.locator("#refreshNow").click()
        await expect(page.locator(".stat-total")).to_contain_text("1,082,346")
        await click("按发起插件")
        for w in [1581, 1280, 1024, 768, 480, 390, 320]:
            await page.set_viewport_size({"width": w, "height": 800})
            dims = await page.evaluate("""()=>({
                width:document.documentElement.scrollWidth,
                bad:[...document.querySelectorAll('.native-cards .kpi,.stat-link,.table-scroll .owner,.kpi strong,.stat-link strong')].filter(el=>el.clientWidth && (el.clientWidth+2<el.scrollWidth||el.clientHeight+2<el.scrollHeight)).map(el=>[el.className,el.scrollWidth,el.clientWidth])
            })""")
            if w in (320, 1280):
                await shot("19-large-" + str(w))
            assert dims["width"] <= w and not dims["bad"], (w, dims)
        assert not errors, errors
        print(
            "RECOVERY_OK · 重试、刷新保留、未接入、方向键、跨断点、翻页、慢查询导出、快速切换、大数与长名称"
        )
    except BaseException:
        await shot("recovery-error")
        print("ERRORS", errors, await page.locator(".notice").all_text_contents())
        raise
    finally:
        hold.set()
        await page.close()
        await api.plugin.terminate()


async def run():
    shots = Path(os.environ["TRACE_SHOTS"]) if os.getenv("TRACE_SHOTS") else None
    if shots:
        await asyncio.to_thread(shots.mkdir, parents=True, exist_ok=True)
    async with async_playwright() as p:
        b = await p.chromium.launch(headless=True)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                await check(b, tmp, shots)
        finally:
            await b.close()


if __name__ == "__main__":
    asyncio.run(run())
