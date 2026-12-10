import asyncio, os, time, json, httpx
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=60)
for _ in range(40):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 1200: break
    except Exception: pass
    time.sleep(10)
time.sleep(40)
r = c.get("https://thelinelogic.com/picks/ncaab", follow_redirects=True)
print("apex deep link ->", r.status_code, r.url, [h.headers.get("location") for h in r.history])
m = c.get(S + "/manifest.json").json(); print("manifest:", m.get("id"), m.get("orientation"), [x["url"] for x in m.get("shortcuts", [])])
print("prefs unknown:", c.post(S + "/api/push/prefs", json={"endpoint": "https://x.invalid/1"}).status_code)
print("push stats:", c.get(S + "/api/push/stats").json())
print("plays:", [(p["pick"], p["result"]) for p in c.get(S + "/api/plays").json()["plays"]])
UA = {
 "iphone-safari": ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Mobile/15E148 Safari/604.1", True),
 "iphone-chrome": ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/131.0.6778.73 Mobile/15E148 Safari/604.1", True),
 "iphone-instagram": ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 Instagram 360.0.0.30.109 (iPhone15,2; iOS 18_6; en_US)", True),
 "android-chrome": ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36", True),
 "android-samsung": ("Mozilla/5.0 (Linux; Android 14; SM-S921U) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/26.0 Chrome/122.0.0.0 Mobile Safari/537.36", True),
 "desktop-chrome": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36", False),
 "mac-safari": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Safari/605.1.15", False),
}
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        for name, (ua, mob) in UA.items():
            kw = dict(user_agent=ua, viewport={"width": 390, "height": 844} if mob else {"width": 1280, "height": 820},
                      device_scale_factor=2 if mob else 1, is_mobile=mob and "Android" in ua, has_touch=mob)
            ctx = await b.new_context(**kw)
            await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
            if "iPhone" in ua:
                await ctx.add_init_script("try{Object.defineProperty(navigator,'maxTouchPoints',{get:()=>5});delete window.PushManager;}catch(e){}")
            p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
            await p.goto(S + "/#app", wait_until="domcontentloaded")
            try:
                await p.wait_for_selector("#lla.show .lla-h", timeout=30000)
            except Exception as e:
                print(name, "sheet did not open", errs); await ctx.close(); continue
            await p.wait_for_timeout(1500)
            env = await p.evaluate("llaEnv().kind")
            txt = (await p.evaluate("document.querySelector('#lla .lla-in').innerText")).replace("\n", " / ")
            print(f"{name}: kind={env} | {txt[:420]} | errs={errs}")
            await p.screenshot(path=f"shots/v51_{name}.png")
            await ctx.close()
        # home button + menu item on iPhone, auto-open suppressed for automation
        ctx = await b.new_context(**pw.devices["iPhone 13"]); p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        await p.goto(S + "/", wait_until="domcontentloaded"); await p.wait_for_timeout(9000)
        print("home install button:", await p.evaluate("(document.querySelector('.install-btn')||{}).innerText"), "| auto sheet:", await p.evaluate("!!document.getElementById('lla')"), "| menu item:", await p.evaluate("!!document.querySelector('.menu-getapp')"), errs)
        # Today's Plays tracker on finished games
        await p.goto(S + "/#plays", wait_until="domcontentloaded"); await p.wait_for_timeout(16000)
        print("plays cards", await p.evaluate("document.querySelectorAll('.pl-card').length"), "| with tracker", await p.evaluate("document.querySelectorAll('.pl-card .lv-sw').length"),
              "| tracker texts", await p.evaluate("[...document.querySelectorAll('.pl-card .lv-sw')].map(e=>e.innerText.replace(/\\n/g,' / ')).slice(0,5)"))
        el = await p.query_selector(".pl-card .lv-sw")
        if el:
            card = await el.evaluate_handle("e=>e.closest('.pl-card')"); await card.as_element().screenshot(path="shots/v51_tracker_card.png")
        await p.screenshot(path="shots/v51_plays.png", full_page=False)
        print("errors:", errs)
        await b.close()
asyncio.run(main())
