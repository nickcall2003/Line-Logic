"""shot_props.py — Player Props hub (NBA) and the daily results card."""
import asyncio, os, urllib.request
from playwright.async_api import async_playwright
SITE = "https://www.thelinelogic.com"
async def main():
    os.makedirs("shots", exist_ok=True)
    try:
        open("shots/day_card.png", "wb").write(urllib.request.urlopen(SITE + "/api/card/day", timeout=60).read()); print("day card ok")
    except Exception as e: print("day card:", e)
    async with async_playwright() as p:
        b = await p.chromium.launch(); ctx = await b.new_context(**p.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        pg = await ctx.new_page(); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)[:200]))
        for _ in range(4):
            await pg.goto(SITE, wait_until="networkidle", timeout=90000)
            try: await pg.wait_for_function("() => typeof openPropsHub === 'function'", timeout=30000); break
            except Exception: print("retry")
        await pg.add_style_tag(content="#ll-chat-fab{display:none!important}")
        await pg.evaluate("openPropsHub('nba')"); await pg.wait_for_timeout(15000)
        await pg.screenshot(path="shots/props_hub.png", full_page=False)
        print("PROPS:", (await pg.inner_text("#list"))[:1500])
        print("errors", errs[:5]); await b.close()
asyncio.run(main())
