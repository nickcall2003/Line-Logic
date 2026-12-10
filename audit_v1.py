"""Site-wide audit: every view on phone (and key ones on desktop). Logs page
errors, console errors, failed (>=400) and slow (>2.5 s) requests, empty
states, and saves contact sheets of screenshots."""
import asyncio, os, time, json, re, statistics, httpx
from playwright.async_api import async_playwright
from PIL import Image
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=90, follow_redirects=True)
for _ in range(50):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 1500: break
    except Exception: pass
    time.sleep(10)
time.sleep(45)
os.makedirs("shots", exist_ok=True)
# ---------- server pages + API latency
print("== server pages")
for u in ["/", "/picks", "/picks/ncaab", "/picks/nba", "/picks/ufc", "/how-it-works", "/model-track-record", "/weekly-recap",
          "/nba-predictions", "/college-basketball-predictions", "/nfl-predictions", "/nhl-predictions", "/sitemap.xml", "/robots.txt",
          "/manifest.json", "/sw.js", "/og-image.png", "/how-the-model-works", "/nba-player-props"]:
    t = time.time(); r = c.get(S + u); dt_ = time.time() - t
    flag = "" if r.status_code == 200 and dt_ < 1.5 else "  <-- CHECK"
    print(f"{u:34s} {r.status_code} {dt_:.2f}s {len(r.content)//1024}KB{flag}")
print("== api latency (3 runs: cold/warm/warm)")
API = ["/api/plays", "/api/plays/recent?days=30", "/api/results/recent?days=7", "/api/perf/summary", "/api/ncaab/games", "/api/nba/games",
       "/api/nhl/games", "/api/nfl/games", "/api/wncaab/games", "/api/ufc/games", "/api/soccer/games", "/api/matches", "/api/accuracy",
       "/api/writeups/today", "/api/free-picks", "/api/best-bets", "/api/live/scores", "/api/ladder", "/api/clv/board", "/api/props/hub",
       "/api/news", "/api/tennis/tours", "/api/edges/wagers"]
for u in API:
    ts = []; st = None; n = None
    for _ in range(3):
        t = time.time()
        try:
            r = c.get(S + u); st = r.status_code; n = len(r.content)
        except Exception as e:
            st = "ERR"
        ts.append(time.time() - t)
    flag = "" if st == 200 and max(ts[1:]) < 1.0 else "  <-- CHECK"
    print(f"{u:34s} {st} {' / '.join(f'{x:.2f}' for x in ts)}s {(n or 0)//1024}KB{flag}")

VIEWS = [("home", "/"), ("plays", "/#plays"), ("free", "/#free"), ("best", "/#best"), ("results", "/#results"), ("record", "/#record"),
         ("writeups", "/#writeups"), ("tracker", "/#tracker"), ("verify", "/#verify"), ("props", "/#props"),
         ("nba", "/#nba"), ("ncaab", "/#ncaab"), ("wncaab", "/#wncaab"), ("nfl", "/#nfl"), ("ncaaf", "/#ncaaf"), ("nhl", "/#nhl"),
         ("mlb", "/#mlb"), ("tennis", "/#tennis"), ("soccer", "/#soccer"), ("ufc", "/#ufc"), ("golf", "/#golf"), ("ncaabb", "/#ncaabb")]
MENU = ["ladder", "parlays", "news", "statsheets", "stocks", "wintotals", "atslog", "moves", "myboard", "transparency", "promote", "help"]
report = []
async def visit(b, pw, name, path=None, menu=None, desktop=False, detail=False):
    kw = dict(viewport={"width": 1280, "height": 860}) if desktop else dict(**pw.devices["iPhone 13"])
    kw["timezone_id"] = "America/Chicago"
    if not desktop: kw["device_scale_factor"] = 1
    ctx = await b.new_context(**kw)
    await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
    p = await ctx.new_page()
    errs, cons, bad, slow, starts = [], [], [], [], {}
    p.on("pageerror", lambda e: errs.append(str(e)[:220]))
    p.on("console", lambda m: cons.append(m.text[:220]) if m.type == "error" else None)
    p.on("request", lambda rq: starts.__setitem__(rq.url, time.time()))
    def _resp(r):
        u = r.url
        if "thelinelogic.com" in u:
            d = time.time() - starts.get(u, time.time())
            if r.status >= 400: bad.append(f"{r.status} {u.split('.com')[1][:90]}")
            elif d > 2.5 and "/ws/" not in u: slow.append(f"{d:.1f}s {u.split('.com')[1][:90]}")
    p.on("response", _resp)
    p.on("requestfailed", lambda rq: bad.append(f"FAILED {rq.url.split('.com')[-1][:90]} {rq.failure}") if "thelinelogic.com" in rq.url and "/ws/" not in rq.url else None)
    t0 = time.time()
    try:
        await p.goto(S + (path or "/"), wait_until="domcontentloaded", timeout=45000)
        if menu:
            await p.wait_for_timeout(2500)
            await p.evaluate(f"selectMenu(document.querySelector('.menu-item[data-view=\"{menu}\"]'))")
        await p.wait_for_timeout(9000)
        if detail:
            card = await p.query_selector("#list .card, #list .mlb-card, #list [onclick*='open']")
            if card:
                await card.click(); await p.wait_for_timeout(8000)
            else:
                name += "(no card)"
        await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
        txt = (await p.evaluate("(document.getElementById('list')||document.body).innerText"))[:260].replace("\n", " / ")
        empty = await p.evaluate("!!document.querySelector('.empty,.rempty,.pl-empty')")
        hw = await p.evaluate("document.documentElement.scrollWidth>window.innerWidth+2")
        fn = f"shots/a_{'d_' if desktop else ''}{name.replace('/', '_')}.png"
        await p.screenshot(path=fn, full_page=False)
        report.append((name, fn))
        print(f"\n[{name}]{' DESKTOP' if desktop else ''} {time.time()-t0:.0f}s view={await p.evaluate('typeof view!==\"undefined\"?view:\"?\"')} emptystate={empty} hscroll={hw}")
        print("   text:", txt[:240])
        for k, v in (("PAGEERR", errs), ("CONSOLE", cons), ("BAD", bad), ("SLOW", slow)):
            if v: print(f"   {k}:", sorted(set(v))[:6])
    except Exception as e:
        print(f"\n[{name}] FAILED {e}")
    await ctx.close()
async def main():
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        for n, pth in VIEWS: await visit(b, pw, n, pth)
        for m in MENU: await visit(b, pw, "menu-" + m, "/", menu=m)
        for sp in ("nba", "ncaab", "nhl", "nfl", "ufc", "soccer", "tennis"): await visit(b, pw, f"detail-{sp}", f"/#{sp}", detail=True)
        for n, pth in (("home", "/"), ("plays", "/#plays"), ("record", "/#record"), ("ncaab", "/#ncaab")): await visit(b, pw, n, pth, desktop=True)
        await b.close()
    # contact sheets, 6 phone shots each
    ph = [f for n, f in report if "/a_d_" not in f]
    for i in range(0, len(ph), 6):
        ims = [Image.open(f).convert("RGB").resize((390, 844)) for f in ph[i:i+6]]
        sheet = Image.new("RGB", (390 * 3 + 20, 844 * 2 + 10), (40, 40, 40))
        for j, im in enumerate(ims): sheet.paste(im, ((j % 3) * 400, (j // 3) * 854))
        sheet.save(f"shots/sheet_{i//6:02d}.png"); print("sheet", i // 6, [os.path.basename(x) for x in ph[i:i+6]])
asyncio.run(main())
