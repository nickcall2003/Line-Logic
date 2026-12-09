"""Load-time probe: what a phone visitor waits on (home, NCAAB board, a game, its writeup, results, Ladder)."""
import asyncio, os, time, json, httpx, datetime as dt
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"
c = httpx.Client(timeout=120)
day = (dt.datetime.utcnow() - dt.timedelta(hours=6)).date().isoformat()
print("== server timings (cold then warm) ==")
for path in [f"/api/ncaab/games?date={day}", f"/api/ncaab/games?date={day}", "/api/plays", "/api/plays/recent?days=7",
             "/api/perf/rows", "/api/accuracy", "/api/ats/record", "/api/edges/wagers", "/api/results/recent",
             "/api/ladder", "/api/ladder/state", "/api/writeups/today"]:
    t0 = time.time()
    try:
        r = c.get(S + path)
        print(f"{path:45s} {r.status_code} {len(r.content)/1024:7.1f}KB {time.time()-t0:6.2f}s")
    except Exception as e:
        print(path, "ERR", e)

async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context(**pw.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        reqs = {}
        def on_req(r):
            reqs[r.url] = {"t0": time.time(), "url": r.url}
        def on_done(r):
            x = reqs.get(r.url)
            if x and "t1" not in x:
                x["t1"] = time.time()
        p.on("request", on_req); p.on("requestfinished", on_done); p.on("requestfailed", on_done)
        def dump(label, since):
            rows = [x for x in reqs.values() if x["t0"] >= since and "/api/" in x["url"]]
            rows.sort(key=lambda x: x["t0"])
            print(f"-- {label}: {len(rows)} api requests")
            for x in rows:
                print(f"   +{x['t0']-since:5.2f}s  {((x.get('t1') or time.time())-x['t0']):5.2f}s  {x['url'].replace(S,'')[:110]}")
        T = time.time()
        await p.goto(S, wait_until="domcontentloaded", timeout=90000)
        await p.wait_for_selector(".hh-diff .hh-drow", timeout=60000)
        print(f"home record rows visible after {time.time()-T:.2f}s")
        await p.wait_for_timeout(6000); dump("home", T)
        # NCAAB board
        T = time.time()
        await p.evaluate("setSport('ncaab')")
        await p.wait_for_function("document.querySelectorAll('#list .card').length>0", timeout=60000)
        n = await p.evaluate("document.querySelectorAll('#list .card').length")
        print(f"ncaab board: {n} cards after {time.time()-T:.2f}s")
        await p.wait_for_timeout(5000); dump("ncaab board", T)
        await p.screenshot(path="shots/perf_board.png")
        # a game
        gid = await p.evaluate("(teamGames||[]).filter(function(g){return g.status==='scheduled'})[0].id")
        T = time.time()
        await p.evaluate(f"openGameFromPlay('ncaab','{gid}')")
        await p.wait_for_selector("#detail .d-tabs", timeout=60000)
        print(f"game page tabs after {time.time()-T:.2f}s")
        try:
            await p.wait_for_selector("#detail section.wu-s", timeout=60000)
            print(f"writeup content after {time.time()-T:.2f}s")
        except Exception as e:
            print("writeup never showed", e)
        await p.wait_for_timeout(3000); dump("game page", T)
        await (await p.query_selector("#detail")).screenshot(path="shots/perf_game.png")
        await p.evaluate("setTeamTab('stats')"); await p.wait_for_timeout(5000)
        await (await p.query_selector("#detail")).screenshot(path="shots/perf_stats.png")
        await p.evaluate("closeDetail&&closeDetail()")
        # results + ladder
        T = time.time(); await p.evaluate("openResults()"); await p.wait_for_timeout(5000); dump("results", T)
        await p.screenshot(path="shots/perf_results.png", full_page=False)
        print("errors", errs[:5])
        await b.close()
asyncio.run(main())
