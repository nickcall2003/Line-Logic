import asyncio, os, httpx, time, datetime as dt
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=180)
for _ in range(30):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 600: break
    except Exception: pass
    time.sleep(10)
day = (dt.datetime.utcnow() - dt.timedelta(hours=6)).date().isoformat()
plays = c.get(S + f"/api/plays?date={day}").json().get("plays", [])
posted = {p["ref"] for p in plays}
shu = next((p for p in plays if "Sacred" in p["pick"]), plays[0] if plays else None)
gs = c.get(S + f"/api/ncaab/games?date={day}").json()
games = gs if isinstance(gs, list) else gs.get("games", [])
other = next((g for g in games if "West Virginia" in str((g.get("away") or {}).get("name")) or "Pittsburgh" in str((g.get("home") or {}).get("name"))), None) or next((g for g in games if str(g.get("id")) not in posted and g.get("status") == "scheduled" and (g.get("odds") or {}).get("spread_home") is not None), None)
if other:
    t0 = time.time()
    d = c.get(S + f"/api/writeup/ncaab/{other['id']}").json()
    print("LEAN", other["away"]["name"], "@", other["home"]["name"], f"{time.time()-t0:.1f}s", "err", d.get("error"), "warn", d.get("warnings"))
    print("  headline:", (d.get("head") or {}).get("headline")); print("  pick:", d.get("pick"))
    print("  lead:", ((d.get("sections") or [{}])[0].get("paras") or [""])[0][-300:])
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context(**pw.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        await p.goto(S, wait_until="networkidle", timeout=90000); await p.wait_for_timeout(4000)
        await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
        await p.evaluate(f"openGameFromPlay('ncaab','{shu['ref']}')"); await p.wait_for_timeout(10000)
        print("tabs:", await p.evaluate("Array.from(document.querySelectorAll('#detail .d-tab')).map(e=>e.textContent+(e.classList.contains('active')?'*':''))"))
        await p.screenshot(path="shots/gp_writeup.png")
        await (await p.query_selector("#detail")).screenshot(path="shots/gp_writeup_full.png")
        await p.evaluate("setTeamTab('lines')"); await p.wait_for_timeout(5000)
        await (await p.query_selector("#detail")).screenshot(path="shots/gp_lines.png")
        await p.evaluate("setTeamTab('prediction')"); await p.wait_for_timeout(3000)
        await (await p.query_selector("#detail")).screenshot(path="shots/gp_model.png")
        if other:
            await p.evaluate(f"openGameFromPlay('ncaab','{other['id']}')"); await p.wait_for_timeout(9000)
            await (await p.query_selector("#detail")).screenshot(path="shots/gp_wvu_full.png")
        await p.evaluate("openPlays()"); await p.wait_for_timeout(7000)
        print("game links on cards:", await p.evaluate("document.querySelectorAll('.pl-go').length"))
        print("errors", errs[:5])
        await b.close()
asyncio.run(main())
