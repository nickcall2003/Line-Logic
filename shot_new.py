"""
shot_new.py — phone + desktop captures of the ledger (Verify), Today's Plays
and Track Record, with page errors. Outputs to ./shots.
"""
import asyncio
import os

from playwright.async_api import async_playwright

SITE = os.environ.get("SITE", "https://www.thelinelogic.com")
VIEWS = [("verify", "openVerify()"), ("plays", "openPlays()"), ("record", "openRecord()"), ("home", "openHome()")]


async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as p:
        b = await p.chromium.launch()
        for prof, kw in (("phone", dict(p.devices["iPhone 13"])),
                         ("desk", {"viewport": {"width": 1440, "height": 900}})):
            ctx = await b.new_context(**kw)
            await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
            await ctx.route("**/sw.js", lambda r: r.abort())
            page = await ctx.new_page()
            errs = []
            page.on("pageerror", lambda e: errs.append(str(e)[:200]))
            for attempt in range(5):
                try:
                    await page.goto(SITE, wait_until="networkidle", timeout=90000)
                    await page.wait_for_function("() => typeof openVerify === 'function'", timeout=30000)
                    break
                except Exception as e:
                    print("load retry", attempt, str(e)[:80])
                    await page.wait_for_timeout(15000)
            for name, js in VIEWS:
                await page.evaluate(js)
                await page.wait_for_timeout(10000)
                await page.screenshot(path=f"shots/{prof}_{name}.png", full_page=True)
                if name == "verify":
                    t = await page.evaluate("() => document.getElementById('list').innerText.slice(0,1500)")
                    print(t)
            print(prof, "errors", errs[:5])
            await ctx.close()
        await b.close()


asyncio.run(main())
