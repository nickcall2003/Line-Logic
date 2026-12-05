"""
screenshot_site.py — phone-width screenshots of the live site's key views, for
UX review. Runs on GitHub Actions (Run analysis script) and saves PNGs to
./shots, which the workflow uploads as an artifact.
"""
import asyncio
import os
import sys

from playwright.async_api import async_playwright

BASE = os.environ.get("SITE", "https://www.thelinelogic.com")
VIEWS = [
    ("01_home", "", None),
    ("02_track_record", "", "openRecord()"),
    ("03_best_bets", "", "openPicks('best')"),
    ("04_free_picks", "", "openPicks('free')"),
    ("05_ncaab_board", "", "setSport('ncaab')"),
    ("06_nba_board", "", "setSport('nba')"),
    ("07_ats_log", "", "openATSLog()"),
    ("08_plays", "", "openPlays()"),
    ("09_soccer", "", "setSport('soccer')"),
]


async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as p:
        b = await p.chromium.launch()
        ctx = await b.new_context(**p.devices["iPhone 13"])
        # returning-visitor state: no intro modal, no CTA bar, no SW cache
        await ctx.add_init_script("""try{localStorage.setItem('ll_seen_intro','1');
            localStorage.setItem('ll_cta_hide','1');}catch(e){}""")
        await ctx.route("**/sw.js", lambda r: r.abort())
        page = await ctx.new_page()
        errs = []
        page.on("pageerror", lambda e: errs.append(str(e)))
        for name, path, js in VIEWS:
            try:
                await page.goto(BASE + path, wait_until="networkidle", timeout=90000)
                await page.wait_for_timeout(2500)
                # dismiss first-visit modal if present
                await page.evaluate("""() => { document.querySelectorAll('.welcome,.wm-wrap,.modal,.onb')
                    .forEach(e => e.remove()); }""")
                await page.wait_for_timeout(3000)       # let the records load
                if js:
                    await page.wait_for_function("() => typeof openPicks === 'function' && typeof openPlays === 'function'", timeout=30000)
                    await page.evaluate(js)
                    await page.wait_for_timeout(12000)
                await page.screenshot(path=f"shots/{name}.png", full_page=False)
                await page.evaluate("() => window.scrollTo(0, 800)")
                await page.wait_for_timeout(500)
                await page.screenshot(path=f"shots/{name}_b.png", full_page=False)
                ow = await page.evaluate("() => [document.documentElement.scrollWidth, window.innerWidth]")
                if ow[0] > ow[1] + 2:
                    wide = await page.evaluate("""() => { const W = window.innerWidth, out = [];
                        document.querySelectorAll('body *').forEach(e => { const r = e.getBoundingClientRect();
                          if (r.right > W + 2 && r.width > 0 && out.length < 8)
                            out.push((e.className || e.tagName) + ' ' + Math.round(r.right)); });
                        return out; }""")
                    print("OVERFLOW", name, ow, wide)
                txt = await page.evaluate("() => document.body.innerText.slice(0, 2500)")
                with open(f"shots/{name}.txt", "w") as f:
                    f.write(txt)
                print("shot", name)
            except Exception as e:
                print("FAILED", name, e)
        print("page errors:", errs[:10])
        await b.close()


if __name__ == "__main__":
    asyncio.run(main())
