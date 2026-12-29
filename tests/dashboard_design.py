"""合成多日负载验证。使用临时数据库和本地插件，不向 AstrBot 或模型发送请求。"""

import asyncio
import os
import random
import sqlite3
import tempfile
from pathlib import Path
from playwright.async_api import async_playwright, expect
from dashboard_smoke import Bridge, BRIDGE, INDEX, NAMES, NOW, LONG

TYPES = [
    "gemini-2.5-pro",
    "deepseek-chat",
    "gpt-4.1",
    "qwen3-32b",
    "claude-sonnet-4",
    "qwen3-vl-plus",
    "gemini-2.5-flash",
    "deepseek-reasoner",
    "gpt-4.1-mini",
]
TOTAL = 6837


def sample(path):
    from astrbot_plugin_llm_trace.ledger import utc

    db = sqlite3.connect(path)
    assert (
        path.name == "native.db"
        and db.execute("select count(*) from chat_request_stats").fetchone()[0] == 126
    )
    db.execute("delete from chat_request_stats")
    rng = random.Random(8820)
    values = []
    for i in range(1, TOTAL + 1):
        m = rng.choices(range(len(TYPES)), [35, 22, 17, 9, 6, 5, 3, 2, 1])[0]
        age = rng.choices(range(7), [18, 27, 14, 10, 12, 11, 8])[0]
        age += rng.random() * 0.994
        # 保证离窗口边界尚有余量。
        ts = NOW - min(age * 86400, 7 * 86400 - 1800)
        p = rng.random()
        status = "completed" if p < 0.902 else "aborted" if p < 0.933 else "error"
        owner = None if i % 4 == 0 else "lab/" + NAMES[rng.randrange(12)]
        if i % 82 == 0:
            owner = "developer_team/astrbot_plugin_knowledge_retrieval_assistant"
        tokens = (
            (rng.randrange(85, 24000), rng.randrange(0, 15800), rng.randrange(5, 4800))
            if status == "completed"
            else (None,) * 3
        )
        latency = rng.lognormvariate(1.3, 0.88)
        values.append(
            (
                i,
                utc(ts),
                "primary" if m % 3 else "backup",
                TYPES[m],
                "demo:GroupMessage:1000",
                None,
                owner,
                status,
                *tokens,
                latency,
                min(latency, rng.random() * 2),
            )
        )
    db.executemany("INSERT INTO chat_request_stats VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
    db.commit()
    expected = {
        k: v
        for k, v in db.execute("SELECT status,count(*) FROM chat_request_stats GROUP BY status")
    }
    db.close()
    return expected


async def inspect(browser, width, height, theme, root, shots):
    bridge = Bridge(str(root))
    expected = sample(root / "native.db")
    p = await browser.new_page(
        viewport={"width": width, "height": height},
        locale="zh-CN",
        accept_downloads=True,
        color_scheme=theme,
    )
    errors = []
    p.on("pageerror", lambda exc: errors.append(str(exc)))
    p.set_default_timeout(6000)
    await p.expose_function("traceApi", bridge.request)
    await p.add_init_script(BRIDGE.replace("window.innerWidth>600", str(theme == "dark").lower()))

    def click(title):
        return p.get_by_role("button", name=title, exact=True).click()

    async def settle():
        await expect(p.locator("#content")).to_have_attribute("aria-busy", "false")
        await expect(p.locator("#content")).not_to_contain_text("读取失败")
        assert not errors, errors

    async def goto(view):
        if width <= 740:
            await p.locator("#mobileNav select").select_option(view)
        else:
            await p.locator(f'[data-view="{view}"]').click()
        await settle()

    async def snap(name, reset=True, full=False):
        await settle()
        if reset:
            await p.evaluate("scrollTo(0,0)")
        layout = await p.evaluate("""()=> {
           const bad=Array.from(document.querySelectorAll('.record .owner,#detail .owner,.section-link,.grid-name,.cell-label .owner,.kpi strong, .ledger-tabs button,.time-picker button,.record-switch,.mobile-jumps button,.measures button, .header-actions button,.filter-line button,.model-pill,.quick,.segmented button,.stat-link')).filter(e=>e.clientWidth && (e.scrollWidth>e.clientWidth+2||e.scrollHeight>e.clientHeight+2)).map(e=>[e.className,e.clientWidth,e.scrollWidth,e.textContent?.slice(0,30)]);
           const tables=Array.from(document.querySelectorAll('.table-scroll')).filter(e=>e.clientWidth&&e.scrollWidth>e.clientWidth+2).map(e=>[e.getAttribute('aria-label'),e.clientWidth,e.scrollWidth]);
           return {width:innerWidth,body:document.documentElement.scrollWidth,bad,tables}
        }""")
        if layout["bad"] or layout["tables"] or layout["body"] > width + 1:
            print("LAYOUT", width, name, layout, flush=True)
        assert layout["body"] <= width + 1, (name, layout)
        if width <= 980:
            assert not layout["tables"], (name, layout)
        if shots:
            await p.screenshot(
                path=str(shots / f"{name}-{width}-{theme}.png"),
                animations="disabled",
                full_page=full,
            )

    try:
        await p.goto(INDEX.as_uri())
        await expect(p.locator(".record")).to_have_count(20)
        await snap("01-records")
        await p.locator("#row-test0 .detail-link").click()
        await expect(p.locator("#detail textarea")).to_be_visible()
        await snap("02-detail")
        await p.locator("#detail textarea").fill("临时备注")
        if width <= 880:
            await p.locator("#sectionJump").select_option("changes")
        else:
            await p.locator('[data-tab="changes"]').click()
        assert sorted(await p.locator("#detail .owners .owner").all_text_contents()) == sorted(
            NAMES
        )
        await snap("03-owners")
        await p.locator('[data-tab="summary"]').click()
        await expect(p.locator("#detail textarea")).to_have_value("临时备注")
        await p.locator('[data-tab="system"]').click()
        await p.get_by_text("字 · 展开全文", exact=False).first.click()
        await click("大字阅读")
        assert await p.locator("#detail .text").first.text_content() == LONG
        await snap("04-read")
        await p.keyboard.press("Escape")
        await goto("models")
        await expect(p.locator(".kpi").first).to_contain_text("6,837")
        await snap("05-models")
        if width <= 740:
            await click("请求趋势")
            await snap("06-visual")
            await click("Token 构成")
            await snap("07-token")
            await click("分组数据")
        await click("按发起插件")
        await expect(p.locator("table tbody tr")).to_have_count(14)
        await snap("08-callers")
        await p.locator('button[data-measures="延迟"]').click()
        await expect(p.locator("thead")).to_contain_text("P99")
        await p.locator('button[data-measures="全部指标"]').click()
        await expect(p.locator("thead")).to_contain_text("估算费用")
        await snap("09-all")
        await p.locator('button[data-measures="概况"]').click()
        await p.locator("table .owner").first.click()
        await settle()
        await expect(p.locator(".pager")).to_be_visible()
        await snap("10-requests")
        await p.locator(".back-drill").click()
        await settle()
        await expect(p.locator("[data-ledger-tab=callers]")).to_have_attribute(
            "aria-pressed", "true"
        )
        await p.locator(".stat-link.error").click()
        await settle()
        count = expected["error"]
        await expect(p.locator(".kpi").first).to_contain_text(f"{count:,}")
        await p.get_by_role("button", name="重置条件", exact=True).click()
        await settle()
        await expect(p.locator(".kpi").first).to_contain_text("6,837")
        await click("按模型")
        if width <= 740:
            await click("请求趋势")
        bar = p.locator(".trend-slot").first
        bar_total = int(
            (await bar.get_attribute("aria-label")).split("共 ")[1].split(" 次")[0].replace(",", "")
        )
        await bar.click()
        await settle()
        await expect(p.locator(".kpi").first).to_contain_text(f"{bar_total:,}")
        await p.locator(".back-drill").click()
        await settle()
        await expect(p.locator(".kpi").first).to_contain_text("6,837")
        await click("对话用量")
        await settle()
        await expect(p.locator("#content")).to_contain_text("返回逐次统计")
        await goto("overview")
        await snap("11-overview")
        await goto("models")
        await expect(p.locator("#content")).to_contain_text("分组对账通过")
        await click("按服务商")
        await expect(p.locator(".data-panel h2")).to_contain_text("服务商请求")
        await click("插件 × 模型")
        await expect(p.locator(".data-panel h2")).to_contain_text("发起方与模型")
        await snap("12-pairs")
        await goto("plugins")
        await snap("13-plugins")
        await goto("tools")
        await snap("14-tools")
        await p.locator(".data-panel").last.locator("input[type=search]").fill("lookup_269")
        await expect(p.locator(".data-panel").last.locator("tbody tr")).to_have_count(1)
        await goto("issues")
        await expect(p.locator(".issue-row").first).to_be_visible()
        await snap("15-issues")
        await goto("settings")
        await snap("16-settings")
        await expect(p.locator("[name=max_record_size_kb]")).to_be_disabled()
        await p.locator("[name=capture_profile]").select_option("standard")
        await expect(p.locator("[name=max_record_size_kb]")).to_be_enabled()
        await expect(p.locator(".save-note")).to_contain_text("1 项待保存")
        await p.locator("[name=capture_profile]").select_option("full")
        await expect(p.locator(".save-note")).to_contain_text("设置已同步")
        assert not errors, errors
        print(
            "DESIGN_OK",
            width,
            theme,
            "seven pages, detail, all groups, filtered vs SQL, time drilldown, sibling views",
            flush=True,
        )
    except BaseException:
        if shots:
            await p.screenshot(path=str(shots / f"error-{width}-{theme}.png"))
        print("BROWSER_ERRORS", errors, await p.locator(".notice").all_text_contents(), flush=True)
        raise
    finally:
        await p.close()
        await bridge.plugin.terminate()


async def run():
    shots = Path(os.environ["TRACE_SHOTS"]) if os.getenv("TRACE_SHOTS") else None
    if shots:
        await asyncio.to_thread(shots.mkdir, parents=True, exist_ok=True)
    cases = [
        (1581, 859, "dark"),
        (390, 844, "light"),
        (768, 1024, "dark"),
        (320, 680, "dark"),
        (1280, 800, "light"),
        (980, 820, "light"),
    ]
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            for w, h, theme in cases:
                with tempfile.TemporaryDirectory() as d:
                    await inspect(browser, w, h, theme, Path(d), shots)
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(run())
