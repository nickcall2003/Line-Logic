import asyncio, httpx, time
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=60)
gs = c.get(S + "/api/nba/games").json(); gs = gs if isinstance(gs, list) else gs.get("games", [])
ref = str(gs[0]["id"]); print("ref", ref, gs[0]["status"])
async def main():
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        for path in (f"/#game-nba-{ref}-props", f"/#game-nba-{ref}"):
            ctx = await b.new_context(**pw.devices["iPhone 13"], timezone_id="America/Chicago")
            await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
            p = await ctx.new_page(); logs = []
            p.on("console", lambda m: logs.append(f"{m.type}: {m.text[:200]}"))
            p.on("pageerror", lambda e: logs.append("PAGEERR " + str(e)[:200]))
            await p.goto(S + path, wait_until="domcontentloaded")
            seq = []
            for i in range(16):
                await p.wait_for_timeout(500)
                seq.append(await p.evaluate("[detailId, view, sport, typeof teamDetailTab!=='undefined'?teamDetailTab:'', location.hash].join('|')"))
            print(path)
            last = None
            for i, x in enumerate(seq):
                if x != last: print(f"  {i*0.5:.1f}s {x}"); last = x
            print("  logs:", logs[:10])
            await ctx.close()
        await b.close()
asyncio.run(main())
