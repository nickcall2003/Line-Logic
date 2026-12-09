"""v46b: recheck after the polish deploy."""
import asyncio, os, time, json, httpx, datetime as dt
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"
c = httpx.Client(timeout=120)
time.sleep(1)
for _ in range(40):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 900:
            break
    except Exception:
        pass
    time.sleep(10)
time.sleep(1)
c.get(S + "/api/parlays/record")      # runs the ladder settle/repair pass now
ld = c.get(S + "/api/ladder").json(); st = ld.get("state") or {}
print("LADDER", st.get("attempt"), st.get("current_rung"), st.get("bankroll"), st.get("record"))
print("CORRECTIONS", json.dumps(st.get("corrections"), indent=0))
day = (dt.datetime.utcnow() - dt.timedelta(hours=6)).date().isoformat()
print("by_sport", c.get(S + "/api/plays").json()["record"]["by_sport"])
for i in range(3):
    t0 = time.time(); c.get(S + f"/api/writeup/ncaab/401923326?embed=1"); print("writeup embed", round(time.time() - t0, 2))
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context(**pw.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        p = await ctx.new_page(); errs = []
        p.on("pageerror", lambda e: errs.append(str(e)[:300]))
        await p.goto(S, wait_until="domcontentloaded", timeout=90000)
        await p.wait_for_selector(".hh-diff .hh-drow", timeout=60000); await p.wait_for_timeout(4000)
        await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
        el = await p.query_selector(".hh-hero"); await el.screenshot(path="shots/b_home_hero.png")
        T = time.time(); await p.evaluate("setSport('ncaab')")
        await p.wait_for_function("document.querySelectorAll('#list .card').length>0", timeout=60000)
        print(f"board after {time.time()-T:.2f}s", await p.evaluate("teamGames.length+' games, netFail '+_netFail"))
        print("header ncaab:", await p.evaluate("document.getElementById('sb-sport').textContent+' | '+document.getElementById('sb-grid').innerText.replace(/\\n/g,' ')"))
        gid = await p.evaluate("(function(){var s=(teamGames||[]).filter(function(g){return g.status!=='finished'});return (s[3]||s[0]||teamGames[0]).id})()")
        T = time.time(); await p.evaluate(f"openGameFromPlay('ncaab','{gid}')")
        await p.wait_for_selector("#detail section.wu-s", timeout=60000)
        print(f"lean game writeup after {time.time()-T:.2f}s")
        await p.evaluate("closeDetail()")
        await p.evaluate("openPcc('P')"); await p.wait_for_selector(".pcc-kpis", timeout=60000); await p.wait_for_timeout(800)
        print("kpis:", await p.evaluate("Array.from(document.querySelectorAll('.pcc-kpi')).map(e=>e.innerText.replace(/\\n/g,' | '))"))
        el = await p.query_selector(".pcc-kpis"); await el.screenshot(path="shots/b_kpis.png")
        tb = await p.query_selector(".pcc-by + .sx-row");
        await p.evaluate("openResults()"); await p.wait_for_selector(".rs-sum", timeout=60000); await p.wait_for_timeout(500)
        await p.screenshot(path="shots/b_results.png")
        await p.evaluate("openPicks('free')"); await p.wait_for_selector(".pick-card", timeout=60000); await p.wait_for_timeout(1500)
        el = await p.query_selector(".fp-bridge");
        if el: await el.scroll_into_view_if_needed(); await p.wait_for_timeout(300); await p.screenshot(path="shots/b_free_bottom.png")
        el = await p.query_selector(".pick-buy")
        if el: await (await el.evaluate_handle("e=>e.closest('.pick-card')")).as_element().screenshot(path="shots/b_free_card.png")
        await p.evaluate("openLadder()"); await p.wait_for_selector(".lp-rec", timeout=60000); await p.wait_for_timeout(800)
        el = await p.query_selector(".ladder-page"); await el.screenshot(path="shots/b_ladder.png")
        print("nav how:", await p.evaluate("Array.from(document.querySelectorAll('.topnav button')).map(b=>b.textContent+':'+b.getAttribute('onclick'))"))
        print("errors", errs[:10])
        await b.close()
asyncio.run(main())
