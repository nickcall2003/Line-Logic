import asyncio, os, time, httpx
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=90)
for _ in range(50):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 1500: break
    except Exception: pass
    time.sleep(10)
time.sleep(45)
async def main():
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        async def ctxp():
            ctx = await b.new_context(**dict(pw.devices["iPhone 13"], device_scale_factor=1), timezone_id="America/Chicago")
            await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
            p = await ctx.new_page(); errs = []
            p.on("pageerror", lambda e: errs.append(str(e)[:200])); p.on("console", lambda m: errs.append(m.text[:200]) if m.type == "error" else None)
            return ctx, p, errs
        ctx, p, errs = await ctxp()
        await p.goto(S + "/#mlb", wait_until="domcontentloaded"); await p.wait_for_timeout(9000)
        print("[mlb] tag", await p.evaluate("document.getElementById('sport-tag').textContent"), "| sport", await p.evaluate("sport"), "|", (await p.evaluate("document.getElementById('list').innerText"))[:160].replace("\n", " / "), errs)
        await p.screenshot(path="shots/a3_mlb.png"); await ctx.close()
        ctx, p, errs = await ctxp()
        await p.goto(S + "/#nba", wait_until="domcontentloaded"); await p.wait_for_timeout(7000)
        await p.evaluate("openPlays()"); await p.wait_for_timeout(4000)
        v1 = await p.evaluate("view")
        await p.evaluate("selectMenu(document.querySelector('.menu-item[data-sport=\"nba\"]'))"); await p.wait_for_timeout(5000)
        print("[menu same sport from plays] before", v1, "| after view", await p.evaluate("view"), "| tag", await p.evaluate("document.getElementById('sport-tag').textContent"),
              "| cards", await p.evaluate("document.querySelectorAll('#list .card,#list .mlb-card').length"), errs)
        c1 = await p.query_selector("#list .card, #list .mlb-card")
        if c1:
            await c1.click(); await p.wait_for_timeout(5000)
            await p.evaluate("selectMenu(document.querySelector('.menu-item[data-sport=\"nba\"]'))"); await p.wait_for_timeout(4000)
            print("[menu same sport from game page] detail", await p.evaluate("detailId"), "| view", await p.evaluate("view"))
        await ctx.close(); await b.close()
asyncio.run(main())
