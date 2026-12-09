"""v47: public game previews, hubs, share images, sitemap, IndexNow."""
import asyncio, os, re, json, time, httpx
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=120, follow_redirects=True)
os.makedirs("shots", exist_ok=True)
def t(p):
    t0 = time.time(); r = c.get(S + p); return r, round(time.time() - t0, 2)
r, s_ = t("/picks"); h = r.text
print("/picks", r.status_code, s_, re.findall(r"<title>(.*?)</title>", h), "items", h.count('class="pv-tag'))
links = re.findall(r'href="(/picks/[a-z]+/[0-9A-Za-z_-]+/[^"]+)"', h)
print("sample links", links[:3], len(links))
r, s_ = t("/picks/ncaab"); print("/picks/ncaab", r.status_code, s_, re.findall(r"<title>(.*?)</title>", r.text), r.text.count('class="pv-tag'))
lean = next((l for l in re.findall(r'<a href="(/picks/ncaab/[^"]+)"><span class="pv-tag t-(?:lean|pass|prev)', r.text)), None)
play = next((l for l in re.findall(r'<a href="(/picks/ncaab/[^"]+)"><span class="pv-tag t-play', r.text)), None)
for nm, l in (("play", play), ("lean", lean)):
    if not l: print(nm, "none"); continue
    r2, s2 = t(l); p = r2.text
    print(nm, l, r2.status_code, s2)
    print("  title", re.findall(r"<title>(.*?)</title>", p), "\n  desc", re.findall(r'name="description" content="([^"]*)"', p)[:1])
    og = re.findall(r'og:image" content="([^"]+)', p)[0]; print("  og", og, "canon", re.findall(r'canonical" href="([^"]+)', p))
    ld = json.loads(re.findall(r'<script type="application/ld\+json">(.*?)</script>', p, re.S)[0]); print("  ld types", [g["@type"] for g in ld.get("@graph", [])])
    t0 = time.time(); ri = c.get(og); print("  og image", ri.status_code, ri.headers.get("content-type"), len(ri.content), round(time.time() - t0, 2))
    open(f"shots/og_{nm}.png", "wb").write(ri.content)
sm = c.get(S + "/sitemap.xml").text; print("sitemap urls", sm.count("<loc>"), "previews", sm.count("/picks/"), "lastmod", sm.count("<lastmod>"))
print("indexnow key", c.get(S + "/8f3c1a6e2b9d4f70a5c7e1d3b6f9a248.txt").text)
print("sport page block", "game previews" in c.get(S + "/college-basketball-predictions").text)
w = c.get(S + "/api/writeups/today").json(); print("api writeups", len(w["writeups"]), "others", len(w.get("others", [])))
async def main():
    async with async_playwright() as pw:
        b = await pw.chromium.launch(); ctx = await b.new_context(**pw.devices["iPhone 13"])
        await ctx.route("**/sw.js", lambda r: r.abort())
        p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        await p.goto(S + "/picks", wait_until="networkidle"); await p.screenshot(path="shots/v47_picks.png")
        if lean:
            await p.goto(S + lean, wait_until="networkidle"); await p.screenshot(path="shots/v47_preview.png")
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await p.goto(S + "/#writeups", wait_until="domcontentloaded"); await p.wait_for_selector(".wu-item", timeout=60000); await p.wait_for_timeout(1500)
        print("spa writeups items", await p.evaluate("document.querySelectorAll('.wu-item').length"), "others", await p.evaluate("document.querySelectorAll('.wu-other').length"))
        await p.screenshot(path="shots/v47_spa_writeups.png")
        print("errors", errs)
        await b.close()
asyncio.run(main())
