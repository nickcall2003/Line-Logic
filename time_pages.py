"""time_pages.py — server response times for the main data endpoints (twice: cold-ish then warm)."""
import time, httpx
S = "https://www.thelinelogic.com"
P = ["/api/picks/free", "/api/picks/best", "/api/picks/record?view=free", "/api/plays", "/api/accuracy?days=30",
     "/api/edges/wagers?days=3650&min_edge=0.03&min_sample=25", "/api/tennis/tours", "/api/ats/official",
     "/api/ats/official?days=30", "/api/clv?days=30", "/api/clv/board", "/api/edge/reliability", "/api/plays/splits",
     "/api/plays/curve?bankroll=100", "/api/props/board?sport=nba", "/api/nba/games", "/api/ncaab/games", "/api/nhl/games"]
with httpx.Client(timeout=120) as c:
    for rnd in (1, 2):
        for p in P:
            t = time.time()
            try:
                r = c.get(S + p); code = r.status_code; n = len(r.content)
            except Exception as e:
                code, n = str(e)[:40], 0
            print(f"round{rnd} {time.time()-t:6.2f}s {code} {n:>8} {p}", flush=True)
