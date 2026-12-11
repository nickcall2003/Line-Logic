import asyncio, os, time, httpx, collections
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=90)
for _ in range(50):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 1500: break
    except Exception: pass
    time.sleep(10)
time.sleep(40)
t = time.time(); d = c.get(S + "/api/props/live?sport=nba").json(); print("api", round(time.time() - t, 2), "s")
L, F = d.get("live", []), d.get("final", [])
print("live", len(L), collections.Counter(x["status"] for x in L), "| final", len(F), d.get("final_record"))
print("dnp:", [x["player"] for x in L if x["status"] == "dnp"][:12])
live_ref = next((x["ref"] for x in L if x["status"] == "alive"), None) or next((x["ref"] for x in F), None)
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context(**pw.devices["iPhone 13"], timezone_id="America/Chicago")
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        p = await ctx.new_page(); errs = []
        p.on("pageerror", lambda e: errs.append(str(e)[:200])); p.on("console", lambda m: errs.append(m.text[:200]) if m.type == "error" else None)
        await p.goto(S + "/#props", wait_until="domcontentloaded"); await p.wait_for_timeout(9000)
        print("seg:", await p.evaluate("_phSeg"), "| segs:", await p.evaluate("(document.getElementById('ph-segs')||{}).innerText"), errs)
        await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
        el = await p.query_selector("#ph-segs"); 
        if el: await el.scroll_into_view_if_needed()
        await p.screenshot(path="shots/props_live.png")
        await p.evaluate("phSeg('final')"); await p.wait_for_timeout(800)
        el = await p.query_selector("#ph-segs")
        if el: await el.scroll_into_view_if_needed()
        await p.screenshot(path="shots/props_final.png")
        if live_ref:
            await ctx.close()
            ctx = await b.new_context(**pw.devices["iPhone 13"], timezone_id="America/Chicago")
            await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
            p = await ctx.new_page(); p.on("pageerror", lambda e: errs.append(str(e)[:200]))
            await p.goto(S + f"/#game-nba-{live_ref}-props", wait_until="domcontentloaded"); await p.wait_for_timeout(8000)
            print("deep link: detail", await p.evaluate("detailId"), "| tab", await p.evaluate("teamDetailTab"), "| hash", await p.evaluate("location.hash"))
            if await p.evaluate("teamDetailTab") != "props":
                await p.evaluate("setTeamTab('props')")
            await p.wait_for_timeout(5000)
            print("game page live props rows:", await p.evaluate("document.querySelectorAll('#gp-live-props .ph-row').length"), "| tab", await p.evaluate("typeof teamDetailTab!=='undefined'?teamDetailTab:'?'"))
            el = await p.query_selector("#gp-live-props")
            if el: await el.scroll_into_view_if_needed(); await p.wait_for_timeout(300)
            await p.screenshot(path="shots/props_gamepage.png")
        print("errors", errs)
        await b.close()
asyncio.run(main())
