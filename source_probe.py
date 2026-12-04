"""
source_probe.py - which game-data sources can THIS server actually reach?

ESPN is firewall-blocking site.api.espn.com from Railway's IP range, which
empties every board. This hits every candidate source from the server itself
and reports status / size / how many games came back, so we switch to whatever
actually works instead of guessing.

Runs once ~25s after boot (logs [srcprobe] lines; SOURCE_PROBE=0 to disable)
and on demand at /api/probe/sources.
"""
import time

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_HDRS = {"User-Agent": _UA, "Accept": "application/json, text/plain, */*",
         "Accept-Language": "en-US,en;q=0.9", "Referer": "https://www.espn.com/"}

_TARGETS = [
    ("espn site.api   nba  browserUA", "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard", True),
    ("espn site.api   nba  NO UA    ", "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard", False),
    ("espn site.web   nba           ", "https://site.web.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard", True),
    ("espn site.web   nfl           ", "https://site.web.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard", True),
    ("espn site.web   ncaab         ", "https://site.web.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard?groups=50&limit=400", True),
    ("espn site.web   nhl           ", "https://site.web.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard", True),
    ("espn cdn core   nba           ", "https://cdn.espn.com/core/nba/scoreboard?xhr=1", True),
    ("espn core.api   nba           ", "https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/events?limit=5", True),
    ("espn www (html) nba           ", "https://www.espn.com/nba/scoreboard", True),
    ("NBA official cdn              ", "https://cdn.nba.com/static/json/liveData/scoreboard/todaysScoreboard_00.json", True),
    ("NHL official api-web          ", "https://api-web.nhle.com/v1/score/now", True),
    ("MLB official statsapi         ", "https://statsapi.mlb.com/api/v1/schedule?sportId=1", True),
]


def _count(j):
    """Best-effort 'how many games came back' across the different shapes."""
    try:
        if isinstance(j, dict):
            if isinstance(j.get("events"), list):
                return f"events={len(j['events'])}"
            sb = j.get("scoreboard")
            if isinstance(sb, dict) and isinstance(sb.get("games"), list):
                return f"games={len(sb['games'])}"
            if isinstance(j.get("games"), list):
                return f"games={len(j['games'])}"
            if isinstance(j.get("items"), list):
                return f"items={len(j['items'])}"
            if isinstance(j.get("dates"), list):
                return f"dates={len(j['dates'])}"
            c = j.get("content")
            if isinstance(c, dict):
                return "content-ok"
            return "keys=" + ",".join(list(j.keys())[:5])
    except Exception:
        pass
    return "?"


def run():
    import httpx
    out = []
    for label, url, ua in _TARGETS:
        t0 = time.time()
        try:
            r = httpx.get(url, timeout=10.0, follow_redirects=True,
                          headers=_HDRS if ua else {})
            ms = int((time.time() - t0) * 1000)
            info = ""
            if r.status_code == 200:
                try:
                    info = _count(r.json())
                except Exception:
                    info = "non-json"
            verdict = "OK  " if r.status_code == 200 else "FAIL"
            out.append(f"{verdict} {label} http={r.status_code} bytes={len(r.content)} {ms}ms {info}")
        except Exception as e:
            out.append(f"ERR  {label} {type(e).__name__}: {str(e)[:90]}")
    return out
