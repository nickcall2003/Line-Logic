import asyncio, os, time, json, httpx, re
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=90)
for _ in range(40):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 1200: break
    except Exception: pass
    time.sleep(10)
time.sleep(30)
r = c.get(S + "/picks/ufc"); print("/picks/ufc", r.status_code, re.findall(r'href="(/picks/ufc/[^"]+)"', r.text)[:3])
print("ufc board dec 9:", len(c.get(S + "/api/ufc/games?date=2026-12-09").json().get("games", [])))
cards = c.get(S + "/api/ufc/games").json()["games"]
mains = [g["home"]["name"] for g in cards if g["is_main"]]; print("main:", mains)
ref = [g for g in cards if g["is_main"]][0]["id"] if mains else cards[0]["id"]
og = c.get(S + f"/og/ufc/{ref}.png"); print("og", og.status_code, og.headers.get("content-type"), len(og.content))
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        for tz in ("America/Chicago", "UTC"):
            ctx = await b.new_context(**pw.devices["iPhone 13"], timezone_id=tz)
            await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
            p = await ctx.new_page(); errs = []; cons = []
            p.on("pageerror", lambda e: errs.append(str(e)[:300]))
            p.on("console", lambda m: cons.append(m.text[:300]) if m.type in ("error", "warning") else None)
            await p.goto(S + "/#plays", wait_until="domcontentloaded"); await p.wait_for_timeout(15000)
            print(tz, "view", await p.evaluate("view"), "| selected", await p.evaluate("ymd(selected)"), "| cards", await p.evaluate("document.querySelectorAll('.pl-card').length"),
                  "| trackers", await p.evaluate("document.querySelectorAll('.pl-card .lv-sw').length"))
            print("  list:", (await p.evaluate("document.getElementById('list').innerText"))[:500].replace("\n", " / "))
            print("  texts", await p.evaluate("[...document.querySelectorAll('.pl-card .lv-sw')].map(e=>e.innerText.replace(/\\n/g,' / ')).slice(0,5)"))
            print("  errs", errs, "| console", cons[:6])
            if tz == "America/Chicago":
                el = await p.query_selector(".pl-card .lv-sw")
                if el:
                    card = await el.evaluate_handle("e=>e.closest('.pl-card')"); await card.as_element().screenshot(path="shots/v53_tracker_card.png")
                await p.goto(S + f"/#w-ufc-{ref}", wait_until="domcontentloaded"); await p.wait_for_timeout(9000)
                await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
                await p.screenshot(path="shots/v53_ufc_wu_top.png")
                el = await p.query_selector(".wu-tale")
                if el:
                    await el.scroll_into_view_if_needed(); await p.wait_for_timeout(500); await p.screenshot(path="shots/v53_ufc_wu_tale.png")
                await p.goto(S + "/#ufc", wait_until="domcontentloaded"); await p.wait_for_timeout(9000)
                print("  ufc board:", (await p.evaluate("document.getElementById('list').innerText"))[:400].replace("\n", " / "))
                await p.screenshot(path="shots/v53_ufc_board.png")
            await ctx.close()
        ctx = await b.new_context(viewport={"width": 1280, "height": 820})
        p = await ctx.new_page()
        await p.goto(S + "/#app", wait_until="domcontentloaded"); await p.wait_for_selector("#lla.show .lla-h", timeout=30000); await p.wait_for_timeout(1200)
        await p.screenshot(path="shots/v53_desktop_sheet.png")
        await b.close()
asyncio.run(main())
