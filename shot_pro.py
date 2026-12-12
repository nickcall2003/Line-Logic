import asyncio, os, time, httpx
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=90)
for _ in range(50):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 1500: break
    except Exception: pass
    time.sleep(10)
time.sleep(45)
gs = c.get(S + "/api/ncaab/games", params={"ll_view": "free"}).json(); gs = gs if isinstance(gs, list) else gs["games"]
pend = [g for g in gs if g.get("status") == "scheduled"]
print("free board:", len(gs), "games;", sum(1 for g in gs if g.get("ats_pick")), "with ats_pick;", sum(1 for g in gs if g.get("pro_locked")), "locked;",
      sum(1 for g in pend if g.get("ats_pick")), "pending with ats_pick (free play only)")
gid = next((g["id"] for g in pend if g.get("pro_locked")), None)
wu = c.get(S + f"/api/writeup/ncaab/{gid}", params={"ll_view": "free"}).json() if gid else {}
print("writeup locked:", wu.get("locked"), "| pick:", wu.get("pick"), "| headline:", (wu.get("head") or {}).get("headline"))
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context(**pw.devices["iPhone 13"], timezone_id="America/Chicago")
        await ctx.add_cookies([{"name": "ll_view", "value": "free", "url": S}])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');localStorage.setItem('lla_seen','9');}catch(e){}")
        p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        async def shot(name, hash_, wait=7000, sel=None, scroll=0):
            await p.goto("about:blank"); await p.goto(S + "/" + hash_, wait_until="domcontentloaded"); await p.wait_for_timeout(wait)
            await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
            await p.evaluate("()=>{var h=document.getElementById('ll-hero');if(h)h.remove();document.querySelectorAll('.lla-sheet,.lla-bg,#lla').forEach(e=>e.remove());}")
            if sel:
                el = await p.query_selector(sel)
                if el:
                    await el.scroll_into_view_if_needed(); await p.wait_for_timeout(400); await el.screenshot(path=f"shots/{name}.png"); return
            if scroll: await p.evaluate(f"window.scrollTo(0,{scroll})"); await p.wait_for_timeout(400)
            await p.screenshot(path=f"shots/{name}.png")
        await shot("p1_board_card", "#ncaab", 11000, "#list .card:has(.pro-lock-line)")
        await shot("p2_plays", "#plays", 8000, None, 1150)
        await shot("p3_free", "#free", 8000)
        await shot("p4_pro", "#pro", 6000)
        if gid:
            await shot("p5_game", f"#game-ncaab-{gid}", 11000, None, 700)
            await shot("p6_writeup", f"#w-ncaab-{gid}", 11000, ".wu-locked")
        await shot("p7_writeups", "#writeups", 8000)
        print("preview bar:", await p.evaluate("!!document.getElementById('ll-preview-bar')"), "| errors:", errs[:6])
        await b.close()
asyncio.run(main())
