"""Live check: Command Center rows reconcile with the homepage's numbers."""
import httpx, re, collections
B = "https://www.thelinelogic.com"
c = httpx.Client(timeout=60, follow_redirects=True)
print("healthz", c.get(B + "/healthz").text[:200])
r = c.get(B + "/", headers={"Accept-Encoding": "gzip"})
print("home", r.status_code, "encoding:", r.headers.get("content-encoding"), "bytes on wire ~", r.headers.get("content-length"), "html", len(r.text))
d = c.get(B + "/api/perf/rows").json()
if d.get("error"): print("ERR", d["error"])
rows = d.get("rows", [])
agg = collections.defaultdict(lambda: [0, 0, 0, 0.0, 0.0])
for x in rows:
    a = agg[x[0]]
    a[0] += x[6] == "W"; a[1] += x[6] == "L"; a[2] += x[6] == "P"; a[3] += x[7]
    if x[6] != "P": a[4] += x[5]
for k, a in sorted(agg.items()):
    print(f"{k}: {a[0]}-{a[1]}-{a[2]} units {a[3]:+.2f} roi {100*a[3]/a[4] if a[4] else 0:.1f}%")
pl = c.get(B + "/api/plays").json()["record"]
print("homepage posted:", pl["w"], pl["l"], pl["pushes"], pl["units"], pl["roi_pct"], "clv", pl["beat_close_pct"], pl["clv_n"])
ats = c.get(B + "/api/ats/official").json()
bs = ats["by_sport"]
cov = sum(v["covers"] for k, v in bs.items()); no = sum(v["no_covers"] for k, v in bs.items())
print("homepage ATS:", cov, no, round(cov * 0.909 - no, 2))
wag = c.get(B + "/api/edges/wagers?days=3650&min_edge=0.03&min_sample=25").json()
tours = c.get(B + "/api/tennis/tours").json()["total_excl_itf"]
ats_sp = {"nba", "nfl", "ncaab", "ncaaf", "wnba"}
w = l = 0; u = 0.0
for k, v in wag["by_sport"].items():
    if k in ats_sp or k == "golf": continue
    if k == "tennis":
        if (tours.get("priced") or 0) >= 25:
            w += tours["priced_wins"]; l += tours["priced_losses"]; u += tours["units"]
        continue
    if v["mature"]:
        w += v["wins"]; l += v["losses"]; u += v["units"]
print("homepage ML:", w, l, round(u, 2))
pb = collections.Counter((x[0], x[1]) for x in rows)
print("by pop/sport:", dict(pb))
h = c.get(B + "/api/model/health").json()
print("health flagged:", [(x["group"], x["sport"], x["market"], x["flags"]) for x in h.get("flagged", [])])
for g in h.get("groups", []):
    print("  ", g["group"], g["sport"], g["market"], g["n"], g["record"], g["units"], "beat", g["beat_close_pct"], g["beat_n"], "clv", g["avg_clv"], g["clv_unit"], g["clv_n"])
for path in ["/model-track-record", "/how-it-works", "/college-basketball-predictions", "/nba-player-props"]:
    t = c.get(path if path.startswith("http") else B + path).text
    i = t.find('<div class="rec">')
    print(path, re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t[i:i + 1400]))[:420])
csv = c.get(B + "/api/perf/rows.csv").text
print("csv lines", csv.count("\n"), csv[:200].replace("\n", " | "))
pb = c.get(B + "/api/props/board?sport=nba&limit=200").json()
ps = pb.get("props", [])
print("props", len(ps), "with form", sum(1 for x in ps if x.get("form")), "suspect", sum(1 for x in ps if x.get("suspect")))
if ps: print(ps[0])
