"""shot_detail.py — phone capture of the top of an open NCAAB and NBA game page; reports whether the old Markets panel is gone."""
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
        await page.wait_for_function("() => typeof openSlip === 'function'", timeout=30000)
        await page.add_style_tag(content="#ll-chat-fab{display:none!important}")
        await page.evaluate("openVerify()")
        await page.wait_for_timeout(6000)
        await page.screenshot(path="shots/verify.png", full_page=True)
        print("VERIFY:", (await page.inner_text("#list"))[:900])
        print("raw ledger status:", await page.evaluate("async () => (await fetch('/api/ledger')).status"))
        print("public check:", await page.evaluate("async () => JSON.stringify(await (await fetch('/api/ledger/verify')).json())"))
        await page.evaluate("openHome()")
        await page.wait_for_timeout(5000)
        await page.screenshot(path="shots/home_top.png")
        for sp in ():
            await page.evaluate(f"setSport('{sp}')")
            await page.wait_for_timeout(10000)
            ok = await page.evaluate("""() => { const cs=[...document.querySelectorAll('#list .card, #list .ufc-card, #list [onclick*=Detail]')];
              const c = cs.find(c => !/Final/.test(c.innerText)); if (c) { c.click(); return true; } return false; }""")
            await page.wait_for_timeout(8000)
            mv = await page.evaluate("() => document.querySelectorAll('.mv').length")
            bc = await page.evaluate("() => !!document.querySelector('#bc-mount .bc-wrap')")
            print(sp, "opened", ok, "markets panels:", mv, "bet center:", bc)
            await page.screenshot(path=f"shots/{sp}_detail.png")
            await page.evaluate("goBack()")
            await page.wait_for_timeout(1500)
        print("errors", errs[:5])
        await b.close()


asyncio.run(main())
