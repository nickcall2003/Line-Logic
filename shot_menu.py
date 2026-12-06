"""shot_menu.py — phone captures for the user: the menu (Bet Tracker entry),
a board card with its splits line, a posted-play card with Tail, the empty tracker."""
import asyncio
import os

from playwright.async_api import async_playwright

SITE = "https://www.thelinelogic.com"


async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as p:
        b = await p.chromium.launch()
        ctx = await b.new_context(**p.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');localStorage.setItem('ll_dev','shot-menu-0000-device');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        page = await ctx.new_page()
        for attempt in range(5):
            try:
                await page.goto(SITE, wait_until="networkidle", timeout=90000)
                await page.wait_for_function("() => typeof openSlip === 'function'", timeout=30000)
                break
            except Exception as e:
                print("retry", e)
                await page.wait_for_timeout(15000)
        await page.add_style_tag(content="#ll-chat-fab{display:none!important}")
        await page.evaluate("toggleMenu(true)")
        await page.wait_for_timeout(1200)
        await page.evaluate("() => { const it = document.querySelector('.menu-item[data-view=bets]'); if (it) { it.scrollIntoView({block:'center'}); it.style.outline='3px solid #E8B04B'; it.style.borderRadius='10px'; } }")
        await page.wait_for_timeout(600)
        await page.screenshot(path="shots/menu.png")
        await page.evaluate("toggleMenu(false)")
        await page.evaluate("setSport('nba')")
        await page.wait_for_timeout(10000)
        await page.set_viewport_size({"width": 1440, "height": 900})
        await page.wait_for_timeout(1500)
        await page.screenshot(path="shots/desk_header.png", clip={"x": 0, "y": 0, "width": 1440, "height": 160})
        await page.set_viewport_size({"width": 390, "height": 664})
        await page.wait_for_timeout(1500)
        card = await page.evaluate_handle("() => { const l = document.querySelector('#list .sp-line'); return l ? l.closest('.card') : null; }")
        el = card.as_element()
        if el:
            await el.scroll_into_view_if_needed()
            await page.wait_for_timeout(500)
            await el.screenshot(path="shots/card_splits.png")
        await page.evaluate("openPlays()")
        await page.wait_for_timeout(9000)
        pc = await page.evaluate_handle("() => { const t = document.querySelector('.pl-tail'); return t ? t.closest('.pl-card') : null; }")
        el = pc.as_element()
        if el:
            await el.scroll_into_view_if_needed()
            await page.wait_for_timeout(500)
            await el.screenshot(path="shots/play_tail.png")
        await page.evaluate("openBets()")
        await page.wait_for_timeout(5000)
        await page.screenshot(path="shots/tracker_empty.png")
        print("done")
        await b.close()


asyncio.run(main())
