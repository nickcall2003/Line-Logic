import asyncio, os, time, httpx
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=60)
for _ in range(40):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 900: break
    except Exception: pass
    time.sleep(10)
time.sleep(30)
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch(); ctx = await b.new_context(**pw.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        await p.goto(S, wait_until="domcontentloaded"); await p.wait_for_selector(".hh-diff .hh-drow", timeout=60000); await p.wait_for_timeout(5000)
        await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
        print("home box:", await p.evaluate("document.getElementById('sb-sport').textContent+' | '+document.getElementById('sb-grid').innerText.replace(/\\n/g,' ')"))
        await p.evaluate("toggleHomeSports(document.querySelector('.htile.sports'))"); await p.wait_for_timeout(800)
        g = await p.query_selector(".sport-grid, .sports-grid, #home-sports")
        el = await p.query_selector(".sport-tile"); await el.scroll_into_view_if_needed(); await p.wait_for_timeout(300)
        await p.screenshot(path="shots/v49_tiles.png")
        for sp in ("ncaab", "nba", "nhl", "mlb", "tennis"):
            await p.evaluate(f"setSport('{sp}')"); await p.wait_for_timeout(3500)
            print(sp, "box:", await p.evaluate("document.getElementById('sb-sport').textContent+' | '+document.getElementById('sb-grid').innerText.replace(/\\n/g,' ')+' | today '+document.getElementById('tb-rec').textContent"))
            if sp == "ncaab":
                await p.evaluate("window.scrollTo(0,0)"); await p.screenshot(path="shots/v49_ncaab_head.png")
        print("errors", errs)
        await b.close()
asyncio.run(main())
