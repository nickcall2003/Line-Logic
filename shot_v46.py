"""v46 verification: APIs, timings and phone screenshots of every changed screen."""
import asyncio, os, time, json, httpx, datetime as dt
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"
c = httpx.Client(timeout=120)
for _ in range(40):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 900:
            break
    except Exception:
        pass
    time.sleep(10)
time.sleep(60)   # let the startup settle (ladder repair runs on the first settle pass)
day = (dt.datetime.utcnow() - dt.timedelta(hours=6)).date().isoformat()
def t(path, n=1):
    out = []
    for _ in range(n):
        t0 = time.time(); r = c.get(S + path); out.append(round(time.time() - t0, 2))
    return r, out
print("== timings ==")
for p in ["/api/plays/recent?days=14", "/api/plays/recent?days=30&sport=ncaab", "/api/perf/ledger", "/api/edges/wagers?days=3650&min_edge=0.03&min_sample=25",
          "/api/tennis/tours", "/api/ladder", f"/api/ncaab/games?date={day}"]:
    r, ts = t(p, 2); print(f"{p[:60]:60s} {r.status_code} {ts}")
r = c.get(S + "/api/perf/rows").json(); rows = r["rows"]
print("rows", len(rows), "cols", r["cols"], "len", {len(x) for x in rows})
print("prob filled by pop", {p: sum(1 for x in rows if x[0] == p and x[11] is not None) for p in "PSMX"}, {p: sum(1 for x in rows if x[0] == p) for p in "PSMX"})
print("summary", c.get(S + "/api/perf/summary").json()["groups"].get("P"))
L = c.get(S + "/api/perf/ledger").json()["rows"]
print("ledger", len(L)); print(json.dumps(L[0], indent=0)[:900] if L else None)
rc = c.get(S + "/api/plays/recent?days=14").json(); print("recent summary", rc["summary"], "sports", rc.get("sports"))
ld = c.get(S + "/api/ladder").json(); st = ld.get("state") or {}
print("LADDER attempt", st.get("attempt"), "rung", st.get("current_rung"), "bank", st.get("bankroll"), "record", st.get("record"))
print("LADDER corrections", json.dumps(st.get("corrections"), indent=0))
for h in (st.get("history") or [])[:16]:
    print("   ", h)
print("LADDER leg", ld.get("leg"))
plays = c.get(S + f"/api/plays?date={day}").json().get("plays", [])
print("plays today", len(plays))
ref = next((p["ref"] for p in plays if p["sport"] == "ncaab" and p["kind"] == "spread"), None)
if ref:
    w = c.get(S + f"/api/writeup/ncaab/{ref}?refresh=1").json()
    print("WRITEUP pick keys", sorted((w.get("pick") or {}).keys()))
    print("  conf", (w.get("pick") or {}).get("conf"), "calib", ((w.get("pick") or {}).get("calib") or {}).get("text", "")[:400])
    print("  team chips", [(s["id"], s.get("chips"), len(s.get("inj") or [])) for s in w.get("sections", []) if s["id"].startswith("team-")])
    print("  warnings", w.get("warnings"))
fp = c.get(S + f"/api/picks/free?date={day}").json()
print("free picks", len(fp.get("picks", [])), [(p.get("pick"), p.get("buy_line"), p.get("buy_price")) for p in fp.get("picks", [])])

