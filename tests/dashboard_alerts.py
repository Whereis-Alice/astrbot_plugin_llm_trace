"""模型报错页验收。沿用本项目的模拟宿主，所有通知只写入列表。"""

import asyncio
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace as NS

# 先加载模拟宿主，把插件所在目录加入 Python 搜索路径。
from dashboard_smoke import BRIDGE, INDEX, Bridge
from playwright.async_api import async_playwright, expect


def insert(path, when, status, count, model="example-chat", plugin="demo/astrbot_plugin_demo"):
    from astrbot_plugin_llm_trace.ledger import utc

    db = sqlite3.connect(path)
    try:
        db.executemany(
            """INSERT INTO chat_request_stats(created_at,duration,provider_id,provider_model,plugin_id,status)
            VALUES (?, 0.1, ?, ?, ?, ?)""",
            [(utc(when + i * 0.1), "示例服务商", model, plugin, status) for i in range(count)],
        )
        db.commit()
    finally:
        db.close()


async def check(browser, width, height, folder, shots):
    bridge = Bridge(str(folder))
    m = bridge.plugin.monitor
    m._schedule = lambda: None
    path = m.source
    now = time.time()
    insert(path, now - 800, "error", 10)
    insert(path, now - 797, "error", 2, plugin="demo/sample")
    insert(path, now - 780, "completed", 3)
    insert(path, now - 430, "error", 6, "writer")
    insert(path, now - 110, "error", 3, "short")
    insert(path, now - 70, "error", 6, "long-model-" * 12, "demo/" + "sample_" * 18)
    bridge.plugin.context.get_config = lambda: {"admins_id": ["123456789"]}
    bridge.plugin.context.platform_manager = NS(
        platform_insts=[NS(meta=lambda: NS(id="demo", name="aiocqhttp"))]
    )
    sends = []

    async def fake(cfg, text):
        from astrbot_plugin_llm_trace.notifications import target

        address = target(bridge.plugin.context, cfg)
        assert address in {"demo:FriendMessage:123456789", "demo:GroupMessage:987654321"}
        sends.append((address, text))
        return "accepted"

    m._send = fake
    page = await browser.new_page(viewport={"width": width, "height": height}, locale="zh-CN")
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.set_default_timeout(5000)
    await page.expose_function("traceApi", bridge.request)
    await page.add_init_script(BRIDGE)

    async def click(text):
        await page.get_by_role("button", name=text, exact=True).click()

    async def visit():
        if width <= 740:
            await page.locator("#mobileNav select").select_option("issues")
        else:
            await page.locator('[data-view="issues"]').click()

    async def snap(key):
        if shots:
            await page.screenshot(
                path=str(shots / f"{key}-{width}.png"),
                full_page=True,
                animations="disabled",
            )
        assert not errors, errors
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), key
        assert not await page.evaluate("""() => [...document.querySelectorAll(
            '#prompt[open], #prompt[open] .modal-body, #prompt[open] .alert-recipient'
        )].some(x => x.scrollWidth > x.clientWidth + 1)"""), key

    async def has(text):
        await expect(page.locator("#content")).to_contain_text(text)

    async def modal_closed():
        await expect(page.locator("#prompt")).not_to_be_visible()

    try:
        await page.goto(INDEX.as_uri())
        await expect(page.locator(".record")).to_have_count(20)
        await visit()
        await click("模型报错")
        await has("尚未开启")
        await expect(page.locator(".alert-stat b").nth(1)).to_have_text("45")
        await expect(page.locator(".alert-recent-row")).to_have_count(5)
        await snap("live-off")
        bridge.plugin.config["alerts_enabled"] = True
        await page.locator("#refreshNow").click()
        await has("待配置")
        await click("设置 QQ 通知群")
        await expect(page.locator('[name="alerts_group"]')).to_be_visible()
        await expect(page.locator('[name="alerts_admin"]')).to_have_count(0)
        await expect(page.locator('[name="alerts_enabled"]')).to_be_checked()
        await click("取消")
        assert not sends and m.cfg["alerts_channel"] == "private"
        bridge.plugin.config["alerts_enabled"] = False
        await click("查看全部报错")
        await has("逐次明细")
        assert await page.evaluate("Trace.S.native.total") == 45
        await visit()
        await page.locator(".alert-recent-row").filter(has_text="example-chat").click()
        await has("逐次明细")
        assert await page.evaluate("Trace.S.native.total") == 12
        await visit()
        await click("试算通知次数")
        await expect(page.locator(".alert-amount b")).to_have_text("3")
        await snap("preview")
        await click("敏感")
        await expect(page.locator(".alert-amount b")).to_have_text("4")
        await click("安静")
        await expect(page.locator(".alert-amount b")).to_have_text("1")
        await page.locator('[name="simulate_recovery"]').check()
        await expect(page.locator(".alert-amount b")).to_have_text("2")
        await expect(page.locator(".alert-letter.recovered")).to_have_count(1)
        await snap("recovery")
        await click("均衡 · 推荐")
        await page.get_by_label("事件排序").select_option("largest")
        await expect(page.locator(".alert-inspector")).to_contain_text("共 12 次")
        await page.get_by_label("筛选报错事件").fill("no-such")
        await has("没有符合条件")
        await click("全部重置")
        await page.locator(".alert-event").first.click()
        await click("查看同期报错请求")
        await has("逐次明细")
        assert await page.evaluate("Trace.S.native.total") == 12
        assert not sends and not m.cfg["alerts_enabled"]
        await visit()
        await click("用这组规则设置通知")
        await page.locator('[name="alerts_enabled"]').check()
        await expect(page.locator('[name="alerts_bot"]')).to_have_count(0)
        await expect(page.locator(".alert-auto")).to_contain_text("demo")
        account = page.locator('[name="alerts_admin"]')
        await account.fill("123456700")
        await click("保存通知设置")
        await expect(page.locator("#prompt .notice")).to_contain_text("不在")
        warning = page.locator('#prompt [role="alert"]')
        actions = page.locator("#prompt .modal-actions")
        assert await warning.is_visible()
        box = await warning.bounding_box()
        buttons = await actions.bounding_box()
        assert (
            box["y"] + box["height"] <= buttons["y"] and buttons["y"] + buttons["height"] <= height
        )
        await snap("validation")
        await account.fill("123456789")
        await expect(warning).to_have_count(0)
        await click("保存通知设置")
        await modal_closed()
        await expect(account).to_have_count(0)
        await click("模型报错")
        await has("测试私信")
        await click("通知设置")
        await expect(account).to_have_value("")
        await snap("config")
        await click("取消")
        await click("测试私信")
        await click("取消")
        assert not sends
        await click("测试私信")
        await click("确认发送")
        await modal_closed()
        assert len(sends) == 1
        await click("临时静默")
        await click("开始静默")
        await modal_closed()
        await has("静默中")
        await click("解除静默")
        await has("临时静默")
        await expect(page.locator("#notices .notice:not(.bad)")).to_have_count(1)
        after = time.time()
        insert(path, after, "error", 12)
        await m.poll(after + 2)
        assert len(sends) == 2
        await page.locator("#refreshNow").click()
        await has("已交给平台")
        await snap("live-on")
        await click("查看通知历史")
        await has("测试通知")
        await snap("history")
        await page.locator("button.alert-delivery").first.click()
        await has("共 12 次")
        await click("对话异常")
        await has("需要关注")
        await click("模型报错")
        await click("通知设置")
        await account.fill("123456700")
        await page.keyboard.press("Escape")
        await modal_closed()
        await expect(account).to_have_count(0)
        await click("通知设置")
        await expect(account).to_have_value("")
        await account.focus()
        await page.evaluate("""async () => {
            Object.defineProperty(navigator, "clipboard", {value: undefined, configurable: true});
            document.execCommand = () => {throw new Error("copy unavailable")};
            await Trace.copy("example");
        }""")
        await expect(page.locator("#prompt .notice")).to_contain_text("手动选择")
        await expect(account).to_be_focused()
        await expect(page.locator(".clipboard")).to_have_count(0)
        await page.locator('#prompt [aria-label="关闭提示"]').click()
        await expect(page.locator("#prompt .notice")).to_have_count(0)
        await page.locator('#prompt [aria-label="关闭"]').click()
        await modal_closed()
        await click("测试私信")
        await m.mute(30)
        await click("确认发送")
        await expect(page.locator("#prompt .notice")).to_contain_text("刷新")
        assert len(sends) == 2
        await click("取消")
        await modal_closed()
        await m.mute(0)
        await page.locator("#refreshNow").click()
        await has("测试私信")
        await click("通知设置")
        await click("QQ 群聊")
        group = page.locator('[name="alerts_group"]')
        await expect(account).to_have_count(0)
        await expect(group).to_have_value("")
        await expect(group).to_have_attribute("inputmode", "numeric")
        await expect(page.locator(".alert-auto")).to_contain_text("demo")
        await group.fill("1234_5678")
        await click("保存通知设置")
        await expect(page.locator("#prompt .notice")).to_contain_text("纯数字")
        await group.fill("987654321")
        await click("管理员私聊")
        await expect(account).to_have_value("")
        await expect(account).to_have_attribute("placeholder", "已保存 ***789，留空沿用")
        await click("QQ 群聊")
        await expect(group).to_have_value("987654321")
        await snap("group")
        await click("取消")
        assert m.cfg["alerts_channel"] == "private" and not m.cfg["alerts_group"]
        await click("通知设置")
        await click("QQ 群聊")
        await expect(group).to_have_value("")
        await group.fill("987654321")
        await click("保存通知设置")
        await modal_closed()
        await has("测试群通知")
        await has("QQ 群聊 · ***321")
        assert m.cfg["alerts_admin"] == "123456789" and m.cfg["alerts_group"] == "987654321"
        assert len(sends) == 2 and "987654321" not in await page.locator("body").inner_text()
        await click("测试群通知")
        await expect(page.locator("#prompt")).to_contain_text("QQ 群 ***321")
        await snap("group-confirm")
        await click("取消")
        assert len(sends) == 2
        insert(path, after + 5, "error", 8, "group-model")
        await m.poll(after + 7)
        assert len(sends) == 3 and sends[-1][0] == "demo:GroupMessage:987654321"
        await click("查看通知历史")
        await has("QQ 群聊 · ***321")
        await has("管理员私聊 · ***789")
        await snap("group-history")
        await click("模型报错")
        await click("通知设置")
        await expect(group).to_have_value("")
        await expect(group).to_have_attribute("placeholder", "已保存 ***321，留空沿用")
        await click("移除已存群号")
        await click("保存通知设置")
        await modal_closed()
        await has("已关闭")
        assert m.cfg["alerts_admin"] == "123456789" and not m.cfg["alerts_group"]
        assert not m.cfg["alerts_enabled"]
        bridge.plugin.context.platform_manager.platform_insts.extend([
            NS(meta=lambda: NS(id="another", name="aiocqhttp")),
            NS(meta=lambda: NS(id="only-dm", name="telegram")),
        ])
        await page.locator("#refreshNow").click()
        await expect(page.locator("#content")).to_have_attribute("aria-busy", "false")
        await click("通知设置")
        picker = page.locator('[name="alerts_group_bot"]')
        await expect(picker).to_have_value("")
        await expect(picker.locator("option")).to_have_count(3)
        await page.locator('[name="alerts_enabled"]').check()
        await group.fill("987654321")
        await click("保存通知设置")
        await expect(page.locator("#prompt .notice")).to_contain_text("选择")
        await picker.select_option("another")
        await expect(group).to_have_value("")
        await group.fill("987654321")
        await click("保存通知设置")
        await modal_closed()
        await has("another · QQ 群聊 · ***321")
        assert m.cfg["alerts_group_bot"] == "another" and m.cfg["alerts_bot"] == "demo"
        assert len(sends) == 3
        assert not errors, errors
        print(width, "OK · 试算 / 钻取 / 私聊与群聊 / 单机与多机 / 手动测试 / 静默 / 实时通知 / 历史")
    except Exception:
        await snap("error")
        print("notices", await page.locator(".notice").all_text_contents(), errors)
        raise
    finally:
        await page.close()
        await bridge.plugin.terminate()


async def run():
    shots = Path(os.environ["TRACE_SHOTS"]) if os.getenv("TRACE_SHOTS") else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            for width, height in [
                (1440, 960),
                (390, 844),
                (768, 1024),
                (320, 750),
                (1024, 768),
            ]:
                with tempfile.TemporaryDirectory() as folder:
                    await check(browser, width, height, Path(folder), shots)
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(run())
