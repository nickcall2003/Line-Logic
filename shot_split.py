import asyncio, os, time, httpx
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=90)
gs = []
for _ in range(6):
    try:
        r = c.get(S + "/api/nba/games", params={"ll_view": "free"}).json()
        gs = r if isinstance(r, list) else (r.get("games") or [])
        if gs: break
        print("retry:", str(r)[:200])
    except Exception as e:
        print("retry:", e)
    time.sleep(10)
lk = next((g["id"] for g in gs if g.get("proj_locked")), None)
fl = next((g["id"] for g in gs if g.get("free_look")), None)
print("nba:", len(gs), "locked", lk, "free look", fl)
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context(**pw.devices["iPhone 13"], timezone_id="America/Chicago")
        await ctx.add_cookies([{"name": "ll_view", "value": "free", "url": S}])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');localStorage.setItem('lla_seen','9');localStorage.setItem('ll_hero_seen','1');}catch(e){}")
        p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        async def shot(name, hash_, wait=7000, scroll=0, js=None):
            await p.goto("about:blank"); await p.goto(S + "/" + hash_, wait_until="domcontentloaded"); await p.wait_for_timeout(wait)
            await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
            await p.evaluate("()=>{var h=document.getElementById('ll-hero');if(h)h.remove();document.querySelectorAll('.lla-sheet,.lla-bg,#lla').forEach(e=>e.remove());}")
            if js: await p.evaluate(js); await p.wait_for_timeout(3500)
            if scroll: await p.evaluate(f"window.scrollTo(0,{scroll})"); await p.wait_for_timeout(500)
            await p.screenshot(path=f"shots/{name}.png")
        await shot("s1_nba_board", "#nba", 11000, 0)
        await shot("s2_nba_board2", "#nba", 11000, 700)
        if lk: await shot("s3_game_locked", f"#game-nba-{lk}", 11000, 520)
        if fl: await shot("s4_game_free_look", f"#game-nba-{fl}", 11000, 520)
        await shot("s5_props_hub", "#", 6000, 0, "openPropsHub('nba')")
        await shot("s6_props_hub2", "#", 6000, 900, "openPropsHub('nba')")
        if lk:
            await shot("s7_game_props_locked", f"#game-nba-{lk}", 11000, 300, "setTeamTab('props')")
            await p.wait_for_timeout(8000); await p.screenshot(path="shots/s7b_game_props_locked.png")
            await shot("s9_game_writeup_locked", f"#game-nba-{lk}", 14000, 900)
        await shot("s8_pro", "#pro", 6000, 900)
        print("errors:", errs[:5])
        await b.close()
asyncio.run(main())
