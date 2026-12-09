"""shot_pcc.py — Command Center, hero, menu, props hub, play cards (mobile + desktop)."""
import asyncio, os
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"
async def open_site(pw, b, mobile):
    ctx = await b.new_context(**(pw.devices["iPhone 13"] if mobile else {"viewport": {"width": 1366, "height": 900}}))
    await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');localStorage.removeItem('ll_pcc');}catch(e){}")
    await ctx.route("**/sw.js", lambda r: r.abort())
    pg = await ctx.new_page(); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)[:200]))
    for _ in range(4):
        await pg.goto(S, wait_until="networkidle", timeout=90000)
        try: await pg.wait_for_function("() => typeof pccHTML === 'function'", timeout=30000); break
        except Exception: print("retry")
    return pg, errs
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        for mobile in (True, False):
            t = "m" if mobile else "d"
            pg, errs = await open_site(pw, b, mobile)
            await pg.wait_for_timeout(7000)
            hero = await pg.query_selector(".hh-hero")
            if hero: await hero.screenshot(path=f"shots/{t}_hero.png")
            print(t, "hero cells:", await pg.evaluate("Array.from(document.querySelectorAll('.hh-stat')).map(e=>e.innerText.replace(/\\n/g,' | '))"))
            print(t, "build tag:", await pg.evaluate("(document.getElementById('build-tag')||{}).textContent"))
            await pg.evaluate("openRecord(true)"); await pg.wait_for_timeout(9000)
            el = await pg.query_selector("#pcc")
            if el: await el.screenshot(path=f"shots/{t}_pcc.png")
            print(t, "pcc tiles:", await pg.evaluate("Array.from(document.querySelectorAll('.pcc-t')).map(e=>e.innerText.replace(/\\n/g,' | '))"))
            print(t, "verdict:", await pg.evaluate("(document.querySelector('.pcc-verdict')||{}).innerText"))
            await pg.evaluate("setPcc('pop','S')"); await pg.wait_for_timeout(500)
            print(t, "S tiles:", await pg.evaluate("Array.from(document.querySelectorAll('.pcc-t')).map(e=>e.innerText.replace(/\\n/g,' | '))"))
            await pg.evaluate("setPcc('pop','M');setPcc('mk','dog');setPcc('by','odds')"); await pg.wait_for_timeout(500)
            el = await pg.query_selector("#pcc")
            if el: await el.screenshot(path=f"shots/{t}_pcc_mdog.png")
            print(t, "M dog tiles:", await pg.evaluate("Array.from(document.querySelectorAll('.pcc-t')).map(e=>e.innerText.replace(/\\n/g,' | '))"))
            sw = await pg.evaluate("document.documentElement.scrollWidth"); vw = await pg.evaluate("innerWidth")
            print(t, "scrollWidth", sw, "viewport", vw)
            await pg.evaluate("setPcc('pop','P');setPcc('mk','all');setPcc('by','sport')")
            if mobile:
                await pg.evaluate("toTop&&toTop()"); await pg.wait_for_timeout(300)
                await pg.click("#menu-btn"); await pg.wait_for_timeout(800)
                m = await pg.query_selector("#menu")
                if m: await m.screenshot(path="shots/m_menu.png")
                await pg.evaluate("toggleMenu(false)")
            await pg.evaluate("openPropsHub('nba')"); await pg.wait_for_timeout(8000)
            await pg.screenshot(path=f"shots/{t}_props.png")
            await pg.evaluate("openPlays()"); await pg.wait_for_timeout(8000)
            await pg.screenshot(path=f"shots/{t}_plays.png")
            print(t, "playable:", await pg.evaluate("Array.from(document.querySelectorAll('.pl-buy')).map(e=>e.className+': '+e.innerText.replace(/\\n/g,' '))"))
            print(t, "errors", errs[:5])
        pg = await (await b.new_context(**pw.devices["iPhone 13"])).new_page()
        await pg.goto(S + "/model-track-record", wait_until="networkidle"); await pg.screenshot(path="shots/m_seo_track.png")
        await b.close()
asyncio.run(main())
