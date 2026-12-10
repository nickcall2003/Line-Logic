import asyncio, os, time, json, httpx, re
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=90)
for _ in range(40):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 1200: break
    except Exception: pass
    time.sleep(10)
time.sleep(30)
cards = c.get(S + "/api/ufc/games").json()["games"]
print("ufc card:", [(g["away"]["name"], g["home"]["name"], g["is_main"], round(g["prominence"], 2)) for g in cards][-3:])
r = c.get(S + "/picks/ufc"); print("/picks/ufc", r.status_code, len(r.text), re.findall(r'href="(/picks/ufc/[^"]+)"', r.text)[:3])
main = [g for g in cards if g["is_main"]]
ref = (main or cards)[-1]["id"]
w = c.get(S + f"/api/writeup/ufc/{ref}").json()
print("writeup:", w.get("error"), (w.get("head") or {}).get("headline"), "|", (w.get("head") or {}).get("dek"), "| pick", (w.get("pick") or {}).get("pick"), "| sections", [s["title"] for s in w.get("sections") or []])
pg = c.get(S + f"/picks/ufc/{ref}"); print("page", pg.status_code, re.search(r"<title>(.*?)</title>", pg.text).group(1) if pg.status_code == 200 else pg.text[:200])
og = c.get(S + f"/og/ufc/{ref}.png"); print("og", og.status_code, og.headers.get("content-type"), len(og.content))
print("today writeups others (ufc):", len([x for x in c.get(S + "/api/writeups/today").json().get("others", []) if x["sport"] == "ufc"]))
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context(**pw.devices["iPhone 13"], timezone_id="America/Chicago")
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        await p.goto(S + f"/#w-ufc-{ref}", wait_until="domcontentloaded"); await p.wait_for_timeout(9000)
        await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
        await p.screenshot(path="shots/v52_ufc_wu_top.png")
        el = await p.query_selector(".wu-tale")
        if el:
            await el.scroll_into_view_if_needed(); await p.wait_for_timeout(500); await p.screenshot(path="shots/v52_ufc_wu_tale.png")
        print("wu errors", errs)
        await p.goto(S + "/#plays", wait_until="domcontentloaded"); await p.wait_for_timeout(16000)
        print("plays cards", await p.evaluate("document.querySelectorAll('.pl-card').length"), "| with tracker", await p.evaluate("document.querySelectorAll('.pl-card .lv-sw').length"),
              "| texts", await p.evaluate("[...document.querySelectorAll('.pl-card .lv-sw')].map(e=>e.innerText.replace(/\\n/g,' / ')).slice(0,5)"))
        el = await p.query_selector(".pl-card .lv-sw")
        if el:
            card = await el.evaluate_handle("e=>e.closest('.pl-card')"); await card.as_element().screenshot(path="shots/v52_tracker_card.png")
        await p.goto(S + "/#ufc", wait_until="domcontentloaded"); await p.wait_for_timeout(9000)
        print("ufc board main label:", await p.evaluate("[...document.querySelectorAll('#list .card')].filter(e=>/Main Event/.test(e.innerText)).map(e=>e.innerText.split('\\n').slice(0,4).join(' | '))"))
        await ctx.close()
        ctx = await b.new_context(viewport={"width": 1280, "height": 820})
        p = await ctx.new_page()
        await p.goto(S + "/#app", wait_until="domcontentloaded"); await p.wait_for_selector("#lla.show .lla-h", timeout=30000); await p.wait_for_timeout(1200)
        await p.screenshot(path="shots/v52_desktop_sheet.png")
        print("errors:", errs)
        await b.close()
asyncio.run(main())
