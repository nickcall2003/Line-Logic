import sys, json, os, time
sys.path.insert(0, ".")
import build_nhl_profiles as B
os.makedirs("shots", exist_ok=True)
t=time.time()
out = B.build(out_path="shots/nhl_profiles_test.json")
pl = out["players"]; go = out["goalies"]
print("source", out.get("source"), "season", out["season"], "skaters", len(pl), "goalies", len(go), "defenses", len(out["defense"]), "secs", round(time.time()-t))
for name in ("Mitch Marner", "Connor McDavid", "Auston Matthews", "Sergei Bobrovsky"):
    for d in (pl, go):
        for pid, p in d.items():
            if p.get("name") == name:
                print(name, {k: p.get(k) for k in ("team", "gp", "toi_pg", "points_pg", "shots_pg", "pp_points_pg", "xg_per60", "save_pct", "gaa", "headshot")})
print("pp>0", sum(1 for p in pl.values() if (p.get("pp_points_pg") or 0) > 0), "xg", sum(1 for p in pl.values() if p.get("xg_pg") is not None),
      "photos", sum(1 for p in pl.values() if p.get("headshot")))
import nhl_headshots as NH
d = NH.build()
print("hs map", len(d["players"]) if d else None)
for nm, tm in (("Mitch Marner", None), ("Sebastian Aho", "CAR"), ("Sebastian Aho", "PIT"), ("Sebastian Aho", None), ("Elias Pettersson", "VAN")):
    print(nm, tm, NH.lookup(nm, tm))
os.remove(NH._path())
