import asyncio, os, time, httpx
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=90)
for _ in range(50):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 1500: break
    except Exception: pass
    time.sleep(10)
time.sleep(40)
gs = c.get(S + "/api/ncaab/games").json(); gs = gs if isinstance(gs, list) else gs["games"]
for g in gs:
    a = g.get("ats_pick") or {}; n = a.get("now") or {}
    print(g["away"]["abbr"], "@", g["home"]["abbr"], "| model", g.get("exp_margin"), "| line", (g.get("odds") or {}).get("spread_home"),
          "| pick", n.get("abbr") or a.get("abbr"), n.get("line_str") or a.get("line_str"), n.get("cover_prob") or a.get("cover_prob"), "| fav_damped", n.get("fav_damped", a.get("fav_damped")))
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context(**pw.devices["iPhone 13"], timezone_id="America/Chicago")
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        await p.goto(S + "/#ncaab", wait_until="domcontentloaded"); await p.wait_for_timeout(10000)
        await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
        print("awaiting market cards:", await p.evaluate("[...document.querySelectorAll('#list .card')].filter(e=>/Awaiting market/.test(e.innerText)).length"), "of", await p.evaluate("document.querySelectorAll('#list .card').length"), errs)
        el = await p.query_selector("#list .card:has(.ats-why)")
        if el:
            await el.screenshot(path="shots/ncaab_card.png")
        await b.close()
asyncio.run(main())
