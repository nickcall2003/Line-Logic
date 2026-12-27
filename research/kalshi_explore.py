"""Find Kalshi's NBA player-prop series and show what a market looks like."""
import json, os, time, httpx
B = "https://api.elections.kalshi.com/trade-api/v2"
c = httpx.Client(timeout=30, headers={"User-Agent": "LineLogicResearch/1.0"})
def get(p, **q):
    for i in range(5):
        r = c.get(B + p, params=q)
        if r.status_code == 429:
            time.sleep(2 + i * 2); continue
        r.raise_for_status(); return r.json()
    r.raise_for_status()
series, cur = [], None
while True:
    q = {"limit": 1000}
    if cur: q["cursor"] = cur
    j = get("/series", **q)
    series += j.get("series") or []
    cur = j.get("cursor")
    if not cur: break
print("series total", len(series))
nba = [s for s in series if "NBA" in (s.get("ticker") or "").upper() or "NBA" in (s.get("title") or "").upper()
       or "basketball" in (s.get("title") or "").lower()]
for s in nba:
    print(s.get("ticker"), "|", s.get("title"), "|", s.get("category"), "|", s.get("tags"), "|", s.get("frequency"))
os.makedirs("shots", exist_ok=True)
json.dump(nba, open("shots/kalshi_nba_series.json", "w"), indent=1)
# sample markets from likely prop series
for s in nba:
    t = s.get("ticker")
    if not any(k in (s.get("title") or "").lower() for k in ("point", "rebound", "assist", "three", "pts", "reb", "ast", "player", "prop")):
        continue
    try:
        j = get("/markets", series_ticker=t, limit=5, status="settled")
        ms = j.get("markets") or []
        print("\n==", t, len(ms))
        for m in ms[:3]:
            print({k: m.get(k) for k in ("ticker", "event_ticker", "title", "subtitle", "yes_sub_title", "no_sub_title",
                   "open_time", "close_time", "expected_expiration_time", "result", "last_price", "last_price_dollars",
                   "yes_bid", "yes_ask", "volume", "floor_strike", "cap_strike", "strike_type", "custom_strike",
                   "rules_primary")})
    except Exception as e:
        print("err", t, e)
