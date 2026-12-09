"""v48: live scores: server snapshots, socket pushes, the scoring animation and heat cards."""
import asyncio, os, json, time, httpx
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=60)
for _ in range(40):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 900: break
    except Exception: pass
    time.sleep(10)
time.sleep(40)
d = c.get(S + "/api/live/scores").json()["sports"]
for sp, gs in d.items():
    live = [g for g in gs.values() if g["state"] == "in"]
    print(sp, "games", len(gs), "live", len(live), "hot", sum(1 for g in live if g.get("hot")))
    for g in live[:2]:
        print("   ", g["away"]["abbr"], g["away"]["score"], "@", g["home"]["abbr"], g["home"]["score"], g["detail"], "| last:", (g.get("last") or {}).get("text"), "| wp", g.get("wp"), "| hot:", [h["text"] for h in g.get("hot") or []])
async def ws_listen():
    try:
        import websockets
        n = 0
        async with websockets.connect("wss://www.thelinelogic.com/ws/live", open_timeout=15) as w:
            t0 = time.time()
            while time.time() - t0 < 50:
                try:
                    m = json.loads(await asyncio.wait_for(w.recv(), timeout=50 - (time.time() - t0)))
                except asyncio.TimeoutError:
                    break
                if m.get("type") == "tscore":
                    n += 1
                    if n <= 3: print("WS tscore", m["sport"], [(g["away"]["abbr"], g["away"]["score"], g["home"]["abbr"], g["home"]["score"], g["detail"]) for g in m["games"][:3]])
        print("WS tscore messages in 50s:", n)
    except Exception as e:
        print("WS error", e)
async def main():
    os.makedirs("shots", exist_ok=True)
    await ws_listen()
    async with async_playwright() as pw:
        b = await pw.chromium.launch(); ctx = await b.new_context(**pw.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        await p.goto(S + "/#ncaab", wait_until="domcontentloaded")
        await p.wait_for_function("document.querySelectorAll('#list .card').length>0", timeout=60000)
        await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
        await p.wait_for_timeout(9000)
        print("live score blocks:", await p.evaluate("document.querySelectorAll('[data-live]').length"), "known live snapshots:", await p.evaluate("Object.keys(_lv).length"))
        key = await p.evaluate("(function(){var e=document.querySelector('#list [data-live]');return e?e.getAttribute('data-live'):null})()")
        print("demo card", key)
        if key:
            await p.evaluate(f"""(function(){{var sn=JSON.parse(JSON.stringify(_lv['{key}']||{{}}));if(!sn.home)return;
              var el=document.querySelector('[data-live="{key}"]');el.closest('.card').scrollIntoView({{block:'center'}});
              window._demo=sn;}})()""")
            await p.wait_for_timeout(600)
            card = await p.evaluate_handle(f"document.querySelector('[data-live=\"{key}\"]').closest('.card')")
            await card.as_element().screenshot(path="shots/v48_before.png")
            await p.evaluate("""(function(){var sn=JSON.parse(JSON.stringify(window._demo));sn.home.score+=3;sn.v=(sn.v||0)+1;
              sn.last={text:"Demo: a 26-foot three-pointer",side:"home",value:3};
              var top=(sn.hot&&sn.hot[0])||null;
              sn.hot=[{side:"home",player:"Demo Player",short:"D. Player",headshot:"https://a.espncdn.com/i/headshots/mens-college-basketball/players/full/5243020.png",
                text:"D. Player is on fire: 31 points with 6:10 left in the 2nd half. On pace for 37.",ask:"Can Player get to 35?",line_txt:"Over his 22.5 points line",kind:"pts",value:31}];
              lvApply(sn.sport,[sn]);})()""")
            for ms, nm in ((250, "a"), (520, "b"), (900, "c")):
                await p.wait_for_timeout(ms if nm == "a" else ms - (250 if nm == "b" else 520))
                await card.as_element().screenshot(path=f"shots/v48_anim_{nm}.png")
            await p.wait_for_timeout(1200)
            await card.as_element().screenshot(path="shots/v48_after.png")
            gid = key.split(":")[1]
            await p.evaluate(f"openGameFromPlay('ncaab','{gid}')"); await p.wait_for_selector("#detail .d-head", timeout=60000); await p.wait_for_timeout(4000)
            await (await p.query_selector("#detail .d-head")).screenshot(path="shots/v48_detail.png")
        print("errors", errs)
        await b.close()
asyncio.run(main())
