"""
shot_ufc.py — phone screenshots of the UFC board, one fight page (model read),
and CBB win totals. Outputs to ./shots. Run via Actions -> Run analysis script
(packages: playwright).
"""
import asyncio
import os

from playwright.async_api import async_playwright

BASE = os.environ.get("SITE", "https://www.thelinelogic.com")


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
        for attempt in range(5):
            try:
                await page.goto(BASE, wait_until="networkidle", timeout=90000)
                await page.wait_for_function("() => typeof setSport === 'function'", timeout=30000)
                break
            except Exception as e:
                print("load retry", attempt, str(e)[:100], errs[:3],
                      await page.evaluate("() => [typeof setSport, typeof openPlays, document.title]"))
                await page.wait_for_timeout(15000)
        print("api check", await page.evaluate("""async () => { try { const d = await getJSON('/api/ufc/games?date='+ymd(new Date()));
            return [d.games.length, ymd(new Date())]; } catch (e) { return 'ERR ' + e; } }"""))
        await page.evaluate("setSport('ufc')")
        await page.wait_for_timeout(12000)
        await page.screenshot(path="shots/ufc_board.png", full_page=True)
        ok = await page.evaluate("""() => { const cs=[...document.querySelectorAll('#list .card')];
            const c = cs.find(e => /Adesanya|Machado Garry/.test(e.innerText)) || cs.find(e=>!/def\\./.test(e.innerText)) || cs[0];
            if (!c) return false; c.click(); return true; }""")
        print("opened", ok)
        await page.wait_for_timeout(10000)
        await page.screenshot(path="shots/ufc_detail.png", full_page=True)
        txt = await page.evaluate("() => document.getElementById('detail').innerText")
        i = txt.find("How the model read this")
        print(txt[i:i + 900] if i >= 0 else txt[:900])
        await page.evaluate("() => { if (typeof closeDetail === 'function') closeDetail(); }")
        await page.evaluate("openWinTotals()")
        await page.wait_for_timeout(4000)
        await page.evaluate("""() => { const b=[...document.querySelectorAll('button,.chip,.pill,div')].find(e=>e.innerText&&e.innerText.trim()==='CBB'); if(b) b.click(); }""")
        await page.wait_for_timeout(15000)
        await page.screenshot(path="shots/wt_cbb.png", full_page=False)
        print("errors", errs[:5])
        await b.close()


asyncio.run(main())
