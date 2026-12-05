"""
prop_value.py — turn a player projection + a sportsbook prop into a calibrated
probability, a no-vig edge, and a bet-quality Logic Score.

WHY (Dec 2026 audit of 17,627 graded props):
  * OVER leans hit 45.9% (-13% ROI); UNDER leans hit 58.6%. Projections are
    season/recent MEANS, and prop outcomes are right-skewed (median < mean), so
    a mean-based projection sits above the book's (median-ish) line far too
    often -> a structural OVER bias.
  * The old Logic Score was 62% player talent + 38% matchup and never looked
    at the line or the price, so it ranked stars first -> "chalky".

WHAT THIS DOES
  1. calibrated_mean(): pull the projection toward the book line (the market is
     the strongest single predictor) and remove the measured over-bias.
  2. p_over(): a proper distribution (Poisson for low counts, normal with a
     per-stat spread otherwise) instead of the old steep logistic.
  3. edge vs the NO-VIG price on each side; pick the better side (OVER or UNDER).
  4. value_score(): 0-100 bet-quality score from that edge (50 = no edge).

Parameters were fit on graded, PRICED book props (see /api/props/calib); they
are module constants so they can be refit without touching callers.
"""
from __future__ import annotations

import math
import re

# Fit Dec 2026 on 5,613 graded, PRICED book props (/api/props/calib): the book
# line alone beat the raw projection on log-loss for every family (points
# 0.693 vs 0.966). Best weights were ~0 for points/rebounds and 0.25 for
# assists, so the projection only TILTS the market here — shrunk further for
# safety. The edge left is mostly real price: the best book vs the consensus
# no-vig fair price (line shopping), plus that small model tilt.
BIAS = {"assists": 1.04, "default": 1.0}
MODEL_WEIGHT = 0.25
WEIGHT = {"points": 0.15, "rebounds": 0.10, "assists": 0.30, "threes": 0.20}
# outcome spread as a fraction of the mean, by stat family
CV = {"points": 0.30, "rebounds": 0.40, "assists": 0.45, "threes": 0.60,
      "pra": 0.26, "pr": 0.28, "pa": 0.28, "ra": 0.35,
      "yards": 0.45, "receptions": 0.40, "shots": 0.45, "strikeouts": 0.35,
      "default": 0.40}


def stat_family(stat):
    s = re.sub(r"[^a-z0-9]", "", (stat or "").lower())
    if "pointsreboundsassists" in s or s in ("pra",):
        return "pra"
    if "pointsrebounds" in s or s == "pr":
        return "pr"
    if "pointsassists" in s or s == "pa":
        return "pa"
    if "reboundsassists" in s or s == "ra":
        return "ra"
    if "three" in s or "3pm" in s or "fg3" in s:
        return "threes"
    if "rebound" in s:
        return "rebounds"
    if "assist" in s:
        return "assists"
    if "point" in s:
        return "points"
    if "yard" in s:
        return "yards"
    if "reception" in s:
        return "receptions"
    if "shot" in s or "sog" in s:
        return "shots"
    if "strikeout" in s:
        return "strikeouts"
    return "default"


def _ncdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _poisson_over(lam, line):
    if lam <= 0:
        return 0.0
    k = math.floor(line)
    term = math.exp(-lam)
    cdf = term
    for n in range(1, k + 1):
        term *= lam / n
        cdf += term
    return max(0.0, min(1.0, 1.0 - cdf))


def calibrated_mean(proj, line, stat=None, bias=None, weight=None):
    fam = stat_family(stat)
    b = BIAS.get(fam, BIAS["default"]) if bias is None else bias
    w = WEIGHT.get(fam, MODEL_WEIGHT) if weight is None else weight
    return line + w * (float(proj) * b - line)


def p_over(mean, line, stat=None):
    fam = stat_family(stat)
    if line <= 6.5 and fam in ("threes", "assists", "rebounds", "receptions", "shots",
                               "strikeouts", "default"):
        return _poisson_over(mean, line)
    sd = max(1.0, CV.get(fam, CV["default"]) * max(mean, 0.5))
    return _ncdf((mean - line) / sd)


def implied(odds):
    try:
        o = float(odds)
    except (TypeError, ValueError):
        return None
    if abs(o) < 100:
        return None
    return 100.0 / (o + 100.0) if o > 0 else (-o) / ((-o) + 100.0)


def no_vig(over_odds, under_odds):
    io, iu = implied(over_odds), implied(under_odds)
    if io and iu:
        return io / (io + iu), iu / (io + iu)
    if io:
        return io / 1.045, 1 - io / 1.045
    if iu:
        return 1 - iu / 1.045, iu / 1.045
    return 0.5, 0.5


