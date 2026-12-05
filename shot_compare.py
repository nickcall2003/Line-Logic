"""
shot_compare.py — design review captures: competitor sites + our key views,
phone (iPhone 13) and desktop (1440x900). Top-of-page and a tall capture (capped
at 6000px). Outputs to ./shots. Run via Actions -> Run analysis script
(packages: playwright). Optional arg: "ours" or "theirs" for one half only.
"""
import asyncio
import os
import sys

from playwright.async_api import async_playwright

THEIRS = [
    ("sportsaipro", "https://www.sportsai-pro.com/en"),
    ("statsniper", "https://statsniper.com/"),
    ("snapp", "https://www.trysnapp.ai/ai-models"),
    ("propsbot", "https://propsbot.ai/sports-betting-model/"),
    ("theover", "https://theover.ai/"),
    ("sportai", "https://sportai.com/"),
]
SITE = "https://www.thelinelogic.com"
OURS = [("home", "openHome()"), ("plays", "openPlays()"), ("record", "openRecord()"),
        ("board_nba", "setSport('nba')"), ("board_ncaab", "setSport('ncaab')"),
        ("board_nfl", "setSport('nfl')"), ("free", "openPicks('free')"),
        ("transparency", "openTransparency()")]
ONLY = sys.argv[1] if len(sys.argv) > 1 else ""


async def tall(page, path):
    h = await page.evaluate("() => Math.min(document.documentElement.scrollHeight, 6000)")
    vw = page.viewport_size or {"width": 390}
    await page.set_viewport_size({"width": vw["width"], "height": max(vw["height"], 400)})
    await page.screenshot(path=path, full_page=True, clip={"x": 0, "y": 0, "width": vw["width"], "height": h})


async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as p:
        b = await p.chromium.launch()
        profiles = [("phone", dict(p.devices["iPhone 13"])),
                    ("desk", {"viewport": {"width": 1440, "height": 900}, "device_scale_factor": 1})]
        for prof, kw in profiles:
            if ONLY in ("", "theirs"):
                for name, url in THEIRS:
                    ctx = await b.new_context(**kw)
                    page = await ctx.new_page()
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                        await page.wait_for_timeout(7000)
                        await page.screenshot(path=f"shots/{prof}_{name}_top.png")
                        await tall(page, f"shots/{prof}_{name}_tall.png")
                        txt = await page.evaluate("() => document.body.innerText.slice(0, 4000)")
                        with open(f"shots/{prof}_{name}.txt", "w") as f:
                            f.write(txt)
                        print("ok", prof, name)
                    except Exception as e:
                        print("fail", prof, name, str(e)[:150])
                    await ctx.close()
            if ONLY in ("", "ours"):
                ctx = await b.new_context(**kw)
                await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
                await ctx.route("**/sw.js", lambda r: r.abort())
                page = await ctx.new_page()
                for attempt in range(5):
                    try:
                        await page.goto(SITE, wait_until="networkidle", timeout=90000)
                        await page.wait_for_function("() => typeof openPlays === 'function'", timeout=30000)
                        break
                    except Exception as e:
                        print("load retry", attempt, str(e)[:80])
                        await page.wait_for_timeout(15000)
                await page.wait_for_timeout(5000)
                await page.screenshot(path=f"shots/{prof}_ours_landing_top.png")
                for name, js in OURS:
                    try:
                        await page.evaluate(js)
                        await page.wait_for_timeout(9000)
                        await page.screenshot(path=f"shots/{prof}_ours_{name}_top.png")
                        await tall(page, f"shots/{prof}_ours_{name}_tall.png")
                        print("ok ours", prof, name)
                    except Exception as e:
                        print("fail ours", prof, name, str(e)[:150])
                # first game detail on the NBA board
                try:
                    await page.evaluate("setSport('nba')")
                    await page.wait_for_timeout(9000)
                    await page.evaluate("""() => { const c=[...document.querySelectorAll('#list .card')][0]; if (c) c.click(); }""")
                    await page.wait_for_timeout(9000)
                    await page.screenshot(path=f"shots/{prof}_ours_detail_top.png")
                    await tall(page, f"shots/{prof}_ours_detail_tall.png")
                except Exception as e:
                    print("fail detail", str(e)[:120])
                await ctx.close()
        await b.close()


asyncio.run(main())
