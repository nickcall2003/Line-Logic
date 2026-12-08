"""shot_v45.py — home hero, Track Record evidence sections, a play Scorecard."""
import asyncio, os
from playwright.async_api import async_playwright
SITE = "https://www.thelinelogic.com"
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as p:
        b = await p.chromium.launch()
        ctx = await b.new_context(**p.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        pg = await ctx.new_page(); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)[:200]))
        for _ in range(4):
            await pg.goto(SITE, wait_until="networkidle", timeout=90000)
            try:
                await pg.wait_for_function("() => typeof relHTML === 'function'", timeout=30000); break
            except Exception: print("retry")
        await pg.add_style_tag(content="#ll-chat-fab{display:none!important}")
        await pg.wait_for_timeout(7000)
        el = await pg.query_selector(".hh-hero")
        if el: await el.screenshot(path="shots/hero.png"); print("HERO:", (await el.inner_text())[:600])
        await pg.evaluate("openRecord()"); await pg.wait_for_timeout(10000)
        el = await pg.query_selector("#rec-rel .cl-wrap")
        if el:
            await el.scroll_into_view_if_needed(); await el.screenshot(path="shots/rel_ml.png"); print("REL:", (await el.inner_text())[:500])
            await pg.evaluate("setRel('spread')"); await pg.wait_for_timeout(500)
            await (await pg.query_selector("#rec-rel .cl-wrap")).screenshot(path="shots/rel_sp.png")
            await pg.evaluate("setRel('calibration','all')"); await pg.wait_for_timeout(500)
            el = await pg.query_selector("#rec-rel .cl-wrap"); await el.screenshot(path="shots/calib.png"); print("CAL:", (await el.inner_text())[:700])
        el = await pg.query_selector(".gr-wrap")
        if el: await el.screenshot(path="shots/rules.png")
        await pg.evaluate("openPlays()"); await pg.wait_for_timeout(9000)
        btn = await pg.query_selector(".pl-sc-btn")
        if btn:
            await btn.click(); await pg.wait_for_timeout(5000)
            card = await btn.evaluate_handle("b => b.closest('.pl-card')")
            await card.as_element().screenshot(path="shots/scorecard.png"); print("SC:", (await card.as_element().inner_text())[-700:])
        else: print("no play cards")
        print("errors", errs[:5]); await b.close()
asyncio.run(main())
