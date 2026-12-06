"""shot_v43.py — phone captures: closing-line board (spreads + props tab), changelog v4.3, a game with an injury hold."""
import asyncio
import json
import os
import urllib.request

from playwright.async_api import async_playwright

SITE = "https://www.thelinelogic.com"


def holds():
    out = []
    for sp in ("nba", "ncaab", "nfl"):
        d = None
        for _ in range(4):
            try:
                d = json.load(urllib.request.urlopen(f"{SITE}/api/{sp}/games", timeout=60))
                break
            except Exception as e:
                print("retry", sp, e)
                import time; time.sleep(20)
        try:
            for g in (d.get("games") if isinstance(d, dict) else d) or []:
                if g.get("injury_hold") and g.get("status") == "scheduled":
                    out.append((sp, g.get("id"), [x.get("name") for x in g["injury_hold"]]))
        except Exception as e:
            print("games", sp, e)
    return out


async def main():
    os.makedirs("shots", exist_ok=True)
    h = holds()
    print("injury holds on scheduled games:", len(h), h[:6])
    async with async_playwright() as p:
        b = await p.chromium.launch()
        ctx = await b.new_context(**p.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        page = await ctx.new_page()
        errs = []
        page.on("pageerror", lambda e: errs.append(str(e)[:200]))
        for _ in range(4):
            await page.goto(SITE, wait_until="networkidle", timeout=90000)
            try:
                await page.wait_for_function("() => typeof fillClv === 'function'", timeout=30000)
                break
            except Exception:
                print("page not ready, retrying")
        await page.add_style_tag(content="#ll-chat-fab{display:none!important}")
        print("version:", await page.evaluate("MODEL_VERSION"), await page.inner_text("#build-tag"))
        await page.evaluate("openRecord()")
        await page.wait_for_timeout(9000)
        el = await page.query_selector("#rec-clv .cl-wrap")
        if el:
            await el.scroll_into_view_if_needed()
            await el.screenshot(path="shots/clv_spreads.png")
            print("SPREADS:", (await el.inner_text())[:900])
            await page.evaluate("setClvMk('moneyline')")
            await page.wait_for_timeout(600)
            el = await page.query_selector("#rec-clv .cl-wrap")
            await el.screenshot(path="shots/clv_ml.png")
            print("ML:", (await el.inner_text())[:700])
            await page.evaluate("setClvMk('props')")
            await page.wait_for_timeout(4000)
            el = await page.query_selector("#rec-clv .cl-wrap")
            await el.screenshot(path="shots/clv_props.png")
            print("PROPS:", (await el.inner_text())[:700])
        else:
            print("no clv board")
        if h:
            sp, gid, _ = h[0]
            await page.evaluate(f"setSport('{sp}')")
            await page.wait_for_timeout(9000)
            await page.evaluate("(gid) => openTeamDetail(gid)", str(gid))
            await page.wait_for_timeout(9000)
            el = await page.query_selector(".inj-hold")
            if el:
                await el.scroll_into_view_if_needed()
                box = await el.evaluate_handle("e => e.parentElement")
                await box.as_element().screenshot(path="shots/inj_hold.png")
                print("HOLD:", await el.inner_text())
            else:
                print("no .inj-hold on page")
        print("errors", errs[:5])
        await b.close()


asyncio.run(main())
