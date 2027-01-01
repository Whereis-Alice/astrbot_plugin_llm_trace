"""折叠配置和逐次计价的端到端回归。只使用本地模拟账本。"""

import asyncio
import json
import os
import sqlite3
import tempfile
from decimal import Decimal
from pathlib import Path

from dashboard_smoke import BRIDGE, INDEX, Bridge
from playwright.async_api import async_playwright, expect


async def check(browser, tmp, width, shots):
    bridge = Bridge(tmp)
    cfg = bridge.plugin.config
    old_table = ' { "deepseek-chat": {"input":2, "output":6, "cached":0.5} }\n'
    cfg.update(price_table=old_table, alerts_admin="00123", exclude_sessions="a\r\nb")
    # 无用量、错误、中断以及不同服务商。让导出分为两页。
    db = sqlite3.connect(bridge.plugin.ledger.path)
    db.execute("UPDATE chat_request_stats SET token_output=NULL WHERE id=1")
    db.execute("UPDATE chat_request_stats SET provider_id='primary/endpoint:demo'")
    db.execute("""INSERT INTO chat_request_stats SELECT id+126,created_at,'other',
        provider_model,umo,conversation_id,plugin_id,status,token_input_other,token_input_cached,
        token_output,duration,time_to_first_token FROM chat_request_stats""")
    db.commit()
    completed = db.execute("""SELECT COUNT(*) FROM chat_request_stats
        WHERE provider_model='gemini-2.5-pro' AND provider_id='other' AND status='completed'""").fetchone()[
        0
    ]
    db.close()
    page = await browser.new_page(
        viewport={"width": width, "height": 900}, locale="zh-CN", accept_downloads=True
    )
    page.set_default_timeout(6000)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    stale_export = False

    async def request(method, path, params):
        data = await bridge.request(method, path, params)
        if stale_export and path == "requests" and params.get("rows_only") and params["page"] == 2:
            data["pricing_revision"] = "other"
        return data

    await page.expose_function("traceApi", request)
    await page.add_init_script(BRIDGE)

    async def switch(view):
        if width <= 740:
            await page.locator("#mobileNav select").select_option(view)
        else:
            await page.locator('[data-view="' + view + '"]').click()
        await expect(page.locator("#content")).to_have_attribute("aria-busy", "false")

    async def snap(label):
        if shots:
            await page.screenshot(path=str(shots / f"{label}-{width}.png"), animations="disabled")
        dims = await page.evaluate("""() => [document.documentElement.scrollWidth, innerWidth,
            [...document.querySelectorAll(".rate-row,.rate-fields,.price-strip,.section-toggle,.measures button")]
              .filter(x => x.clientWidth && x.scrollWidth > x.clientWidth + 2)
              .map(x => [x.className, x.scrollWidth, x.clientWidth])]""")
        assert dims[0] <= dims[1] + 1 and not dims[2], (label, dims)
        assert not errors, errors

    def button(s):
        return page.get_by_role("button", name=s, exact=True)

    async def save():
        await button("保存设置").click()
        await expect(page.locator(".save-note")).to_have_text("设置已同步")

    try:
        await page.goto(INDEX.as_uri())
        await expect(page.locator(".record")).to_have_count(20)
        await switch("settings")
        await expect(button("模型计价与上下文")).to_have_attribute("aria-expanded", "false")
        await button("计价").click()
        await expect(button("模型计价与上下文")).to_have_attribute("aria-expanded", "true")
        await expect(page.locator("#knownModels option")).to_have_count(2)
        await expect(button("保存设置")).to_be_disabled()
        await button("添加模型").click()
        rules = page.locator(".rate-row")
        first = rules.first
        await first.locator("input").first.fill("gemini-2.5-pro")
        await first.locator("input[type=number]").fill("0.02")
        await expect(first).to_contain_text("126 次请求")
        await button("添加模型").click()
        second = rules.nth(1)
        await second.locator("input").first.fill("gemini-2.5-pro")
        await second.locator("input[type=number]").fill("0.03")
        await button("保存设置").click()
        await expect(first).to_contain_text("只能设置一次")
        assert "per_call_prices" not in cfg
        await second.locator("input").nth(1).fill("primary")
        await expect(second).to_contain_text("使用完整 ID · primary/endpoint:demo")
        await snap("suggest")
        await second.locator(".rate-suggestion").click()
        await expect(second.locator("input").nth(1)).to_have_value("primary/endpoint:demo")
        assert "per_call_prices" not in cfg
        await second.locator("select").select_option("all")
        await expect(first).to_contain_text(f"63 次请求，按 {completed} 次计价")
        await expect(second).to_contain_text("63 次请求，按 63 次计价，约 CNY 1.89")
        await button("计价").click()
        await snap("pricing")
        await save()
        assert len(cfg["per_call_prices"]) == 2
        assert cfg["per_call_prices"][0]["price"] == 0.02
        assert cfg["per_call_prices"][1]["charge"] == "all"
        assert cfg["price_table"] == old_table and cfg["exclude_sessions"] == "a\r\nb"
        assert cfg["alerts_admin"] == "00123"
        await first.get_by_role("button", name="移除按次规则").click()
        await expect(rules).to_have_count(1)
        await button("放弃更改").click()
        await expect(rules).to_have_count(2)
        await button("清理").click()
        await page.locator("[name=retention_days]").fill("9")
        await save()
        assert cfg["retention_days"] == 9 and len(cfg["per_call_prices"]) == 2
        await switch("models")
        await expect(page.locator(".stat-total")).to_contain_text("252")
        total = Decimal("0.02") * completed + Decimal("1.89") + Decimal("0.00555") * 126
        await expect(page.locator(".price-total")).to_contain_text(str(total.normalize()))
        await button("费用").click()
        await expect(page.locator("table")).to_contain_text("按次小计")
        await snap("overview")
        await button("逐次明细").click()
        await button("费用").click()
        await expect(page.locator("tbody")).to_contain_text("按次")
        await snap("requests")
        stale_export = True
        await button("导出逐次明细").click()
        await expect(page.locator("#notices")).to_contain_text("价格设置已变化")
        stale_export = False
        async with page.expect_download() as event:
            await button("导出逐次明细").click()
        path = await (await event.value).path()
        records = [
            json.loads(line, parse_float=Decimal)
            for line in path.read_text(encoding="utf-8").splitlines()
        ]
        assert len(records) == len({r["id"] for r in records}) == 252
        assert sum(row["cost"] for row in records) == total
        assert all(r["currency"] == "CNY" and "umo" not in r for r in records)
        assert sum(r["pricing_mode"] == "per_call" for r in records) == 126
        await page.locator("tbody tr").first.locator("button").first.click()
        await expect(page.locator("#prompt")).to_contain_text("每次单价")
        await button("设置按次价").click()
        await expect(rules).to_have_count(3)
        await expect(rules.last.locator("input").nth(1)).to_have_value("other")
        await rules.last.locator("input[type=number]").fill("0")
        await save()
        assert cfg["per_call_prices"][-1]["price"] == 0
        await first.locator("input[type=number]").fill("0.04")
        cfg["currency"] = "EUR"
        await button("保存设置").click()
        await expect(page.locator("#notices")).to_contain_text("价格设置已在别处更改")
        assert cfg["per_call_prices"][0]["price"] == 0.02
        await expect(page.locator(".save-note")).to_have_text("1 项待保存")
        assert not errors, errors
        print("PRICING_OK", width, "计价试算、重复校验、保留设置、252 条导出对账、改价冲突保护")
    except BaseException:
        print("browser errors", errors, await page.locator(".notice").all_text_contents())
        if shots:
            await page.screenshot(path=str(shots / f"error-{width}.png"))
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
            for width in [1440, 390, 768, 320, 1024]:
                with tempfile.TemporaryDirectory() as tmp:
                    await check(browser, tmp, width, shots)
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(run())
