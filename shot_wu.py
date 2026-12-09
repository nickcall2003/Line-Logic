import asyncio, os, httpx, re
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"
c = httpx.Client(timeout=120)
t = c.get(S + "/api/writeups/today?date=2026-12-08").json()
print("TODAY", len(t.get("writeups", [])), [(w["sport"], w["ref"], w["pick"], w["ready"]) for w in t.get("writeups", [])][:10])
d = c.get(S + "/api/writeup/ncaab/401906764").json()
print("ERR", d.get("error"))
print("RESULT", d.get("result"), "pregame", d.get("pregame"), "frozen", d.get("frozen"))
for s in d.get("sections", []):
    print("##", s["title"])
    for p in s.get("paras") or []:
        print("  ", p[:600])
    for b in s.get("bullets") or []:
        print("   -", b[:300])
pg = c.get(S + "/picks/ncaab/401906764")
print("SEO", pg.status_code, re.search(r"<title>(.*?)</title>", pg.text).group(1) if "<title>" in pg.text else "")
print("PICKS", c.get(S + "/picks").status_code, "SITEMAP has picks:", "/picks/" in c.get(S + "/sitemap.xml").text)
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context(**pw.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        await p.goto(S + "/#w-ncaab-401906764", wait_until="networkidle", timeout=90000)
        await p.wait_for_timeout(9000)
        await p.screenshot(path="shots/wu_m_full.png", full_page=True)
        print("SPA view:", await p.evaluate("view"), "has article:", await p.evaluate("!!document.querySelector('.wu')"))
        await p.evaluate("openPlays()"); await p.wait_for_timeout(7000)
        print("card buttons:", await p.evaluate("document.querySelectorAll('.pl-wu-btn').length"))
        await p.evaluate("openWriteups()"); await p.wait_for_timeout(5000)
        await p.screenshot(path="shots/wu_m_list.png")
        print("errors", errs[:5])
        p2 = await (await b.new_context(**pw.devices["iPhone 13"])).new_page()
        await p2.goto(S + "/picks/ncaab/401906764", wait_until="networkidle"); await p2.screenshot(path="shots/wu_seo.png")
        await b.close()
asyncio.run(main())
