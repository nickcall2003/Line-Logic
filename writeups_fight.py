"""
writeups_fight.py
-----------------
Fight writeups (UFC): the same payload shape as writeups.build(), so the same
renderer, preview pages, share images and Writeups list carry them.

Built from what the fighter model already uses: UFC Stats career numbers
(strikes landed and absorbed per minute, accuracy, defence, takedowns,
submissions, knockdowns), age, reach, layoff, streak, the model's own reasons
with their weights, and the price history we keep for the fight.
"""
from __future__ import annotations

import datetime as dt

import writeups as W

_e = W._e
_v = W._v


def _imp(o):
    try:
        o = float(o)
        return (-o) / (-o + 100.0) if o < 0 else 100.0 / (o + 100.0)
    except Exception:
        return None


def _nv(a, b):
    """No-vig probabilities for a two-way price."""
    ia, ib = _imp(a), _imp(b)
    if ia is None or ib is None or ia + ib <= 0:
        return None, None
    return ia / (ia + ib), ib / (ia + ib)


def _last(name):
    n = str(name or "").strip().split()
    return n[-1] if n else str(name or "")


def _pct(x):
    return f"{round(100 * float(x))}%" if x is not None else "—"


def _f1(x):
    return f"{float(x):.1f}" if x is not None else "—"


def _ft(inches):
    try:
        i = int(round(float(inches)))
        return f"{i // 12}'{i % 12}\""
    except Exception:
        return "—"


def _stats(g, side):
    return ((g.get("model") or {}).get(side) or {})


def _style(F):
    """One line on how a fighter wins, from their per-15 and per-minute rates."""
    td, sub, kd, sl = (F.get("td15") or 0), (F.get("sub15") or 0), (F.get("kd15") or 0), (F.get("slpm") or 0)
    if td >= 2.5 or sub >= 1.0:
        base = "a grappler first"
    elif td >= 1.3 and sl >= 4:
        base = "a mixed threat who can strike and wrestle"
    elif sl >= 5:
        base = "a high-volume striker"
    elif kd >= 0.6:
        base = "a power striker"
    else:
        base = "a measured striker"
    return base


def _streak_txt(n):
    try:
        n = int(n)
    except Exception:
        return ""
    if n >= 2:
        return f"on a {n}-fight win streak"
    if n == 1:
        return "coming off a win"
    if n == -1:
        return "coming off a loss"
    if n <= -2:
        return f"on a {abs(n)}-fight skid"
    return ""


def _scout(ref, name, F, opp, O, k):
    """Paragraphs on one fighter, from the numbers."""
    if F.get("debut"):
        p1 = (f"{name} is making a UFC debut, so the model has no UFC fight data on them: it starts them at an average "
              f"rating with average striking and grappling numbers. That's the single biggest source of uncertainty in this fight.")
        return [p1], []
    rec = F.get("ufc_record") or ""
    st = _streak_txt(F.get("streak"))
    age = F.get("age")
    p1 = (f"{name} is {_style(F)}" + (f", {rec} in the UFC" if rec else "") + (f" and {st}" if st else "") + ". "
          + _v(ref, 11 + k,
               f"They land {_f1(F.get('slpm'))} significant strikes a minute at {_pct(F.get('acc'))} accuracy and absorb {_f1(F.get('sapm'))}.",
               f"Per minute it's {_f1(F.get('slpm'))} landed to {_f1(F.get('sapm'))} absorbed, at {_pct(F.get('acc'))} accuracy.",
               f"The striking line: {_f1(F.get('slpm'))} landed and {_f1(F.get('sapm'))} absorbed per minute, {_pct(F.get('acc'))} accurate."))
    diff = None
    try:
        diff = float(F.get("slpm")) - float(F.get("sapm"))
    except Exception:
        pass
    if diff is not None:
        p1 += (" That's a positive striking differential, " + f"+{diff:.1f} a minute." if diff > 0.3 else
               " They take about as much as they give." if diff > -0.3 else
               f" That's a negative differential ({diff:.1f} a minute): they get hit more than they hit.")
    p2 = []
    td, tdd = F.get("td15"), F.get("tddef")
    if td is not None:
        p2.append(f"On the mat: {_f1(td)} takedowns per 15 minutes"
                  + (f", {_f1(F.get('sub15'))} submission attempts" if F.get("sub15") else "")
                  + (f", and they stop {_pct(tdd)} of takedowns against them." if tdd is not None else "."))
    otd = O.get("td15")
    if otd is not None and tdd is not None and float(otd) >= 1.5:
        p2.append(f"That defence matters here: {opp} shoots {_f1(otd)} takedowns per 15.")
    if F.get("kd15"):
        p2.append(f"Knockdowns: {_f1(F.get('kd15'))} per 15 minutes.")
    if age:
        p2.append(f"Age {int(age)}." + (" Fighters past 35 have historically declined fast, and the model's age curve accounts for it."
                                         if age >= 35 else ""))
    if F.get("layoff_days"):
        d = int(F["layoff_days"])
        if d >= 365:
            p2.append(f"It's been {d // 30} months since their last fight, a long layoff.")
        elif d >= 240:
            p2.append(f"About {d // 30} months out of the cage.")
    chips = []
    for kk, vv in (("UFC", F.get("ufc_record")), ("Age", int(age) if age else None),
                   ("Reach", f"{int(F['reach'])}\"" if F.get("reach") else None),
                   ("Streak", (f"W{F['streak']}" if (F.get("streak") or 0) > 0 else f"L{abs(F['streak'])}" if (F.get("streak") or 0) < 0 else None)),
                   ("Stance", (F.get("stance") or "").title() or None)):
        if vv:
            chips.append({"k": kk, "v": str(vv)})
    return [p1, " ".join(p2)], chips