async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context(**pw.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        p = await ctx.new_page(); errs = []
        p.on("pageerror", lambda e: errs.append(str(e)[:300]))
        p.on("console", lambda m: errs.append("console: " + m.text[:200]) if m.type == "error" else None)
        T = time.time()
        await p.goto(S, wait_until="domcontentloaded", timeout=90000)
        await p.wait_for_selector(".hh-diff .hh-drow", timeout=60000)
        print(f"home record rows after {time.time()-T:.2f}s")
        await p.wait_for_timeout(5000)
        await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
        print("header box:", await p.evaluate("document.getElementById('sb-sport').textContent+' | '+document.getElementById('sb-grid').innerText.replace(/\\n/g,' ')+' | today '+document.getElementById('tb-rec').textContent"))
        print("home rows:", await p.evaluate("Array.from(document.querySelectorAll('.hh-drow')).map(e=>e.innerText.replace(/\\n/g,' '))"))
        print("7-day card:", await p.evaluate("(document.querySelector('.hot-pick')||{}).innerText"))
        print("start grid:", await p.evaluate("Array.from(document.querySelectorAll('.hgw .hgw-t')).map(e=>e.textContent)"))
        await p.screenshot(path="shots/v46_home.png")
        await p.evaluate("toggleHomeSports(document.querySelector('.htile.sports'))"); await p.wait_for_timeout(800)
        print("sport tiles:", await p.evaluate("Array.from(document.querySelectorAll('.sport-tile .acc-mini')).map(e=>e.innerText.replace(/\\n/g,' '))"))
        # Command Center
        T = time.time()
        await p.evaluate("openPcc('P')")
        await p.wait_for_selector(".pcc-kpis", timeout=60000)
        print(f"command center KPIs after {time.time()-T:.2f}s; url {p.url}")
        await p.wait_for_selector(".pcc-led", timeout=30000)
        print("kpis:", await p.evaluate("Array.from(document.querySelectorAll('.pcc-kpi')).map(e=>e.innerText.replace(/\\n/g,' | '))"))
        el = await p.query_selector("#pcc"); await el.screenshot(path="shots/v46_pcc.png")
        await p.evaluate("setPcc('chart','cal')"); await p.wait_for_timeout(600)
        el = await p.query_selector(".pcc-charts"); await el.screenshot(path="shots/v46_pcc_cal.png")
        await p.evaluate("setPcc('pop','S');setPcc('chart','units')"); await p.wait_for_timeout(600)
        el = await p.query_selector(".pcc-charts"); await el.screenshot(path="shots/v46_pcc_S_units.png")
        print("S kpis:", await p.evaluate("Array.from(document.querySelectorAll('.pcc-kpi')).map(e=>e.innerText.replace(/\\n/g,' | '))"))
        await p.evaluate("setPcc('pop','P');setPcc('sport','nhl');togglePccDrawer()"); await p.wait_for_timeout(600)
        print("url after filter:", p.url)
        el = await p.query_selector("#pcc"); await el.screenshot(path="shots/v46_pcc_nhl.png")
        # shared link round-trip
        p2 = await ctx.new_page(); p2.on("pageerror", lambda e: errs.append("p2 " + str(e)[:300]))
        await p2.goto(S + "/?group=spreads&sport=ncaab&range=30d#record", wait_until="domcontentloaded")
        await p2.wait_for_selector(".pcc-kpis", timeout=60000)
        print("shared link view:", await p2.evaluate("_pcc.pop+' '+_pcc.sport+' '+_pcc.days"), await p2.evaluate("document.querySelector('.pcc-kpi').innerText.replace(/\\n/g,' ')"))
        await p2.close()
        await p.evaluate("resetPcc()")
        # Recent Results
        T = time.time(); await p.evaluate("openResults()")
        await p.wait_for_selector(".rs-sum, .rs-empty", timeout=60000)
        print(f"results after {time.time()-T:.2f}s:", await p.evaluate("(document.querySelector('.rs-sum')||{}).innerText"))
        await p.screenshot(path="shots/v46_results.png")
        # Free picks
        await p.evaluate("openPicks('free')"); await p.wait_for_timeout(6000)
        await p.screenshot(path="shots/v46_free.png", full_page=False)
        print("free: buy chips", await p.evaluate("document.querySelectorAll('.pick-buy').length"), "slot", await p.evaluate("document.querySelectorAll('.fp-slot').length"), "bridges", await p.evaluate("document.querySelectorAll('.fp-bridge').length"))
        # NCAAB board twice (second paints from the session copy)
        T = time.time(); await p.evaluate("setSport('ncaab')")
        await p.wait_for_function("document.querySelectorAll('#list .card').length>0", timeout=60000)
        print(f"ncaab board first: {time.time()-T:.2f}s")
        print("header on ncaab:", await p.evaluate("document.getElementById('sb-sport').textContent+' | '+document.getElementById('sb-grid').innerText.replace(/\\n/g,' ')"))
        await p.evaluate("openHome()"); await p.wait_for_timeout(800)
        T = time.time(); await p.evaluate("setSport('ncaab')")
        await p.wait_for_function("document.querySelectorAll('#list .card').length>0", timeout=60000)
        print(f"ncaab board second: {time.time()-T:.2f}s")
        await p.evaluate("setSport('mlb')"); await p.wait_for_timeout(3000)
        print("header on mlb:", await p.evaluate("document.getElementById('sb-sport').textContent+' | '+document.getElementById('sb-grid').innerText.replace(/\\n/g,' ')"))
        # game page: stats ready on tap
        await p.evaluate("setSport('ncaab')"); await p.wait_for_function("document.querySelectorAll('#list .card').length>0", timeout=60000)
        gid = ref or await p.evaluate("(teamGames||[]).filter(function(g){return g.status==='scheduled'})[0].id")
        T = time.time(); await p.evaluate(f"openGameFromPlay('ncaab','{gid}')")
        await p.wait_for_selector("#detail section.wu-s", timeout=60000)
        print(f"game writeup after {time.time()-T:.2f}s")
        await p.wait_for_timeout(2500)
        await (await p.query_selector("#detail")).screenshot(path="shots/v46_game_writeup.png")
        T = time.time(); await p.evaluate("setTeamTab('stats')")
        await p.wait_for_selector("#detail .tr-row", timeout=60000)
        print(f"stats tab after {time.time()-T:.2f}s")
        await (await p.query_selector("#detail")).screenshot(path="shots/v46_stats.png")
        await p.evaluate("closeDetail()")
        # standalone writeup with jump nav
        await p.evaluate(f"openWriteup('ncaab','{gid}')"); await p.wait_for_selector(".wu-nav", timeout=60000); await p.wait_for_timeout(1500)
        await p.screenshot(path="shots/v46_writeup_top.png")
        el = await p.query_selector(".wu-pick"); await el.screenshot(path="shots/v46_writeup_pick.png")
        tm = await p.query_selector(".wu-team");
        if tm: await tm.screenshot(path="shots/v46_writeup_team.png")
        tp = await p.query_selector(".wu-tape")
        if tp: await tp.screenshot(path="shots/v46_writeup_tape.png")
        # ladder
        await p.evaluate("openLadder()"); await p.wait_for_selector(".lp-rec", timeout=60000); await p.wait_for_timeout(800)
        await p.screenshot(path="shots/v46_ladder.png", full_page=False)
        el = await p.query_selector(".ladder-page"); await el.screenshot(path="shots/v46_ladder_full.png")
        # menu
        await p.evaluate("toggleMenu(true)"); await p.wait_for_timeout(500)
        await p.screenshot(path="shots/v46_menu.png")
        print("errors", errs[:12])
        await b.close()
asyncio.run(main())
