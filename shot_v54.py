import asyncio, os, time, json, httpx, re
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=90)
for _ in range(40):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 1200: break
    except Exception: pass
    time.sleep(10)
time.sleep(30)
cards = c.get(S + "/api/ufc/games").json()["games"]
ref = [g for g in cards if g["is_main"]][0]["id"]
NOWD = "Object.defineProperty(Navigator.prototype,'webdriver',{get:()=>false});"
async def fresh(b, pw, seen_intro=True, real=False):
    ctx = await b.new_context(**pw.devices["iPhone 13"], timezone_id="America/Chicago")
    init = "try{localStorage.setItem('ll_cta_hide','1');" + ("localStorage.setItem('ll_seen_intro','1');" if seen_intro else "") + "}catch(e){}"
    await ctx.add_init_script(init + (NOWD if real else ""))
    p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:300]))
    return ctx, p, errs
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx, p, errs = await fresh(b, pw)
        await p.goto(S + f"/#w-ufc-{ref}", wait_until="domcontentloaded"); await p.wait_for_timeout(10000)
        await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
        print("wu view:", await p.evaluate("view"), "| title:", await p.evaluate("(document.querySelector('.wu-title')||{}).innerText"), "| errs", errs)
        await p.screenshot(path="shots/v54_ufc_wu_top.png")
        el = await p.query_selector(".wu-tale")
        if el:
            await el.scroll_into_view_if_needed(); await p.wait_for_timeout(400); await p.screenshot(path="shots/v54_ufc_wu_tale.png")
        await ctx.close()
        ctx, p, errs = await fresh(b, pw)
        await p.goto(S + "/#ufc", wait_until="domcontentloaded"); await p.wait_for_timeout(10000)
        print("ufc board main:", await p.evaluate("[...document.querySelectorAll('#list *')].filter(e=>e.children.length===0&&/Main Event/.test(e.textContent)).map(e=>e.closest('.card,.mlb-card,[class*=card]')?.innerText.split('\\n').slice(0,3).join(' | ')).slice(0,2)"))
        await ctx.close()
        # auto-open: returning visitor (welcome card already seen)
        ctx, p, errs = await fresh(b, pw, seen_intro=True, real=True)
        await p.goto(S + "/", wait_until="domcontentloaded"); await p.wait_for_timeout(3000)
        a = await p.evaluate("!!document.getElementById('lla')"); await p.wait_for_timeout(5000)
        print("returning: sheet at 3s", a, "| at 8s", await p.evaluate("!!document.querySelector('#lla.show')"), "| kind", await p.evaluate("llaEnv().kind"), errs)
        await p.click(".lla-ft .lla-link"); await p.wait_for_timeout(800)
        st = await p.evaluate("localStorage.getItem('ll_app_sheet')"); await p.reload(wait_until="domcontentloaded"); await p.wait_for_timeout(8000)
        print("after Not now:", st, "| reopened on reload:", await p.evaluate("!!document.getElementById('lla')"))
        await ctx.close()
        # auto-open: first visit with the welcome card
        ctx, p, errs = await fresh(b, pw, seen_intro=False, real=True)
        await p.goto(S + "/", wait_until="domcontentloaded"); await p.wait_for_timeout(8000)
        print("first visit at 8s: hero", await p.evaluate("!!document.getElementById('ll-hero')"), "| sheet", await p.evaluate("!!document.getElementById('lla')"))
        if await p.query_selector("#hero-go"):
            await p.click("#hero-go")
        await p.wait_for_timeout(9000)
        print("  9s after closing hero: sheet", await p.evaluate("!!document.getElementById('lla')"))
        await p.wait_for_timeout(13000)
        print("  22s after closing hero: sheet", await p.evaluate("!!document.querySelector('#lla.show')"), errs)
        await ctx.close()
        await b.close()
asyncio.run(main())
