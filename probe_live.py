import httpx, json
H = {"User-Agent": "Mozilla/5.0 Chrome/131", "Referer": "https://www.espn.com/"}
def sb(path, params):
    return httpx.get(f"https://site.web.api.espn.com/apis/site/v2/sports/{path}/scoreboard", params=params, headers=H, timeout=20).json()
def show(label, d, want_state=None, n=1):
    print("=====", label, "events", len(d.get("events", [])))
    k = 0
    for ev in d.get("events", []):
        c = ev["competitions"][0]; st = c["status"]["type"]
        if want_state and st["state"] != want_state: continue
        print("id", ev["id"], st["state"], st.get("detail"), "| period", c["status"].get("period"), "clock", c["status"].get("displayClock"))
        for t in c["competitors"]:
            print("  ", t["homeAway"], t["team"].get("abbreviation"), t.get("score"), "color", t["team"].get("color"))
            for L in t.get("leaders", [])[:6]:
                ld = (L.get("leaders") or [{}])[0]; a = ld.get("athlete", {})
                print("     ", L.get("name"), "|", ld.get("displayValue"), "|", ld.get("value"), "|", a.get("shortName"), a.get("id"), (a.get("headshot") or "")[:80] if isinstance(a.get("headshot"), str) else a.get("headshot"))
        if c.get("situation"):
            print("  situation keys", list(c["situation"].keys())[:20]); print("  ", json.dumps(c["situation"])[:600])
        k += 1
        if k >= n: break
show("NCAAB live", sb("basketball/mens-college-basketball", {"dates": "20261209", "groups": "50"}), "in", 2)
show("NBA final", sb("basketball/nba", {"dates": "20261208"}), "post")
show("NFL final", sb("football/nfl", {"dates": "20261206"}), "post")
show("NHL final", sb("hockey/nhl", {"dates": "20261208"}), "post")
show("MLB final", sb("baseball/mlb", {"dates": "20260915"}), "post")
show("NCAAF final", sb("football/college-football", {"dates": "20261205", "groups": "80"}), "post")
