import asyncio, os, time, json, httpx
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=60)
for _ in range(40):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 900: break
    except Exception: pass
    time.sleep(10)
time.sleep(45)
d = c.get(S + "/api/live/scores").json()["sports"]
for sp, gs in d.items():
    for g in gs.values():
        if g.get("plays"):
            print(sp, g["away"]["abbr"], g["away"]["score"], "@", g["home"]["abbr"], g["home"]["score"], g["detail"], "->", [(q["pick"], q["state"], q["by"], q["p"]) for q in g["plays"]])
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch(); ctx = await b.new_context(**pw.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        p = await ctx.new_page(); errs = []; p.on("pageerror", lambda e: errs.append(str(e)[:200]))
        await p.goto(S + "/#plays", wait_until="domcontentloaded"); await p.wait_for_timeout(15000)
        print("plays view:", await p.evaluate("view"), "| cards", await p.evaluate("document.querySelectorAll('.pl-card').length"), "| text:", (await p.evaluate("document.getElementById('list').innerText"))[:300].replace("\n"," / "), "| errs so far", errs)
        await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
        n = await p.evaluate("document.querySelectorAll('.pl-card .lv-sw').length"); print("plays cards with tracker:", n)
        el = await p.query_selector(".pl-card .lv-sw")
        if el:
            card = await el.evaluate_handle("e=>e.closest('.pl-card')"); await card.as_element().screenshot(path="shots/v50_playcard.png")
        # live demo on a board card: inject a live posted play into a live game, if any
        await p.goto(S + "/#ncaab", wait_until="domcontentloaded"); await p.wait_for_function("document.querySelectorAll('#list .card').length>0", timeout=60000); await p.wait_for_timeout(8000)
        print("board cards with tracker:", await p.evaluate("document.querySelectorAll('#list .lv-sw').length"))
        el = await p.query_selector("#list .lv-sw")
        if el:
            card = await el.evaluate_handle("e=>e.closest('.card')"); await card.as_element().screenshot(path="shots/v50_boardcard.png")
        key = await p.evaluate("(function(){var e=document.querySelector('#list [data-live]');return e?e.getAttribute('data-live'):null})()")
        if key:
            await p.evaluate(f"""(function(){{var sn=JSON.parse(JSON.stringify(_lv['{key}']));if(!sn||!sn.home)return;sn.state='in';
              sn.plays=[{{id:1,pick:(sn.home.abbr||'HOME')+' +4.5',kind:'spread',side:'home',line:4.5,state:'covering',by:2.5,lead:-2,p:0.64,final:false}}];
              sn.v=(sn.v||0)+1;lvApply(sn.sport,[sn]);var el=document.querySelector('[data-live-sweat="{key}"]');if(el)el.closest('.card').scrollIntoView({{block:'center'}});}})()""")
            await p.wait_for_timeout(1200)
            sw = await p.query_selector(f'[data-live-sweat="{key}"]')
            if sw:
                card = await sw.evaluate_handle("e=>e.closest('.card')"); await card.as_element().screenshot(path="shots/v50_livedemo.png")
        print("errors", errs)
        await b.close()
asyncio.run(main())
