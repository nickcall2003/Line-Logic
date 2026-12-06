"""
shot_track.py — verify the bet center, splits and the automatic tracker live:
board card splits line, game page bet center, the slip, a tracked bet (removed
again afterwards), the tracker page and the tail button on Today's Plays. Also
reports how many unfinished games per league got DraftKings splits matched.
Outputs to ./shots.
"""
import asyncio
import json
import os

from playwright.async_api import async_playwright

SITE = os.environ.get("SITE", "https://www.thelinelogic.com")
DEV = "shot-track-0000-verify-device"


async def coverage(page):
    out = {}
    for sp in ("nba", "ncaab", "nhl", "nfl", "ncaaf", "wncaab", "ufc"):
        js = """async (sp) => {
          const d = new Date(); const ymd = d.toLocaleDateString('en-CA', {timeZone: 'America/Chicago'});
          const url = sp === 'ufc' ? '/api/ufc/games?date=' + ymd : (sp === 'nhl' ? '/api/nhl/games?date=' + ymd : '/api/' + sp + '/games?date=' + ymd);
          try { let g = await (await fetch(url)).json(); if (g && g.games) g = g.games;
            const open = (g || []).filter(x => x.status !== 'finished');
            const hit = open.filter(x => x.splits && x.splits.markets && Object.keys(x.splits.markets).length);
            const miss = open.filter(x => !(x.splits && x.splits.markets)).slice(0, 6).map(x => (x.away && x.away.name) + ' @ ' + (x.home && x.home.name));
            const sharp = hit.filter(x => (x.splits.sharp || []).length).length;
            return {open: open.length, matched: hit.length, sharp: sharp, miss: miss};
          } catch (e) { return {err: String(e)}; } }"""
        out[sp] = await page.evaluate(js, sp)
        dk = await page.evaluate("async (sp) => { try { const r = await (await fetch('/api/splits/' + sp)).json(); return (r.events || []).length; } catch (e) { return -1; } }", sp)
        out[sp]["dk_events"] = dk
    print("SPLITS COVERAGE", json.dumps(out, indent=1))


async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as p:
        b = await p.chromium.launch()
        for prof, kw in (("phone", dict(p.devices["iPhone 13"])),
                         ("desk", {"viewport": {"width": 1440, "height": 900}})):
            ctx = await b.new_context(**kw)
            await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');localStorage.setItem('ll_dev','%s');}catch(e){}" % DEV)
            await ctx.route("**/sw.js", lambda r: r.abort())
            page = await ctx.new_page()
            errs = []
            page.on("pageerror", lambda e: errs.append(str(e)[:200]))
            for attempt in range(5):
                try:
                    await page.goto(SITE, wait_until="networkidle", timeout=90000)
                    await page.wait_for_function("() => typeof openSlip === 'function'", timeout=30000)
                    break
                except Exception as e:
                    print("load retry", attempt, str(e)[:80])
                    await page.wait_for_timeout(20000)
            if prof == "phone":
                await coverage(page)
            # empty tracker
            await page.evaluate("openBets()")
            await page.wait_for_timeout(5000)
            await page.screenshot(path=f"shots/{prof}_tracker_empty.png", full_page=prof == "phone")
            for sp in ("nba", "ncaab"):
                await page.evaluate(f"setSport('{sp}')")
                await page.wait_for_timeout(10000)
                await page.screenshot(path=f"shots/{prof}_{sp}_board.png")
                lines = await page.evaluate("() => [...document.querySelectorAll('.sp-line')].slice(0,4).map(e => e.innerText)")
                print(prof, sp, "card splits lines:", lines)
                # first unfinished game
                ok = await page.evaluate("""() => { const cs=[...document.querySelectorAll('#list .card')];
                  const c = cs.find(c => !/Final/.test(c.innerText)); if (c) { c.click(); return true; } return false; }""")
                if not ok:
                    print(prof, sp, "no open game")
                    continue
                await page.wait_for_timeout(9000)
                el = await page.query_selector("#bc-mount")
                if el:
                    await el.scroll_into_view_if_needed()
                    await page.wait_for_timeout(600)
                    await el.screenshot(path=f"shots/{prof}_{sp}_betcenter.png")
                    print(prof, sp, "BET CENTER:\n", (await el.inner_text())[:1200])
                await page.screenshot(path=f"shots/{prof}_{sp}_detail_top.png")
                if sp == "nba":
                    btn = await page.query_selector(".bc-btn:not([disabled])")
                    if btn:
                        await btn.click()
                        await page.wait_for_timeout(800)
                        await page.screenshot(path=f"shots/{prof}_slip.png")
                        print(prof, "SLIP:", (await page.inner_text("#bs-ov"))[:500])
                        await page.click("#bs-go")
                        await page.wait_for_timeout(3000)
                        await page.screenshot(path=f"shots/{prof}_after_track.png")
                        print(prof, "toast:", await page.evaluate("() => (document.getElementById('ll-toast')||{}).innerText"))
                        await page.wait_for_timeout(4000)
                        el = await page.query_selector("#bc-mount")
                        if el:
                            await el.screenshot(path=f"shots/{prof}_betcenter_tracked.png")
                await page.evaluate("setTeamTab('trends')")
                await page.wait_for_timeout(12000)
                await page.screenshot(path=f"shots/{prof}_{sp}_trends.png", full_page=True)
                print(prof, sp, "TRENDS:\n", (await page.evaluate("() => (document.querySelector('.tr-wrap')||document.getElementById('detail')).innerText.slice(0,1500)")))
                await page.evaluate("setTeamTab('prediction')")
                await page.evaluate("goBack()")
                await page.wait_for_timeout(1500)
            await page.evaluate("openBets()")
            await page.wait_for_timeout(6000)
            await page.screenshot(path=f"shots/{prof}_tracker.png", full_page=prof == "phone")
            print(prof, "TRACKER:", (await page.inner_text("#list"))[:900])
            await page.evaluate("openPlays()")
            await page.wait_for_timeout(9000)
            await page.screenshot(path=f"shots/{prof}_plays.png", full_page=prof == "phone")
            print(prof, "tail buttons:", await page.evaluate("() => document.querySelectorAll('.pl-tail').length"))
            # clean up: remove what this run tracked so community counts stay real
            n = await page.evaluate("""async () => { const d = await apiTrack('GET','/api/track'); let n=0;
              for (const b of d.bets) { await apiTrack('DELETE','/api/track/'+b.id); n++; } return n; }""")
            print(prof, "removed test bets:", n)
            print(prof, "errors", errs[:5])
            await ctx.close()
        await b.close()


asyncio.run(main())