def _tale(A, H, an, hn):
    """Tale of the tape rows: label, away value, home value, which is better."""
    rows = []

    def row(label, ka, fmt, better="hi"):
        a, h = A.get(ka), H.get(ka)
        if a is None and h is None:
            return
        b = None
        try:
            if a is not None and h is not None and float(a) != float(h):
                b = ("away" if float(a) > float(h) else "home") if better == "hi" else (
                    "away" if float(a) < float(h) else "home") if better == "lo" else None
        except Exception:
            b = None
        rows.append({"label": label, "away": fmt(a) if a is not None else "—", "home": fmt(h) if h is not None else "—", "better": b})
    row("UFC rating", "elo", lambda x: f"{int(round(float(x)))}")
    row("Age", "age", lambda x: f"{float(x):.0f}", "lo")
    row("Height", "height", _ft, None)
    row("Reach", "reach", lambda x: f"{int(float(x))}\"")
    row("Strikes landed / min", "slpm", _f1)
    row("Strikes absorbed / min", "sapm", _f1, "lo")
    row("Striking accuracy", "acc", _pct)
    row("Striking defence", "def", _pct)
    row("Takedowns / 15 min", "td15", _f1)
    row("Takedown defence", "tddef", _pct)
    row("Submission tries / 15", "sub15", _f1)
    row("Knockdowns / 15", "kd15", _f1)
    row("Days since last fight", "layoff_days", lambda x: f"{int(x)}", "lo")
    return rows


