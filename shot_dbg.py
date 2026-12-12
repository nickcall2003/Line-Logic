import asyncio, os, time, httpx
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=90)
for _ in range(50):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 1500: break
    except Exception: pass
    time.sleep(10)
time.sleep(30)
async def run(free):
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context(**pw.devices["iPhone 13"], timezone_id="America/Chicago")
        if free: await ctx.add_cookies([{"name": "ll_view", "value": "free", "url": S}])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('lla_seen','9');}catch(e){}")
        p = await ctx.new_page(); msgs = []
        p.on("pageerror", lambda e: msgs.append("PAGEERR " + str(e)[:300]))
        p.on("console", lambda m: msgs.append(m.type + " " + m.text[:300]) if m.type in ("error", "warning") else None)
        reqs = {}
        p.on("requestfinished", lambda r: reqs.__setitem__(r.url.split(S)[-1][:70], "ok"))
        p.on("requestfailed", lambda r: reqs.__setitem__(r.url.split(S)[-1][:70], "FAIL " + str(r.failure)))
        for h in ("#ncaab", "#writeups", "#plays"):
            await p.goto("about:blank"); t0 = time.time()
            await p.goto(S + "/" + h, wait_until="domcontentloaded"); await p.wait_for_timeout(20000)
            n = await p.evaluate("document.querySelectorAll('#list .card, #list .wu-item, #list .pl-card').length")
            sk = await p.evaluate("document.querySelectorAll('#list .skel-card, #list .skel').length")
            print(("FREE " if free else "FULL ") + h, "| cards", n, "| skeletons", sk)
        api = {k: v for k, v in reqs.items() if "/api/" in k}
        print("  api:", api)
        print("  msgs:", msgs[:12])
        os.makedirs("shots", exist_ok=True); await p.screenshot(path=f"shots/dbg_{'free' if free else 'full'}.png")
        await b.close()
asyncio.run(run(True)); asyncio.run(run(False))
