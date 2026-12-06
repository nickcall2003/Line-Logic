"""shot_v41.py — phone captures: Today's Plays (playable-to), Track Record breakdown, a bet-center slip with model vs market."""
import asyncio
import os

from playwright.async_api import async_playwright


async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as p:
        b = await p.chromium.launch()
        ctx = await b.new_context(**p.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        page = await ctx.new_page()
        errs = []
        page.on("pageerror", lambda e: errs.append(str(e)[:200]))
        await page.goto("https://www.thelinelogic.com", wait_until="networkidle", timeout=90000)
        await page.wait_for_function("() => typeof fillSplits === 'function'", timeout=30000)
        await page.add_style_tag(content="#ll-chat-fab{display:none!important}")
        await page.evaluate("openPlays()")
        await page.wait_for_timeout(9000)
        print("playable-to boxes:", await page.evaluate("() => [...document.querySelectorAll('.pl-buy')].slice(0,5).map(e=>e.closest('.pl-card').querySelector('.pl-pick').innerText+' | '+e.innerText)"))
        el = await page.query_selector(".pl-buy")
        if el:
            card = await el.evaluate_handle("e => e.closest('.pl-card')")
            await card.as_element().scroll_into_view_if_needed()
            await card.as_element().screenshot(path="shots/play_buyto.png")
        await page.evaluate("openRecord()")
        await page.wait_for_timeout(9000)
        el = await page.query_selector("#rec-split .sx-wrap")
        if el:
            await el.scroll_into_view_if_needed()
            await el.screenshot(path="shots/record_split.png")
            print("SPLIT:", (await el.inner_text())[:700])
            await page.evaluate("setSplitTab('sport')")
            await page.wait_for_timeout(500)
            print("SPORT:", (await el.inner_text())[:500])
        else:
            print("no split table")
        await page.evaluate("setSport('nba')")
        await page.wait_for_timeout(10000)
        await page.evaluate("""() => { const cs=[...document.querySelectorAll('#list .card')]; const c = cs.find(c => !/Final/.test(c.innerText)); if (c) c.click(); }""")
        await page.wait_for_timeout(9000)
        print("ML buttons:", await page.evaluate("() => [...document.querySelectorAll('.bc-btn')].map(b=>b.innerText.replace(/\\n/g,' ')).slice(0,6)"))
        btn = await page.query_selector(".bc-mkt:last-of-type .bc-btn:not([disabled])")
        if btn:
            await btn.click()
            await page.wait_for_timeout(800)
            print("SLIP:", (await page.inner_text("#bs-ov"))[:400])
            await page.screenshot(path="shots/slip_ev.png")
        print("errors", errs[:5])
        await b.close()


asyncio.run(main())
