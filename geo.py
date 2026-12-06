"""
geo.py — where games are played and how far each team traveled.

Neutral-site games (bowls, conference title games, early-season tournaments,
the NCAA tournament) are rarely neutral in practice: a team playing a few hours
from campus brings the crowd. This module turns a venue's city/state and each
team's home city into miles, and miles into a proximity score.

  us_cities.json        "city|ST" -> [lat, lon] for US places with 500+ people
  team_homes_<sport>.json  team id -> {"city","state","lat","lon"} (learned from
                        each team's home games; see fit_proximity.py / learn_homes)
"""
from __future__ import annotations

import json
import math
import os
import re

_HERE = os.path.dirname(os.path.abspath(__file__))
_CITIES = None
_HOMES: dict = {}

STATE_CENTROIDS = {
    "AL": (32.8, -86.8), "AK": (64.7, -152.0), "AZ": (34.3, -111.7), "AR": (34.9, -92.4), "CA": (37.2, -119.5),
    "CO": (39.0, -105.5), "CT": (41.6, -72.7), "DE": (39.0, -75.5), "DC": (38.9, -77.0), "FL": (28.6, -82.4),
    "GA": (32.7, -83.4), "HI": (20.8, -156.3), "ID": (44.4, -114.6), "IL": (40.0, -89.2), "IN": (39.9, -86.3),
    "IA": (42.1, -93.5), "KS": (38.5, -98.4), "KY": (37.5, -85.3), "LA": (31.1, -92.0), "ME": (45.4, -69.2),
    "MD": (39.0, -76.8), "MA": (42.3, -71.8), "MI": (44.3, -85.4), "MN": (46.3, -94.3), "MS": (32.7, -89.7),
    "MO": (38.4, -92.5), "MT": (47.0, -109.6), "NE": (41.5, -99.8), "NV": (39.3, -116.6), "NH": (43.7, -71.6),
    "NJ": (40.2, -74.7), "NM": (34.4, -106.1), "NY": (42.9, -75.5), "NC": (35.6, -79.4), "ND": (47.5, -100.5),
    "OH": (40.3, -82.8), "OK": (35.6, -97.5), "OR": (43.9, -120.6), "PA": (40.9, -77.8), "RI": (41.7, -71.5),
    "SC": (33.9, -80.9), "SD": (44.4, -100.2), "TN": (35.9, -86.4), "TX": (31.5, -99.3), "UT": (39.3, -111.7),
    "VT": (44.1, -72.7), "VA": (37.5, -78.9), "WA": (47.4, -120.5), "WV": (38.6, -80.6), "WI": (44.6, -89.9),
    "WY": (43.0, -107.6), "PR": (18.2, -66.5),
}
_STATE_NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO",
    "connecticut": "CT", "delaware": "DE", "district of columbia": "DC", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA",
    "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO", "montana": "MT",
    "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC", "south dakota": "SD",
    "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY", "puerto rico": "PR",
}


def _norm_city(c):
    c = (c or "").lower().replace("saint ", "st ").replace("st. ", "st ").replace("ft. ", "fort ")
    return re.sub(r"[^a-z ]", "", c).strip()


def norm_state(s):
    s = (s or "").strip()
    if len(s) == 2 and s.upper() in STATE_CENTROIDS:
        return s.upper()
    return _STATE_NAMES.get(s.lower())


def locate(city, state):
    """(lat, lon) of a US city, the state's middle if the city is unknown, or None
    (outside the US / no state)."""
    global _CITIES
    st = norm_state(state)
    if not st:
        return None
    if _CITIES is None:
        try:
            with open(os.path.join(_HERE, "us_cities.json")) as f:
                _CITIES = json.load(f)
        except Exception:
            _CITIES = {}
    hit = _CITIES.get(f"{_norm_city(city)}|{st}")
    if hit:
        return float(hit[0]), float(hit[1])
    return STATE_CENTROIDS.get(st)


def miles(a, b):
    if not a or not b:
        return None
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(min(1.0, h)))


def proximity(d, scale=250.0):
    """1 at the venue's doorstep, fading with distance (~0.37 at `scale` miles,
    ~0 past ~1,000). Unknown distance counts as far away."""
    if d is None:
        return 0.0
    return math.exp(-float(d) / scale)


def homes(sport):
    if sport not in _HOMES:
        try:
            with open(os.path.join(_HERE, f"team_homes_{sport}.json")) as f:
                _HOMES[sport] = json.load(f)
        except Exception:
            _HOMES[sport] = {}
    return _HOMES[sport]


def neutral_edge(sport, home_id, away_id, venue_city, venue_state, scale=250.0):
    """(proximity difference home-minus-away, home miles, away miles) for a
    neutral-site game, or None when the venue or either team's home is unknown."""
    v = locate(venue_city, venue_state)
    if v is None:
        return None
    hm = homes(sport)
    th, ta = hm.get(str(home_id)), hm.get(str(away_id))
    if not th or not ta:
        return None
    dh = miles(v, (th["lat"], th["lon"]))
    da = miles(v, (ta["lat"], ta["lon"]))
    return proximity(dh, scale) - proximity(da, scale), dh, da
