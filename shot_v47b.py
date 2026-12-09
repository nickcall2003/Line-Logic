import asyncio, os, time, json, httpx, datetime as dt
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=120)
for _ in range(40):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 900: break
    except Exception: pass
    time.sleep(10)
time.sleep(20)
L = c.get(S + "/api/perf/ledger").json()["rows"]
leads = [(x["lead_min"], x["pick"], x["event_time"], x["posted_at"]) for x in L if x["lead_min"] is not None]
print("ledger leads: min", min(leads)[:3] if leads else None, "negatives", [l for l in leads if l[0] < 0])
print("sample", [(x["pick"], x["event_time"], x["lead_min"]) for x in L[:4]])
gs = c.get(S + "/api/ncaab/games?date=2026-12-09").json()
bad = 0
for g in gs:
    u = dt.datetime.fromisoformat(g["start_ts"].replace("Z", "+00:00")) - dt.timedelta(hours=6)
    want = f"{u.hour % 12 or 12}:{u.minute:02d} {'AM' if u.hour < 12 else 'PM'} CT"
    if g.get("event_time") != want: bad += 1
print("ncaab board times wrong:", bad, "of", len(gs), "e.g.", gs[0]["event_time"], gs[0]["start_ts"])
print("plays today", [(p["pick"], p["event_time"], p["lead_min"]) for p in c.get(S + "/api/plays").json()["plays"]])
ref = gs[5]["id"]
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch(); ctx = await b.new_context(**pw.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        await p.goto(S + f"/#game-ncaab-{ref}-stats", wait_until="domcontentloaded")
        await p.wait_for_selector("#detail .d-tabs", timeout=60000); await p.wait_for_timeout(5000)
        print("active tab:", await p.evaluate("(document.querySelector('#detail .d-tab.active')||{}).textContent"), "rows", await p.evaluate("document.querySelectorAll('#detail .tr-row').length"))
        await p.screenshot(path="shots/v47b_gamelink.png")
        print("errors", errs)
        await b.close()
asyncio.run(main())
