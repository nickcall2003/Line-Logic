import asyncio, os, time, json, re, httpx
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=90)
for _ in range(50):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 1500: break
    except Exception: pass
    time.sleep(10)
time.sleep(45)
for u in ["/how-the-model-works", "/track-record", "/methodology"]:
    r = c.get(S + u, follow_redirects=False); print(u, r.status_code, r.headers.get("location"))
for u in ["/picks", "/how-it-works", "/nba-predictions", "/api/writeups/today", "/api/parlays", "/api/news/nba", "/api/parlays/record"]:
    ts = []
    for _ in range(3):
        t = time.time(); r = c.get(S + u); ts.append(time.time() - t)
    print(f"{u:28s} {r.status_code} " + " / ".join(f"{x:.2f}" for x in ts))
ufc = c.get(S + "/api/ufc/games").json()["games"]
print("ufc times:", sorted(set((g["event_time"], g["is_main"]) for g in ufc)))
uref = [g for g in ufc if g["is_main"]][0]["id"]
_n = c.get(S + "/api/nhl/games").json(); nhl = _n if isinstance(_n, list) else _n["games"]
for g in nhl[:4]:
    w = c.get(S + f"/api/writeup/nhl/{g['id']}?refresh=1").json()
    print("nhl wu:", g["away"].get("abbr"), "@", g["home"].get("abbr"), "|", (w.get("head") or {}).get("headline"), "|", (w.get("pick") or {}).get("pick"))
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        for name, path in (("results", "/#results"), ("mlb", "/#mlb"), ("golf", "/#golf"), ("tennis", "/#tennis"), ("ncaab", "/#ncaab"),
                           ("wncaab", "/#wncaab"), ("ncaaf", "/#ncaaf"), ("ufcgame", f"/#game-ufc-{uref}"), ("writeups", "/#writeups"), ("parlays", None)):
            ctx = await b.new_context(**dict(pw.devices["iPhone 13"], device_scale_factor=1), timezone_id="America/Chicago")
            await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
            p = await ctx.new_page(); errs = []; bad = []
            p.on("pageerror", lambda e: errs.append(str(e)[:200]))
            p.on("console", lambda m: errs.append(m.text[:200]) if m.type == "error" else None)
            p.on("response", lambda r: bad.append(f"{r.status} {r.url.split('.com')[1][:80]}") if "thelinelogic.com" in r.url and r.status >= 400 else None)
            await p.goto(S + (path or "/"), wait_until="domcontentloaded")
            if name == "parlays":
                await p.wait_for_timeout(2500); await p.evaluate("selectMenu(document.querySelector('.menu-item[data-view=\"parlays\"]'))")
            await p.wait_for_timeout(9000)
            tag = await p.evaluate("(document.getElementById('sport-tag')||{}).textContent")
            v = await p.evaluate("view")
            txt = (await p.evaluate("(view==='sport'||view==='results'||view==='writeup'||view==='parlays'?document.getElementById(detailId?'detail':'list'):document.getElementById('home')).innerText"))[:230].replace("\n", " / ")
            print(f"[{name}] view={v} tag={tag} detail={await p.evaluate('detailId')} | {txt}")
            if errs or bad: print("   errs", errs[:4], "bad", bad[:4])
            await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
            await p.screenshot(path=f"shots/a2_{name}.png")
            await ctx.close()
        await b.close()
asyncio.run(main())