def build_ufc(ref, play, g, snap, rel):
    m = g.get("model") or {}
    A, H = _stats(g, "away"), _stats(g, "home")
    ga, gh = g.get("away") or {}, g.get("home") or {}
    an, hn = ga.get("name") or A.get("name") or "Fighter A", gh.get("name") or H.get("name") or "Fighter B"
    al, hl = _last(an), _last(hn)
    ph = g.get("prob_home")
    pa = (1 - ph) if ph is not None else None
    o = g.get("odds") or {}
    mh, ma = o.get("ml_home"), o.get("ml_away")
    nvh, nva = _nv(mh, ma) if (mh is not None and ma is not None) else (None, None)
    fav_side = "home" if (ph or 0.5) >= 0.5 else "away"
    fav_n, dog_n = (hl, al) if fav_side == "home" else (al, hl)
    fav_p = ph if fav_side == "home" else pa
    start = g.get("bout_iso") or g.get("kickoff_iso") or ""
    start_ct = ""
    try:
        start_ct = W._ct(start)
    except Exception:
        pass
    ev = g.get("event_label") or g.get("event_name") or "UFC"
    wc = g.get("weight_class") or ""
    notes = [" · ".join(x for x in [ev, wc, "Main event" if g.get("is_main") else ""] if x)]
    seen = set()
    m = dict(m, reasons=[r for r in (m.get("reasons") or []) if not (r.get("text") in seen or seen.add(r.get("text")))])

    # ---- the pick box: posted play, else the model's lean, else a pass
    pbox = None
    kind = None
    if play:
        side = play.get("side") if play.get("side") in ("home", "away") else (
            "home" if hl.lower() in str(play.get("pick", "")).lower() else "away")
        pbox = W._pick_box(play)
        pbox["kind"] = "moneyline"
        pbox["be"] = _imp(play.get("price"))
        pbox["team"] = hl if side == "home" else al
        kind = "lean" if play.get("lean") else "play"
        if not play.get("lean"):
            pbox["price_at"] = play.get("posted_at")
        try:
            e_ = float(play.get("edge_pct") or 0)
            sc = 0 if e_ <= 0 else 1 if e_ < 2 else 2 if e_ < 3.5 else 3 if e_ < 5 else 4 if e_ < 10 else 5
            lab = ("No edge" if sc == 0 else "Slim edge" if sc == 1 else "Solid edge" if sc in (2, 3)
                   else "Strong edge" if sc == 4 else "Outlier: verify the line")
            pbox["conf"] = {"score": sc, "label": lab, "edge": round(e_, 1), "unit": "pts over the price"}
        except Exception:
            pass
        if pbox.get("playable") and not play.get("lean"):
            pbox["kill"] = f"Worse than {W._odds(play.get('buy_price'))}: the edge is gone, pass."
    elif ph is not None and nvh is not None:
        kind = "pass"
        pbox = {"pass": True, "lean": True, "kind": "moneyline",
                "pick": f"{fav_n} is the model's side, but not at this price",
                "price": W._odds(mh if fav_side == "home" else ma), "prob": fav_p, "be": _imp(mh if fav_side == "home" else ma)}
    pick_side = None
    if play:
        pick_side = "home" if pbox.get("team") == hl else "away"
    pn = (hl if pick_side == "home" else al) if pick_side else fav_n
    pp_ = (ph if pick_side == "home" else pa) if pick_side else fav_p
    mkt_p = (nvh if pick_side == "home" else nva) if pick_side else (nvh if fav_side == "home" else nva)

    # ---- headline + dek
    if kind == "play":
        headline = _v(ref, 1, f"Why we're on {pn} at {W._odds(play.get('price'))}",
                      f"{pn} at {W._odds(play.get('price'))}: the case for the play",
                      f"{al} vs {hl}: our play is {pn}")
    elif kind == "lean":
        headline = _v(ref, 1, f"{al} vs {hl}: the model leans {pn}",
                      f"The fighter model's read on {al} vs {hl}",
                      f"{al} vs {hl} prediction: {pn} by the numbers")
    else:
        headline = _v(ref, 1, f"{al} vs {hl}: prediction and the price",
                      f"{al} vs {hl}: what the fighter model sees", f"{al} vs {hl} preview, by the numbers")
    dek_bits = []
    if pp_ is not None:
        dek_bits.append(f"The fighter model makes {pn} {_pct(pp_)} to win")
    if mkt_p is not None:
        dek_bits.append(f"the market's no-vig price says {_pct(mkt_p)}")
    dek = (", ".join(dek_bits) + ".") if dek_bits else "No price is posted for this fight yet."
    if wc:
        dek += f" {wc}{', main event' if g.get('is_main') else ''}, {ev}."

    # ---- key numbers
    keys = []
    if pp_ is not None:
        keys.append({"k": "Model", "v": _pct(pp_), "s": f"{pn} to win"})
    if mkt_p is not None:
        keys.append({"k": "Market (no-vig)", "v": _pct(mkt_p), "s": f"{W._odds(mh)} / {W._odds(ma)}" if mh is not None else ""})
    if pp_ is not None and mkt_p is not None:
        keys.append({"k": "Gap", "v": f"{100 * (pp_ - mkt_p):+.1f} pts", "s": "model minus market"})
    try:
        b = ((rel or {}).get("moneyline") or {}).get("ufc") or {}
        e_ = float((play or {}).get("edge_pct") or 0)
        lab = next((l for lo, hi, l in (((0, 2, "0-2"), (2, 4, "2-4"), (4, 6, "4-6"), (6, 8, "6-8"), (8, 100, "8+"))) if lo <= e_ < hi), None)
        bb = b.get(lab) if lab else None
        if bb and bb.get("n"):
            keys.append({"k": "UFC reads this size", "v": f"{bb['win_pct']}%", "s": f"won, {bb['n']} graded"})
    except Exception:
        pass

    # ---- sections
    sections = []
    reasons = [r for r in (m.get("reasons") or []) if r.get("text")]
    top = sorted(reasons, key=lambda r: -float(r.get("weight") or 0))[:3]
    bl = []
    if pp_ is not None:
        lead = (f"The fighter model has {pn} winning {_pct(pp_)} of the time" +
                (f", against a market that prices them at {_pct(mkt_p)} once the bookmaker's margin is taken out." if mkt_p is not None else "."))
        bl.append(lead)
    if top:
        bl.append("What drives it: " + "; ".join(r["text"].rstrip(".") for r in top) + ".")
    if kind == "play":
        bl.append(f"That gap is a {abs(100 * (pp_ - (pbox.get('be') or 0))):.1f}-point edge over the posted price of "
                  f"{W._odds(play.get('price'))}, so it went out as a {play.get('stake_u') or 1:g}-unit play, graded at that price.")
    elif kind == "lean":
        bl.append("It's a lean, not a posted play: the edge or the price doesn't clear the bar for a stake.")
    elif kind == "pass" and pp_ is not None:
        bl.append(f"At {pbox['price']} the price already says what the model says, or more, so there's no bet here.")
    sections.append({"id": "bottom", "title": "Bottom line", "paras": bl})

    tale = _tale(A, H, an, hn)
    if tale:
        sections.append({"id": "matchup", "title": "Tale of the tape", "tale": tale, "teams": [al, hl]})

    if reasons:
        sections.append({"id": "angles", "title": "What the model weighs",
                         "bullets": [f"{r['text'].rstrip('.')}: favors {hl if r.get('side') == 'a' else al}"
                                     + f" (weight {float(r.get('weight') or 0):.2f})" for r in reasons[:6]]})

    for side, nm, F, onm, O, k in (("away", an, A, hl, H, 1), ("home", hn, H, al, A, 2)):
        paras, chips = _scout(ref, nm, F, onm, O, k)
        sections.append({"id": f"team-{side}", "title": f"Scouting {nm}", "paras": paras, "chips": chips})

    mk = []
    if snap and snap.get("ml_home_open") is not None and snap.get("ml_away_open") is not None:
        oh, oa = _nv(snap["ml_home_open"], snap["ml_away_open"])
        if oh is not None and nvh is not None:
            mv = 100 * ((nvh if (pick_side or fav_side) == "home" else nva) - (oh if (pick_side or fav_side) == "home" else oa))
            mk.append(f"{pn} opened at {W._odds(snap['ml_home_open'] if (pick_side or fav_side) == 'home' else snap['ml_away_open'])}"
                      f" and is {W._odds(mh if (pick_side or fav_side) == 'home' else ma)} now: "
                      + ("the market has moved toward them" if mv > 0.5 else "the market has moved away from them" if mv < -0.5 else "barely moved")
                      + (f" ({mv:+.1f} points of no-vig probability)." if abs(mv) > 0.5 else "."))
    if mh is not None and ma is not None:
        mk.append(f"Best prices we track: {hl} {W._odds(mh)}" + (f" ({o.get('ml_home_book')})" if o.get("ml_home_book") else "")
                  + f", {al} {W._odds(ma)}" + (f" ({o.get('ml_away_book')})" if o.get("ml_away_book") else "") + ".")
    if mk:
        sections.append({"id": "market", "title": "The market", "paras": mk})

    risks = []
    if A.get("debut") or H.get("debut"):
        risks.append("A UFC debut: the model has no UFC numbers on " + (an if A.get("debut") else hn) + ", so its read is closer to a coin flip than the percentages suggest.")
    for nm, F in ((an, A), (hn, H)):
        if (F.get("layoff_days") or 0) >= 365:
            risks.append(f"{nm} hasn't fought in over a year: ring rust is real and hard to measure.")
        if (F.get("age") or 0) >= 36:
            risks.append(f"{nm} is {int(F['age'])}: decline can come suddenly.")
    if "catch" in wc.lower():
        risks.append("A catch-weight bout usually means a missed weight cut or a short-notice change.")
    risks.append("One punch or one scramble can end any fight: even a 70% read loses three times in ten.")
    sections.append({"id": "risks", "title": "What could go wrong", "bullets": risks})

    if kind == "play":
        verdict = [f"{pn} at {W._odds(play.get('price'))}, {play.get('stake_u') or 1:g} unit{'s' if (play.get('stake_u') or 1) != 1 else ''}. "
                   "Locked when posted and graded at that price, win or lose."]
    elif kind == "lean":
        verdict = [f"The model leans {pn}, but it isn't a posted play and carries no stake."]
    elif kind == "pass":
        verdict = ["No play: the price matches the model's read."]
    else:
        verdict = ["No price yet. This page fills in once books post the fight."]
    sections.append({"id": "verdict", "title": "Verdict", "paras": verdict})

    teaser = " ".join(x for x in [dek] + bl[:1] if x)[:320]
    head = {"sport": "ufc", "away": {"name": an, "short": al, "record": A.get("ufc_record") and f"UFC {A.get('ufc_record')}" or ga.get("record"),
                                     "logo": ga.get("img"), "ui": "#c0463c"},
            "home": {"name": hn, "short": hl, "record": H.get("ufc_record") and f"UFC {H.get('ufc_record')}" or gh.get("record"),
                     "logo": gh.get("img"), "ui": "#3c6fc0"},
            "neutral": True, "headline": headline, "dek": dek, "start": start.replace("Z", ""), "start_ct": start_ct,
            "venue": ev, "notes": notes}
    return {"sport": "ufc", "ref": str(ref), "head": head, "pick": pbox, "keys": keys[:4], "ruler": None,
            "sections": sections, "teaser": teaser,
            "generated_at": dt.datetime.utcnow().isoformat() + "Z",
            "pregame": str(g.get("status") or "").lower() in ("scheduled", "pre", ""),
            "warnings": [], "go": [("fight", "Fight page")],
            "sources": ["UFC Stats (career fight statistics)", "ESPN (card, records, odds)",
                        "Line Logic fighter model, line history and graded results"]}
