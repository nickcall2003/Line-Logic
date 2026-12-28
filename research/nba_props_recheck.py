"""One-shot re-check of the Dec 27 prop watchlist (runs on GitHub's runner).

Rebuilds this season's Kalshi + ESPN prop table through today, grades the
pre-registered watchlist on games after Dec 27 only, and re-runs the full
10-step search with both fake-season tests on the bigger sample. Everything
lands in shots/: forward.json, edges.json, null.json, build_report.json.
"""
import subprocess, sys

here = __file__.rsplit("/", 1)[0] or "."
steps = [
    [sys.executable, f"{here}/nba_props_build.py", "all"],
    [sys.executable, f"{here}/nba_props_forward.py", "shots", f"{here}/prop_watchlist_20261227.json", "shots/forward.json"],
    [sys.executable, f"{here}/nba_props_edges.py", "shots", "shots/edges.json", "100"],
    [sys.executable, f"{here}/nba_props_null.py", "shots", "shots/null.json", "200"],
]
for cmd in steps:
    print("==>", " ".join(cmd[1:]), flush=True)
    r = subprocess.run(cmd)
    if r.returncode:
        sys.exit(r.returncode)
