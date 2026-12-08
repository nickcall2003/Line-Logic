"""shot_p1.py — Free Picks vs Today's Plays consistency + new play card."""
import asyncio, json, os, urllib.request
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"
async def main():
    os.makedirs("shots", exist_ok=True)
    fp = json.load(urllib.request.urlopen(S + "/api/picks/free", timeout=60))
    pl = json.load(urllib.request.urlopen(S + "/api/plays", timeout=60))
    posted = {(p["sport"], str(p["ref"])): p for p in pl["plays"]}
    print("free preview:", fp.get("preview"), "locked:", fp.get("locked"))
    for p in fp["picks"]:
        q = posted.get((p["sport"], str(p["id"])))
        print("FREE", p["sport"], p.get("pick"), p.get("market_odds"), "stake", p.get("stake_u"), "official", p.get("official"),
              "| POSTED", (q or {}).get("pick"), (q or {}).get("price"), (q or {}).get("stake_u"), "MATCH" if q and q["pick"] == p.get("pick") else "")
    async with async_playwright() as pw:
        b = await pw.chromium.launch(); ctx = await b.new_context(**pw.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        pg = await ctx.new_page(); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)[:200]))
        for _ in range(4):
            await pg.goto(S, wait_until="networkidle", timeout=90000)
            try: await pg.wait_for_function("() => typeof skeletonHTML === 'function'", timeout=30000); break
            except Exception: print("retry")
        await pg.evaluate("selectMenu(document.querySelector('.menu-item[data-view=\"free\"]'))")
        await pg.wait_for_timeout(9000); await pg.screenshot(path="shots/free.png")
        await pg.evaluate("openPlays()"); await pg.wait_for_timeout(9000)
        card = await pg.query_selector(".pl-card")
        if card: await card.screenshot(path="shots/playcard.png")
        print("errors", errs[:5]); await b.close()
asyncio.run(main())
