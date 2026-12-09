import asyncio, os, httpx
from playwright.async_api import async_playwright
S = "https://www.thelinelogic.com"
d = httpx.get(S + "/api/writeup/ncaab/401906764?refresh=1", timeout=180).json()
print("rebuilt", d.get("generated_at"), d.get("warnings"))
async def main():
    os.makedirs("shots", exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context(**pw.devices["iPhone 13"])
        await ctx.add_init_script("try{localStorage.setItem('ll_seen_intro','1');localStorage.setItem('ll_cta_hide','1');}catch(e){}")
        await ctx.route("**/sw.js", lambda r: r.abort())
        p = await ctx.new_page()
        await p.goto(S + "/#w-ncaab-401906764", wait_until="networkidle", timeout=90000)
        await p.wait_for_timeout(9000)
        await p.add_style_tag(content="#ll-chat-fab{display:none!important}")
        el = await p.query_selector("article.wu")
        await el.screenshot(path="shots/wu_article.png")
        await b.close()
asyncio.run(main())
