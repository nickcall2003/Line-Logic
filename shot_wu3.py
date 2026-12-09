import asyncio, os, httpx, time
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=180)
for _ in range(30):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 600: break
    except Exception: pass
    time.sleep(10)
rows = c.get(S + "/api/writeups/today").json().get("writeups", [])
pick = None
for r in rows:
    d = c.get(f"{S}/api/writeup/{r['sport']}/{r['ref']}?refresh=1").json()
    print(r["pick"], "|", (d.get("head") or {}).get("headline"), "| warn", d.get("warnings"))
    if "Hampshire" in r["pick"]: pick = r
pick = pick or (rows[0] if rows else None)
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context(**pw.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        await p.goto(S + f"/#w-{pick['sport']}-{pick['ref']}", wait_until="networkidle", timeout=90000)
        await p.wait_for_timeout(9000)
        await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
        el = await p.query_selector("article.wu")
        if el: await el.screenshot(path="shots/wu_v2.png")
        await p.evaluate("goHome&&goHome()"); await p.wait_for_timeout(5000)
        hb = await p.query_selector(".hh-wubtn")
        print("home button:", bool(hb))
        await p.evaluate("openPlays()"); await p.wait_for_timeout(8000)
        cards = await p.query_selector_all(".pl-wu")
        print("card banners:", len(cards))
        if cards: 
            card = await cards[0].evaluate_handle("e=>e.closest('.pl-card')||e.parentElement")
            await card.as_element().screenshot(path="shots/wu_card.png")
        print("errors", errs[:5])
        await b.close()
asyncio.run(main())
