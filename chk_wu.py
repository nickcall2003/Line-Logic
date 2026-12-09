import httpx
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=180)
for sp, ref in (("ncaab", "401906764"), ("ncaab", "401919024"), ("ncaab", "401921705")):
    d = c.get(f"{S}/api/writeup/{sp}/{ref}?refresh=1").json()
    print("=====", sp, ref, "err", d.get("error"), "warn", d.get("warnings"), "result", (d.get("result") or {}).get("text"))
    for s in d.get("sections", []):
        if s["id"].startswith("team-") or s["id"] in ("bottom", "other-side", "matchup"):
            print("##", s["title"])
            for p in s.get("paras") or []:
                print("  ", p[:700])
            if s.get("form"):
                print("   form", [(f["r"], f["s"], f["o"]) for f in s["form"]])
