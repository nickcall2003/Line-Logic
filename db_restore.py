"""
db_restore.py — put the public record back after the Dec 27, 2026 database loss.

The database file was overwritten at 16:04 UTC on Dec 27 (see db_rescue.py).
Its write-ahead log held only ~960 of 39,401 pages, none of them posted plays,
results or accounts. What does survive is what the site itself published that
morning, saved during an audit at 15:21-15:35 UTC, seven minutes to forty
before the loss (restore/*.json in the repo):

  * posted_plays_20261227.json — every graded posted play Dec 5-26 (151), as
    /api/plays/recent served them: pick, line, price, stake, edge, model %,
    posted time, and the grade and closing number the site showed
  * ats_results_20261227.json — every settled spread read (/api/ats/rows) for
    NBA, NCAAB, NCAAF, NFL, NHL
  * pick_results_20261227.json — every settled moneyline read (/api/ml/rows)
    for NBA, NHL, soccer, UFC

At boot this fills in whatever is missing (it never overwrites a row the
database already has), adds the rows db_salvage got out of the WAL, chains the
restored plays into the ledger after a 'restore' entry that says what
happened, and marks the rescue folder 'merged' (Discord posting resumes).

Grades and closing numbers of restored plays: the grading tables they were
computed from are only partly back, so restored.py answers for a restored
play with what the site published, only when the live tables can't.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))
RESTORE_DIR = os.path.join(HERE, "restore")
PLAYS = os.path.join(RESTORE_DIR, "posted_plays_20261227.json")
ATS = os.path.join(RESTORE_DIR, "ats_results_20261227.json")
ML = os.path.join(RESTORE_DIR, "pick_results_20261227.json")
OFFLOG = os.path.join(RESTORE_DIR, "ats_official_log_20261227.json")
LOSS_AT = "2026-12-27T16:04:25Z"


def _ts(s):
    if not s:
        return None
    s = str(s).replace("Z", "")
    try:
        return dt.datetime.fromisoformat(s)
    except ValueError:
        return dt.datetime.fromisoformat(s[:19])


def _day(s):
    return dt.datetime.combine(dt.date.fromisoformat(str(s)[:10]), dt.time.min)


def restore_plays(db) -> int:
    from models import PostedPlay
    data = json.load(open(PLAYS))
    n = 0
    for x in sorted(data["plays"], key=lambda p: (p.get("posted_at") or "", p.get("id") or 0)):
        if db.query(PostedPlay).filter_by(sport=x["sport"], ref=str(x["ref"]), kind=x["kind"]).first():
            continue
        db.add(PostedPlay(
            play_date=_day(x["date"]), sport=x["sport"], ref=str(x["ref"]), kind=x["kind"],
            side=x.get("side"), pick=x.get("pick") or "", match=x.get("match"),
            event_time=x.get("event_time"), league=x.get("league"), price=int(x["price"]),
            line=x.get("line"), prob=float(x.get("prob") or 0), edge_pct=float(x.get("edge_pct") or 0),
            stake_u=float(x.get("stake_u") or 0), posted_at=_ts(x.get("posted_at")),
            buy_line=x.get("buy_line"), buy_price=x.get("buy_price"), model_line=x.get("model_line"),
            caution=(x.get("caution") or None) and str(x["caution"])[:240]))
        n += 1
    db.commit()
    return n


def restore_ats(db) -> int:
    from models import ATSResult
    data = json.load(open(ATS))
    have = {(s, r) for s, r in db.query(ATSResult.sport, ATSResult.ref).all()}
    n = 0
    for sport, blk in data["sports"].items():
        cols = blk["cols"]
        for row in blk["rows"]:
            d = dict(zip(cols, row))
            key = (sport, str(d["ref"]))
            if key in have or d.get("actual") is None or d.get("open") is None or d.get("model") is None:
                continue
            db.add(ATSResult(sport=sport, ref=str(d["ref"]), settled_date=_day(d["date"]),
                             open_spread=float(d["open"]), model_margin=float(d["model"]),
                             actual_margin=float(d["actual"]), pick_side=d.get("side") or "home",
                             result=d.get("result") or "no", covered=(d.get("result") == "cover"),
                             home_name=d.get("home"), away_name=d.get("away")))
            have.add(key)
            n += 1
    db.commit()
    return n


def restore_ml(db) -> int:
    from models import PickResult
    data = json.load(open(ML))
    have = {(s, r) for s, r in db.query(PickResult.sport, PickResult.ref).all()}
    n = 0
    for sport, blk in data["sports"].items():
        cols = blk["cols"]
        for row in blk["rows"]:
            d = dict(zip(cols, row))
            key = (sport, str(d["ref"]))
            if key in have or d.get("pick") is None or d.get("actual") is None:
                continue
            db.add(PickResult(sport=sport, ref=str(d["ref"]), settled_date=_day(d["date"]),
                              prob=d.get("prob"), subcat=d.get("sub"), predicted=str(d["pick"]),
                              actual=str(d["actual"]), correct=bool(d.get("correct")),
                              taken_odds=d.get("odds"), close_odds=d.get("close")))
            have.add(key)
            n += 1
    db.commit()
    return n


def fix_official_ats(db) -> dict:
    """The official spread record (ats.record_official) counts every game
    settled before 6 AM CT Dec 5, then only the spread plays posted before the
    game (ats_plays). The export only has a settled DATE, so a restored game
    dated Dec 5 can't tell which side of the cutover it was on, and ats_plays
    wasn't exported at all. The official log (saved the same morning) settles
    both: its Dec 5 games marked 'not a posted play' were before the cutover,
    and its posted plays are the ats_plays, with side, opener and posted time."""
    from models import ATSPlay, ATSResult, PostedPlay
    import ats as _ats
    data = json.load(open(OFFLOG))["sports"]
    pre5 = set()
    plays = []
    for sport, rows in data.items():
        for r in rows:
            if r.get("date") == "2026-12-05" and not r.get("posted_play"):
                pre5.add((sport, r.get("home"), r.get("away")))
            if r.get("posted_play"):
                plays.append((sport, r))
    out = {"dec5_before": 0, "dec5_after": 0, "ats_plays": 0, "ats_plays_unmatched": 0}
    d5 = dt.datetime(2026, 12, 5)
    # only sports the log covers; an NBA game dated Dec 5 was a Dec 4 night game,
    # settled before 6 AM CT (and the record matched with it counted)
    for r in db.query(ATSResult).filter(ATSResult.settled_date == d5, ATSResult.sport.in_(list(data))).all():
        if (r.sport, r.home_name, r.away_name) in pre5:
            r.settled_date = _ats.OFFICIAL_CUTOVER - dt.timedelta(hours=6)
            out["dec5_before"] += 1
        else:
            r.settled_date = _ats.OFFICIAL_CUTOVER
            out["dec5_after"] += 1
    db.commit()
    have = {(s, r) for s, r in db.query(ATSPlay.sport, ATSPlay.ref).all()}
    exp_ref = {}
    for sp, blk in json.load(open(ATS))["sports"].items():
        for row in blk["rows"]:
            d = dict(zip(blk["cols"], row))
            exp_ref[(sp, d["date"], d["home"], d["away"])] = str(d["ref"])
    for sport, r in plays:
        day = _day(r["date"])
        cand = db.query(ATSResult).filter(ATSResult.sport == sport, ATSResult.home_name == r.get("home"),
                                          ATSResult.away_name == r.get("away"),
                                          ATSResult.settled_date >= day - dt.timedelta(days=1),
                                          ATSResult.settled_date <= day + dt.timedelta(days=1, hours=12)).all()
        side0 = r.get("pick_side")
        op0 = float(r.get("line")) if side0 == "home" else -float(r.get("line"))
        if len(cand) > 1:
            # the same matchup twice in the window: the game whose opener is the posted number
            cand = [c for c in cand if c.open_spread is not None and abs(c.open_spread - op0) < 0.01] or cand
        if not cand:
            # the export knows the game's id: find the row by it (its home/away may
            # have been re-oriented since, e.g. a neutral-site game)
            ref = exp_ref.get((sport, r.get("date"), r.get("home"), r.get("away")))
            row = db.query(ATSResult).filter_by(sport=sport, ref=ref).first() if ref else None
            if row is not None and row.home_name == r.get("away") and row.away_name == r.get("home"):
                side0 = "home" if side0 == "away" else "away"
                op0 = -op0
                r = dict(r, pick_side=side0, line=(op0 if side0 == "home" else -op0),
                         home=row.home_name, away=row.away_name)
            if row is not None:
                cand = [row]
            else:
                out.setdefault("missing_refs", []).append(ref)
        if len(cand) != 1:
            out["ats_plays_unmatched"] += 1
            out.setdefault("unmatched", []).append({"date": r.get("date"), "candidates": len(cand),
                                                     "refs": [c.ref for c in cand][:4],
                                                     "names": [(c.home_name, c.away_name) for c in cand][:4]})
            continue
        res = cand[0]
        if (sport, res.ref) in have:
            continue
        side = side0
        op = op0
        pp = db.query(PostedPlay).filter_by(sport=sport, ref=res.ref, kind="spread").first()
        db.add(ATSPlay(sport=sport, ref=res.ref, side=side, open_spread=op,
                       cover_prob=float(pp.prob) if pp else -1.0, edge_pct=float(pp.edge_pct) if pp else -1.0,
                       logged_at=_ts(r.get("posted_at")) or day, home_name=r.get("home"), away_name=r.get("away")))
        have.add((sport, res.ref))
        out["ats_plays"] += 1
    db.commit()
    return out


def clean_hindsight(db, since: dt.datetime) -> dict:
    """Results the fresh database recorded for games it never saw before they
    started. On boot the app replays recent days to settle anything missed;
    with every pre-game read lost, that settled past games with sides
    recomputed AFTER the final (ratings that already contain the result).
    Each one gets the original result back where the morning's export has
    it, is kept when a pre-game read exists for it, and is removed otherwise."""
    from models import ATSResult, PickResult, PregameLock
    locks = {(s, str(r)) for s, r in db.query(PregameLock.sport, PregameLock.ref).all()}
    ml = {}
    for sport, blk in json.load(open(ML))["sports"].items():
        for row in blk["rows"]:
            d = dict(zip(blk["cols"], row))
            ml[(sport, str(d["ref"]))] = d
    at = {}
    for sport, blk in json.load(open(ATS))["sports"].items():
        for row in blk["rows"]:
            d = dict(zip(blk["cols"], row))
            at[(sport, str(d["ref"]))] = d
    out = {"ml_original": 0, "ml_kept_locked": 0, "ml_removed": 0,
           "ats_original": 0, "ats_kept_locked": 0, "ats_removed": 0}
    for r in db.query(PickResult).filter(PickResult.settled_date >= since).all():
        k = (r.sport, str(r.ref))
        if k in ml and ml[k].get("pick") is not None:
            d = ml[k]
            r.settled_date, r.predicted, r.actual = _day(d["date"]), str(d["pick"]), str(d["actual"])
            r.correct, r.prob, r.taken_odds, r.close_odds, r.subcat = (bool(d.get("correct")), d.get("prob"),
                                                                      d.get("odds"), d.get("close"), d.get("sub"))
            out["ml_original"] += 1
        elif k in locks:
            out["ml_kept_locked"] += 1
        else:
            db.delete(r)
            out["ml_removed"] += 1
    for r in db.query(ATSResult).filter(ATSResult.settled_date >= since).all():
        k = (r.sport, str(r.ref))
        if k in at and at[k].get("actual") is not None:
            d = at[k]
            r.settled_date, r.open_spread, r.model_margin = _day(d["date"]), float(d["open"]), float(d["model"])
            r.actual_margin, r.pick_side, r.result = float(d["actual"]), d.get("side"), d.get("result")
            r.covered = d.get("result") == "cover"
            out["ats_original"] += 1
        elif k in locks:
            out["ats_kept_locked"] += 1
        else:
            db.delete(r)
            out["ats_removed"] += 1
    db.commit()
    return out


# Dec 27, 2026 morning, as posted before the loss (Discord #plays and the
# 9:21 AM CT NFL recheck in the server log): three NFL plays were pulled before
# kickoff because they'd been posted on out-of-date ratings; Miami and
# Cleveland were kept. The fresh database re-posted NFL plays at 11:57 AM CT
# without that history.
DEC27_PULLED = {"Las Vegas Raiders -3", "Pittsburgh Steelers +3", "Arizona Cardinals +7"}
DEC27_KEPT = {
    "Miami Dolphins +4.5": {"posted_at": dt.datetime(2026, 12, 27, 15, 21, 43), "stake_u": 0.5, "edge_pct": 3.4,
                            "buy_line": 4.5, "buy_price": -110, "model_line": 1.0,
                            "caution": "spread reads 4-7 points off the line have covered 52.2% (494 games), under "
                                       "the 52.4% it takes to profit at -110"},
}


def fix_dec27(db) -> dict:
    import ledger
    import db_rescue
    from models import PostedPlay
    since = min((a for a, _b in db_rescue.quiet_windows()), default=None)
    out = {"today": [], "pulled_again": [], "set_to_original": []}
    day = dt.datetime(2026, 12, 27)
    reasons = {}
    for pp in db.query(PostedPlay).filter(PostedPlay.play_date == day).all():
        out["today"].append({"id": pp.id, "sport": pp.sport, "kind": pp.kind, "pick": pp.pick, "price": pp.price,
                             "stake": pp.stake_u, "edge": pp.edge_pct, "posted": pp.posted_at.isoformat()})
        fresh = since is not None and pp.posted_at and pp.posted_at >= since
        if not fresh:
            continue
        if pp.sport == "nfl" and pp.pick in DEC27_PULLED:
            reasons[pp.id] = ("re-posted while the database was being restored (Dec 27, 2026); this play was "
                              "pulled before kickoff that morning (posted on out-of-date NFL ratings)")
            out["pulled_again"].append(pp.pick)
            db.delete(pp)
        elif pp.sport == "nfl" and pp.pick in DEC27_KEPT:
            for k, v in DEC27_KEPT[pp.pick].items():
                setattr(pp, k, v)
            out["set_to_original"].append(pp.pick)
            out.setdefault("quiet_ids", []).append(pp.id)      # already announced that morning
    db.commit()
    if reasons or out["set_to_original"]:
        out["ledger"] = ledger.reconcile(db, reasons=reasons)
    return out


LADDER = os.path.join(RESTORE_DIR, "ladder_20261227.json")


def _espn_ref(sport_path: str, day: str, team: str):
    import httpx
    j = httpx.get(f"https://site.api.espn.com/apis/site/v2/sports/{sport_path}/scoreboard",
                  params={"dates": day.replace("-", "")}, timeout=15).json()
    for ev in j.get("events") or []:
        for comp in ev.get("competitions") or []:
            for c in comp.get("competitors") or []:
                if ((c.get("team") or {}).get("displayName") or "") == team:
                    return str(ev.get("id"))
    return None


def fix_ladder(db) -> dict:
    """The Ladder as the bot last posted it: state, the legs since Dec 10 and
    today's leg (ladder.py adds the Dec 10 page's 8-6 record before that)."""
    from ladder import _dec, _state
    from models import LadderLeg
    d = json.load(open(LADDER))
    out = {"legs": 0}
    s = _state(db)
    if s.attempt < d["state"]["attempt"]:
        for k, v in d["state"].items():
            setattr(s, k, v)
        s.start_bankroll = 10.0
        s.updated = dt.datetime.utcnow()
        out["state"] = "restored"
    have = {(l.pick_date.date().isoformat(), l.pick) for l in db.query(LadderLeg).all()}
    for l in d["legs"]:
        if (l["date"], l["pick"]) in have:
            continue
        db.add(LadderLeg(pick_date=dt.datetime.combine(dt.date.fromisoformat(l["date"]), dt.time(12, 0)),
                         attempt=l["attempt"], rung=l["rung"], sport=l["sport"], game_ref=f"restored:{l['date']}",
                         pick=l["pick"], odds=l["odds"], edge_pct=l["edge"], stake=l["stake"],
                         to_return=round(l["stake"] * _dec(l["odds"]), 2), result=l["result"], settled=True))
        out["legs"] += 1
    t = d["today"]
    day = dt.date.fromisoformat(t["date"])
    lo, hi = dt.datetime.combine(day, dt.time.min), dt.datetime.combine(day, dt.time.max)
    today = db.query(LadderLeg).filter(LadderLeg.pick_date >= lo, LadderLeg.pick_date <= hi).all()
    for x in today:
        if x.pick == t["team"] and not x.settled and x.odds != t["odds"]:
            # the empty database picked the same team later at a different price:
            # the leg is the one posted to Discord at 9:10 AM CT
            x.odds, x.edge_pct = t["odds"], t["edge"]
            x.attempt, x.rung, x.stake = t["attempt"], t["rung"], t["stake"]
            x.to_return = round(t["stake"] * _dec(t["odds"]), 2)
            out["today"] = "set to the posted price"
    if not any(x.pick == t["team"] for x in today):
        ref = None
        try:
            ref = _espn_ref("football/nfl", t["date"], t["team"])
        except Exception as e:
            out["today_error"] = str(e)[:120]
        if ref:
            for x in today:
                if not x.settled:
                    db.delete(x)                 # a leg the empty database picked after the post
            db.add(LadderLeg(pick_date=dt.datetime.combine(day, dt.time(12, 0)), attempt=t["attempt"],
                             rung=t["rung"], sport=t["sport"], game_ref=ref, pick=t["team"], odds=t["odds"],
                             edge_pct=t["edge"], stake=t["stake"], to_return=round(t["stake"] * _dec(t["odds"]), 2),
                             result=None, settled=False))
            out["today"] = "restored"
    db.commit()
    return out


# Rows db_salvage read out of the WAL, by table, with the columns that make a
# row unique (insert only when no row with that key exists; ids are new).
SALVAGE_TABLES = {
    "pregame_locks": ("sport", "ref"),
    "prop_results": ("sport", "game_ref", "player", "stat"),
    "tt_matches": ("id",),
    "tt_reads": ("match_id",),
}


def merge_salvage(live_path: str, rescue_dir: str) -> dict:
    sal = os.path.join(rescue_dir, "salvage.db")
    out = {}
    if not os.path.exists(sal):
        return out
    con = sqlite3.connect(live_path, timeout=30)
    try:
        con.execute("attach database ? as s", (sal,))
        have_s = {r[0] for r in con.execute("select name from s.sqlite_master where type='table'")}
        for t, key in SALVAGE_TABLES.items():
            if t not in have_s:
                continue
            live_cols = [r[1] for r in con.execute(f"pragma main.table_info({t})")]
            s_cols = [r[1] for r in con.execute(f"pragma s.table_info({t})")]
            keep_id = key == ("id",)
            cols = [c for c in live_cols if c in s_cols and (keep_id or c != "id")]
            q = ",".join(f'"{c}"' for c in cols)
            cond = " and ".join(f'm."{k}" is x."{k}"' for k in key)
            cur = con.execute(f'insert into main."{t}" ({q}) select {",".join("x." + chr(34) + c + chr(34) for c in cols)} '
                              f'from s."{t}" x where not exists (select 1 from main."{t}" m where {cond})')
            out[t] = cur.rowcount
        con.commit()
        con.execute("detach database s")
    finally:
        con.close()
    return out


def ledger_note(db, counts: dict):
    """One 'restore' entry ahead of the re-chained plays, saying what happened."""
    import ledger
    from models import LedgerEntry
    if db.query(LedgerEntry).filter(LedgerEntry.kind == "restore").first():
        return False
    ledger._append(db, "restore", None, {
        "note": ("The database was overwritten on 2026-12-27 at 16:04 UTC and the ledger before that "
                 "point was lost with it. The plays that follow were re-entered from the site's own "
                 "published record (fetched 15:26 UTC that day), unchanged: same pick, line, price, "
                 "stake, edge, model % and posted time. Seals posted to Discord before this entry "
                 "belong to the earlier chain."),
        "lost_at": LOSS_AT, "restored": counts})
    db.commit()
    return True


def run(rescue_dir: str | None = None) -> dict:
    from db import SessionLocal, DATABASE_URL
    live = DATABASE_URL.replace("sqlite:///", "")
    res = {}
    with SessionLocal() as db:
        res["posted_plays"] = restore_plays(db)
        res["ats_results"] = restore_ats(db)
        res["pick_results"] = restore_ml(db)
    if rescue_dir:
        try:
            res["salvaged"] = merge_salvage(live, rescue_dir)
        except Exception as e:
            res["salvage_error"] = f"{type(e).__name__}: {e}"
    with SessionLocal() as db:
        try:
            import ledger
            if res["posted_plays"]:
                ledger_note(db, {k: v for k, v in res.items() if isinstance(v, int)})
            res["ledger"] = ledger.reconcile(db)
            res["ledger_verify"] = ledger.verify(db)
        except Exception as e:
            res["ledger_error"] = f"{type(e).__name__}: {e}"
    return res


def stripe_summary() -> dict:
    """How many live Stripe subscriptions there are and how many point at an
    account in this database (counts only)."""
    import paywall
    from db import SessionLocal
    from models import User
    out = {"active": 0, "linked": 0, "with_email": 0}
    try:
        subs = []
        for st in ("active", "trialing", "past_due"):
            j = paywall._stripe("GET", f"/subscriptions?status={st}&limit=100")
            subs += j.get("data") or []
        out["active"] = len(subs)
        with SessionLocal() as db:
            for sb in subs:
                if db.query(User).filter(User.stripe_customer == sb.get("customer")).first():
                    out["linked"] += 1
        for sb in subs:
            try:
                c = paywall._stripe("GET", f"/customers/{sb.get('customer')}")
                out["with_email"] += 1 if c.get("email") else 0
            except Exception:
                pass
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def boot(rescue_dir: str):
    """Called by db_salvage.boot() after salvage, once per rescue folder."""
    mark = os.path.join(rescue_dir, "merged")
    fix = os.path.join(rescue_dir, "ats_fixed3")
    if os.path.exists(mark) and not os.path.exists(fix):
        from db import SessionLocal
        with SessionLocal() as db:
            r = fix_official_ats(db)
        print("[restore] official spread record: " + json.dumps(r), flush=True)
        with open(fix, "w") as f:
            json.dump(r, f)
    d27 = os.path.join(rescue_dir, "dec27_fixed")
    if not os.path.exists(d27):
        from db import SessionLocal
        with SessionLocal() as db:
            r = fix_dec27(db)
        print("[restore] Dec 27 plays: " + json.dumps(r, default=str), flush=True)
        with open(os.path.join(rescue_dir, "quiet_ids.json"), "w") as f:
            json.dump(r.get("quiet_ids") or [], f)
        with open(d27, "w") as f:
            json.dump(r, f, default=str)
    lad = os.path.join(rescue_dir, "ladder_fixed2")
    if not os.path.exists(lad):
        from db import SessionLocal
        try:
            with SessionLocal() as db:
                r = fix_ladder(db)
            print("[restore] ladder: " + json.dumps(r), flush=True)
            if r.get("today") or r.get("legs"):
                with open(lad, "w") as f:
                    json.dump(r, f)
        except Exception as e:
            print(f"[restore] ladder failed: {type(e).__name__}: {e}", flush=True)
    hind = os.path.join(rescue_dir, "hindsight_cleaned")
    if not os.path.exists(hind):
        from db import SessionLocal
        import db_rescue
        since = min((a for a, _b in db_rescue.quiet_windows()), default=None)
        if since:
            with SessionLocal() as db:
                r = clean_hindsight(db, since)
            print("[restore] results recorded without a pre-game read: " + json.dumps(r), flush=True)
            with open(hind, "w") as f:
                json.dump(r, f)
    if os.path.exists(mark):
        return
    res = run(rescue_dir)
    from db import SessionLocal
    with SessionLocal() as db:
        res["official_ats"] = fix_official_ats(db)
    with open(fix, "w") as f:
        json.dump(res["official_ats"], f)
    res["stripe"] = stripe_summary()
    print("[restore] " + json.dumps(res, default=str), flush=True)
    with open(mark, "w") as f:
        json.dump(dict(res, at=dt.datetime.utcnow().isoformat() + "Z"), f, default=str)
    try:
        import restored
        restored.reset()
    except Exception:
        pass
