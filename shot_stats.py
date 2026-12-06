"""shot_stats.py — Stats tab + neutral-site line live: API checks and phone captures."""
import asyncio
import json
import os

from playwright.async_api import async_playwright


async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as p:
        b = await p.chromium.launch()
        ctx = await b.new_context(**p.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        page = await ctx.new_page()
        errs = []
        page.on("pageerror", lambda e: errs.append(str(e)[:200]))
        await page.goto("https://www.thelinelogic.com", wait_until="networkidle", timeout=90000)
        await page.wait_for_function("() => typeof statsHTML === 'function'", timeout=30000)
        await page.add_style_tag(content="#ll-chat-fab{display:none!important}")
        for sp in ("ncaab", "nfl", "nba", "nhl"):
            info = await page.evaluate("""async (sp) => {
              const ymd = new Date().toLocaleDateString('en-CA', {timeZone: 'America/Chicago'});
              let g = await (await fetch((sp==='nhl'?'/api/nhl/games':'/api/'+sp+'/games')+'?date='+ymd)).json(); if (g.games) g = g.games;
              const neu = g.filter(x => x.neutral);
              const one = g.find(x => x.status !== 'finished') || g[0];
              let mu = null;
              if (one) mu = await (await fetch('/api/'+sp+'/matchup?home='+one.home.team_id+'&away='+one.away.team_id)).json();
              return {n: g.length, neutral: neu.slice(0,4).map(x => [x.away.abbr+'@'+x.home.abbr, x.site, x.site_edge]),
                      game: one && (one.away.abbr+'@'+one.home.abbr), ranked: mu && mu.ranked, rows: mu && (mu.rows||[]).length, err: mu && mu.error};
            }""", sp)
            print(sp, json.dumps(info)[:1500])
        await page.evaluate("setSport('nfl')")
        await page.wait_for_timeout(10000)
        await page.evaluate("""() => { const cs=[...document.querySelectorAll('#list .card')]; const c = cs.find(c => !/Final/.test(c.innerText)) || cs[0]; if (c) c.click(); }""")
        await page.wait_for_timeout(8000)
        await page.evaluate("setTeamTab('stats')")
        await page.wait_for_timeout(9000)
        el = await page.query_selector(".tr-wrap")
        if el:
            await el.screenshot(path="shots/stats_nfl.png")
            print("NFL STATS:", (await el.inner_text())[:900])
        await page.evaluate("goBack()")
        await page.wait_for_timeout(1500)
        await page.evaluate("setSport('ncaab')")
        await page.wait_for_timeout(12000)
        ok = await page.evaluate("""() => { const cs=[...document.querySelectorAll('#list .card')]; const c = cs.find(c => /neutral/.test(c.innerText)); if (c) { c.click(); return c.querySelector('.tourn') && c.querySelector('.tourn').innerText; } return null; }""")
        print("neutral card:", ok)
        if ok:
            await page.wait_for_timeout(8000)
            await page.screenshot(path="shots/neutral_detail.png")
            print("site line:", await page.evaluate("() => (document.querySelector('.d-site')||{}).innerText"))
        print("errors", errs[:5])
        await b.close()


asyncio.run(main())
