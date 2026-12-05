"""
audit_site.py — full UX/data audit of the live site.

For phone (iPhone 13) and desktop (1366 wide): opens every menu view, every
sport board, the first game's detail page and each of its tabs. For each view
it saves a top-of-page screenshot, the full page text, and a findings line:
console errors, failed /api calls, horizontal overflow, and suspicious text
(NaN, undefined, null, Infinity, [object ...]). Outputs go to ./shots.

Run: Actions -> Run analysis script -> audit_site.py (packages: playwright)
Args: optional "phone" or "desktop" to run one profile only.
"""
import asyncio
import json
import os
import re
import sys

from playwright.async_api import async_playwright

BASE = os.environ.get("SITE", "https://www.thelinelogic.com")
MENU = [
    ("home", "openHome()"), ("plays", "openPlays()"), ("free", "openPicks('free')"),
    ("best", "openPicks('best')"), ("parlays", "openParlays()"), ("record", "openRecord()"),
    ("atslog", "openATSLog()"), ("results", "openResults()"),
    ("transparency", "openTransparency()"), ("wintotals", "openWinTotals()"),
    ("news", "openNews()"), ("help", "openHelp()"), ("statsheets", "openStatSheets()"),
    ("moves", "openMoves()"), ("bets", "openBets()"), ("myboard", "openMyBoard()"),
]
SPORTS = ["nfl", "ncaaf", "nba", "nhl", "ncaab", "soccer", "ufc", "tennis", "mlb", "wncaab", "golf"]
BAD = re.compile(r"\bNaN\b|\bundefined\b|\bnull\b|Infinity|\[object |\bNone\b|%%|\+-|-\+|\(\)\s|"
                 r"\b0-0-0\b|\$NaN|NaN%")
FIND = []


async def snap(page, prof, name, errs, bad_api, full=False):
    await page.wait_for_timeout(600)
    path = f"shots/{prof}_{name}.png"
    try:
        await page.screenshot(path=path, full_page=False)
        if full:
            await page.screenshot(path=f"shots/{prof}_{name}_full.png", full_page=True)
    except Exception as e:
        FIND.append({"prof": prof, "view": name, "issue": f"screenshot failed {e}"})
    txt = await page.evaluate("() => document.body.innerText")
    with open(f"shots/{prof}_{name}.txt", "w") as f:
        f.write(txt)
    hits = []
    for ln in txt.splitlines():
        if BAD.search(ln):
            hits.append(ln.strip()[:160])
    ow = await page.evaluate("""() => { const W = document.documentElement.clientWidth, out = [];
        if (document.documentElement.scrollWidth > W + 2) {
          document.querySelectorAll('body *').forEach(e => { const r = e.getBoundingClientRect();
            const st = getComputedStyle(e);
            if (r.right > W + 2 && r.width > 0 && st.position !== 'fixed' && out.length < 6)
              out.push((e.id ? '#' + e.id : '') + '.' + String(e.className || e.tagName).slice(0, 40) + ' r=' + Math.round(r.right)); });
        }
        return {sw: document.documentElement.scrollWidth, w: W, wide: out}; }""")
    rec = {"prof": prof, "view": name, "bad_text": hits[:12], "errors": errs[:6], "api_fail": bad_api[:6],
           "overflow": ow if ow["sw"] > ow["w"] + 2 else None, "chars": len(txt)}
    FIND.append(rec)
    errs.clear()
    bad_api.clear()
    print(json.dumps(rec)[:600])


async def run(prof, ctx_kw):
    async with async_playwright() as p:
        b = await p.chromium.launch()
        ctx = await b.new_context(**ctx_kw)
        await ctx.add_init_script("""try{localStorage.setItem('ll_seen_intro','1');
            localStorage.setItem('ll_cta_hide','1');}catch(e){}""")
        await ctx.route("**/sw.js", lambda r: r.abort())
        page = await ctx.new_page()
        errs, bad_api = [], []
        page.on("pageerror", lambda e: errs.append("pageerror: " + str(e)[:200]))
        page.on("console", lambda m: errs.append("console: " + m.text[:200]) if m.type == "error" else None)

        def on_resp(r):
            if "/api/" in r.url and r.status >= 400:
                bad_api.append(f"{r.status} {r.url.replace(BASE, '')[:120]}")
        page.on("response", on_resp)
        for attempt in range(6):
            try:
                await page.goto(BASE, wait_until="networkidle", timeout=90000)
                await page.wait_for_function("() => typeof openPlays === 'function'", timeout=45000)
                break
            except Exception as e:
                print("load retry", attempt, str(e)[:120])
                await page.wait_for_timeout(30000)
        await page.wait_for_timeout(4000)
        for name, js in MENU:
            try:
                await page.evaluate(js)
                await page.wait_for_timeout(9000)
                await snap(page, prof, name, errs, bad_api, full=(name in ("home", "record", "plays")))
            except Exception as e:
                FIND.append({"prof": prof, "view": name, "issue": f"open failed {str(e)[:200]}"})
        for sp in SPORTS:
            try:
                await page.evaluate(f"setSport('{sp}')")
                await page.wait_for_timeout(12000)
                await snap(page, prof, f"board_{sp}", errs, bad_api)
                # first clickable game card -> detail
                opened = await page.evaluate("""() => { const c = [...document.querySelectorAll('#list .card, #list [onclick]')]
                    .find(e => typeof e.onclick === 'function' || e.getAttribute('onclick'));
                    if (!c) return false; c.click(); return true; }""")
                if not opened:
                    continue
                await page.wait_for_timeout(9000)
                await snap(page, prof, f"detail_{sp}", errs, bad_api, full=(prof == "phone"))
                ntabs = await page.evaluate("() => document.querySelectorAll('#detail .d-tab').length")
                for i in range(1, min(ntabs, 5)):
                    lab = await page.evaluate(f"""() => {{ const t = document.querySelectorAll('#detail .d-tab')[{i}];
                        if (!t) return null; t.click(); return t.innerText.trim(); }}""")
                    if not lab:
                        continue
                    await page.wait_for_timeout(8000)
                    await snap(page, prof, f"detail_{sp}_tab{i}_{re.sub('[^a-z]', '', lab.lower())[:10]}",
                               errs, bad_api)
                await page.evaluate("() => { if (typeof closeDetail === 'function') closeDetail(); }")
            except Exception as e:
                FIND.append({"prof": prof, "view": sp, "issue": f"sport failed {str(e)[:200]}"})
        await b.close()


async def main():
    os.makedirs("shots", exist_ok=True)
    only = sys.argv[1] if len(sys.argv) > 1 else ""
    async with async_playwright() as p:
        phone = dict(p.devices["iPhone 13"])
    if only in ("", "phone"):
        await run("phone", phone)
    if only in ("", "desktop"):
        await run("desktop", {"viewport": {"width": 1366, "height": 900}})
    with open("shots/findings.json", "w") as f:
        json.dump(FIND, f, indent=1)
    print("DONE", len(FIND))


if __name__ == "__main__":
    asyncio.run(main())