def evaluate(proj, line, stat=None, over_odds=None, under_odds=None,
             over_best=None, under_best=None):
    """Best side for one prop. Fair probability = the consensus no-vig price,
    tilted by the calibrated projection; edge = that probability minus the
    implied probability of the BEST available price on the side.
    Returns dict(side, p, p_over, edge_pp, mean, odds) or None."""
    try:
        proj, line = float(proj), float(line)
    except (TypeError, ValueError):
        return None
    nvo, nvu = no_vig(over_odds, under_odds)
    mean = calibrated_mean(proj, line, stat)
    # the model tilt is applied around the market's own fair probability
    tilt = p_over(mean, line, stat) - p_over(line, line, stat)
    po = max(0.02, min(0.98, nvo + tilt))
    io = implied(over_best if over_best is not None else over_odds) or nvo * 1.045
    iu = implied(under_best if under_best is not None else under_odds) or nvu * 1.045
    eo, eu = po - io, (1 - po) - iu
    # a "best price" 6+ points better than consensus is a different line or a
    # stale quote: price at the consensus instead (mirrors the site's JS)
    ob, ub = (over_best if over_best is not None else over_odds), (under_best if under_best is not None else under_odds)
    eoc = po - (implied(over_odds) or nvo * 1.045)
    euc = (1 - po) - (implied(under_odds) or nvu * 1.045)
    if eo - eoc > 0.06:
        eo, ob = eoc, over_odds
    if eu - euc > 0.06:
        eu, ub = euc, under_odds
    side = "OVER" if eo >= eu else "UNDER"
    edge = eo if side == "OVER" else eu
    return {"side": side, "p": round(po if side == "OVER" else 1 - po, 3),
            "p_over": round(po, 3), "edge_pp": round(100 * edge, 1),
            "mean": round(mean, 2), "suspect": edge > 0.15,
            "odds": ob if side == "OVER" else ub}


def value_score(edge_pp, matchup=None):
    """0-100 bet quality at the best price. 50 = break-even after the vig;
    each point of edge ~ 5 score points; a small matchup tilt breaks ties."""
    e = float(edge_pp)
    if e > 15:
        e = 0.0                    # an "edge" that big is a bad line, not value
    s = 50.0 + 5.0 * min(e, 10.0)
    if matchup is not None:
        s += 0.08 * (float(matchup) - 50.0)
    return round(max(1.0, min(99.0, s)), 1)


_NORM = re.compile(r"[^a-z]")


def _pn(s):
    return _NORM.sub("", (s or "").lower())


# card projection key -> substrings of the book prop label
_MATCH = {"points": ["point"], "rebounds": ["rebound"], "assists": ["assist"],
          "threes": ["three", "3pt", "3-pt", "threes"], "pra": ["points + rebounds + assists", "pts+reb+ast", "pra"],
          "pr": ["points + rebounds", "pts+reb"], "pa": ["points + assists", "pts+ast"],
          "ra": ["rebounds + assists", "reb+ast"], "receptions": ["reception"],
          "rec_yds": ["receiving yard"], "rush_yds": ["rushing yard"], "pass_yds": ["passing yard"],
          "shots": ["shots on goal", "shots"], "strikeouts": ["strikeout"], "hits": ["hits"]}


def rescore_cards(cards, props, sport=None):
    """Re-rank Player Edge cards by the value of their best real prop.
    Keeps the old score as talent_score; adds best_bet. Cards with no posted
    line get a neutral-low score so a real edge always outranks a star with no
    line. Never raises."""
    try:
        by_player = {}
        for p in props or []:
            by_player.setdefault(_pn(p.get("player")), []).append(p)
        for c in cards or []:
            c.setdefault("talent_score", c.get("logic_score"))
            projs = c.get("projections") or {}
            best = None
            for key, val in projs.items():
                if val is None:
                    continue
                want = _MATCH.get(key)
                if not want:
                    continue
                for p in by_player.get(_pn(c.get("player")), []):
                    lab = (p.get("label") or p.get("stat") or "").lower()
                    combo = "+" in lab or "&" in lab
                    if key in ("points", "rebounds", "assists") and combo:
                        continue
                    if not any(w in lab for w in want) or p.get("line") is None:
                        continue
                    ev = evaluate(val, p["line"], key, p.get("over_odds"), p.get("under_odds"),
                                  p.get("over_best_odds"), p.get("under_best_odds"))
                    if ev and (best is None or ev["edge_pp"] > best["edge_pp"]):
                        best = dict(ev, stat=key, label=p.get("label") or key, line=p["line"],
                                    book=(p.get("over_book") if ev["side"] == "OVER" else p.get("under_book")))
                    break
            if best:
                c["best_bet"] = best
                c["logic_score"] = value_score(best["edge_pp"], c.get("opportunity"))
            else:
                c["best_bet"] = None
                c["logic_score"] = round(min(49.0, 35.0 + 0.1 * float(c.get("talent_score") or 50)), 1)
        cards.sort(key=lambda c: c.get("logic_score") or 0, reverse=True)
        for i, c in enumerate(cards, 1):
            c["rank"] = i
    except Exception as e:
        print(f"[prop_value] rescore failed: {e}")
    return cards
