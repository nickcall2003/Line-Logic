"""Build odds.csv (Kalshi NBA player props, last real price before tip-off on
both sides, settled result) and stats.csv (ESPN box scores, one row per player
per game) for the 2026-27 season so far, then join them on game + player.

Outputs go to shots/ (public data only): espn_games.csv, stats.csv,
kalshi_markets.csv, odds.csv, props.csv (joined), build_report.json.
"""
import csv, datetime as dt, json, os, re, sys, time, unicodedata
import httpx

OUT = "shots"
os.makedirs(OUT, exist_ok=True)
SEASON_START = dt.date(2026, 10, 20)
# through yesterday by default; PROPS_TODAY=2026-12-27 rebuilds the original window
TODAY = dt.date.fromisoformat(os.environ["PROPS_TODAY"]) if os.environ.get("PROPS_TODAY") else dt.date.today()
K = "https://api.elections.kalshi.com/trade-api/v2"
E = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
SERIES = {"KXNBAPTS": "pts", "KXNBAREB": "reb", "KXNBAAST": "ast", "KXNBA3PT": "3pm", "KXNBAPRA": "pra"}
c = httpx.Client(timeout=30, headers={"User-Agent": "LineLogicResearch/1.0"})
_last = [0.0]


def get(url, **q):
    for i in range(8):
        gap = time.time() - _last[0]
        if gap < 0.07:
            time.sleep(0.07 - gap)
        _last[0] = time.time()
        try:
            r = c.get(url, params=q)
        except Exception as e:
            time.sleep(1 + i); continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(2 + 2 * i); continue
        if r.status_code >= 400:
            return None
        return r.json()
    return None


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z ]", "", s.replace("-", " "))
    s = re.sub(r"\b(jr|sr|ii|iii|iv)\b", "", s)
    return " ".join(s.split())


def ts(x):
    return dt.datetime.fromisoformat(x.replace("Z", "+00:00"))


# ---------------------------------------------------------------- ESPN
def espn():
    games, stats = [], []
    d = SEASON_START
    ids = []
    while d <= TODAY:
        j = get(E + "/scoreboard", dates=d.strftime("%Y%m%d"), limit=50) or {}
        for ev in j.get("events") or []:
            st = (ev.get("status") or {}).get("type") or {}
            if not st.get("completed"):
                continue
            comp = (ev.get("competitions") or [{}])[0]
            if (comp.get("type") or {}).get("abbreviation") in ("ALLSTAR",):
                continue
            ids.append((ev["id"], ev["date"], comp))
        d += dt.timedelta(days=1)
    print("espn completed games", len(ids), flush=True)
    for gid, gdate, comp in ids:
        s = get(E + "/summary", event=gid) or {}
        teams = {}
        for t in comp.get("competitors") or []:
            teams[t["homeAway"]] = {"id": t["team"]["id"], "abbr": t["team"]["abbreviation"],
                                    "score": int(t.get("score") or 0)}
        spread = total = None
        fav = None
        for pc in s.get("pickcenter") or []:
            if pc.get("spread") is not None and spread is None:
                spread = pc.get("spread")            # home spread (negative = home favored)
                total = pc.get("overUnder")
                fav = "home" if (pc.get("homeTeamOdds") or {}).get("favorite") else (
                    "away" if (pc.get("awayTeamOdds") or {}).get("favorite") else None)
        games.append({"game_id": gid, "start_utc": gdate, "home": teams.get("home", {}).get("abbr"),
                      "away": teams.get("away", {}).get("abbr"), "home_score": teams.get("home", {}).get("score"),
                      "away_score": teams.get("away", {}).get("score"), "home_spread": spread, "total": total,
                      "fav": fav})
        for tb in (s.get("boxscore") or {}).get("players") or []:
            tabbr = (tb.get("team") or {}).get("abbreviation")
            side = "home" if tabbr == teams.get("home", {}).get("abbr") else "away"
            for blk in tb.get("statistics") or []:
                keys = blk.get("keys") or blk.get("labels") or []
                for a in blk.get("athletes") or []:
                    ath = a.get("athlete") or {}
                    vals = a.get("stats") or []
                    row = dict(zip(keys, vals))
                    if not vals or a.get("didNotPlay"):
                        continue

                    def num(k, alt=None):
                        v = row.get(k, row.get(alt) if alt else None)
                        try:
                            return float(str(v).split("-")[0])
                        except Exception:
                            return None
                    mins = num("minutes", "MIN")
                    pts, reb, ast = num("points", "PTS"), num("rebounds", "REB"), num("assists", "AST")
                    tpm = None
                    for k in ("threePointFieldGoalsMade-threePointFieldGoalsAttempted", "3PT"):
                        if k in row:
                            try:
                                tpm = float(str(row[k]).split("-")[0])
                            except Exception:
                                pass
                    stats.append({"game_id": gid, "start_utc": gdate, "team": tabbr, "home": int(side == "home"),
                                  "opp": teams.get("away" if side == "home" else "home", {}).get("abbr"),
                                  "athlete_id": ath.get("id"), "name": ath.get("displayName"),
                                  "starter": int(bool(a.get("starter"))), "min": mins, "pts": pts, "reb": reb,
                                  "ast": ast, "3pm": tpm})
    return games, stats


# ---------------------------------------------------------------- Kalshi
def kalshi_markets():
    rows = []
    for ser, stat in SERIES.items():
        for path in ("/markets", "/historical/markets"):
            cur = None
            n = 0
            while True:
                q = {"series_ticker": ser, "limit": 1000}
                if path == "/markets":
                    q["status"] = "settled"
                if cur:
                    q["cursor"] = cur
                j = get(K + path, **q)
                if not j:
                    break
                for m in j.get("markets") or []:
                    ct = m.get("close_time") or ""
                    if not ct or ts(ct).date() < SEASON_START:
                        continue
                    t = m.get("title") or ""
                    mm = re.match(r"^(.*?):\s*(\d+)\+", t)
                    player = mm.group(1).strip() if mm else None
                    team = None
                    parts = (m.get("ticker") or "").split("-")
                    if len(parts) >= 3:
                        team = re.match(r"^[A-Z]{2,3}", parts[2]).group(0) if re.match(r"^[A-Z]{2,3}", parts[2]) else None
                    rows.append({"ticker": m.get("ticker"), "event": m.get("event_ticker"), "series": ser, "stat": stat,
                                 "player": player, "team_k": team, "line": m.get("floor_strike"),
                                 "created": m.get("created_time"), "open": m.get("open_time"), "close": ct,
                                 "result": m.get("result"), "actual": m.get("expiration_value"),
                                 "volume": m.get("volume_fp") or m.get("volume"), "hist": int(path != "/markets")})
                    n += 1
                cur = j.get("cursor")
                if not cur:
                    break
            print(ser, path, n, flush=True)
    seen, out = set(), []
    for r in rows:
        if r["ticker"] in seen:
            continue
        seen.add(r["ticker"]); out.append(r)
    return out


def last_quote(cands, tip):
    """Last 1-minute candle at or before tip-off: (yes_bid, yes_ask, minutes before tip)."""
    best = None
    for cd in cands or []:
        e = cd.get("end_period_ts")
        if e is None or e > tip:
            continue
        if best is None or e > best["end_period_ts"]:
            best = cd
    if not best:
        return None
    try:
        b = float((best.get("yes_bid") or {}).get("close_dollars") or 0)
        a = float((best.get("yes_ask") or {}).get("close_dollars") or 0)
    except Exception:
        return None
    return b, a, (tip - best["end_period_ts"]) / 60.0


def main():
    stage = sys.argv[1] if len(sys.argv) > 1 else "all"
    report = {}
    if stage in ("all", "espn"):
        games, stats = espn()
        for name, rows in (("espn_games.csv", games), ("stats.csv", stats)):
            with open(os.path.join(OUT, name), "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
        report["espn_games"] = len(games); report["stats_rows"] = len(stats)
        print("espn done", len(games), len(stats), flush=True)
    games = list(csv.DictReader(open(os.path.join(OUT, "espn_games.csv"))))
    if stage in ("all", "kalshi"):
        mk = kalshi_markets()
        with open(os.path.join(OUT, "kalshi_markets.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(mk[0].keys())); w.writeheader(); w.writerows(mk)
        report["kalshi_markets"] = len(mk)
    mk = list(csv.DictReader(open(os.path.join(OUT, "kalshi_markets.csv"))))
    # map Kalshi events to ESPN games: date in the ticker (US date) + team codes
    abbr_alias = {"GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "UTAH": "UTA", "WSH": "WAS", "PHX": "PHX"}
    by_key = {}
    for g in games:
        d_utc = ts(g["start_utc"])
        d_local = (d_utc - dt.timedelta(hours=8)).date()
        for d in (d_local, d_utc.date()):
            h = abbr_alias.get(g["home"], g["home"]); a = abbr_alias.get(g["away"], g["away"])
            by_key[(d.isoformat(), frozenset((h, a)))] = g
    mon = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}
    ev_game, ev_miss = {}, set()
    for m in mk:
        ev = m["event"]
        if ev in ev_game or ev in ev_miss:
            continue
        code = ev.split("-")[1]                    # 26DEC27OKCHOU
        mm = re.match(r"^(\d{2})([A-Z]{3})(\d{2})([A-Z]+)$", code)
        if not mm:
            ev_miss.add(ev); continue
        d = dt.date(2000 + int(mm.group(1)), mon[mm.group(2)], int(mm.group(3))).isoformat()
        teams = mm.group(4)
        found = None
        for i in (2, 3):
            for j in (2, 3):
                if i + j == len(teams):
                    k = (d, frozenset((teams[:i], teams[i:])))
                    if k in by_key:
                        found = by_key[k]
        if found:
            ev_game[ev] = found
        else:
            ev_miss.add(ev)
    report["kalshi_events_matched"] = len(ev_game); report["kalshi_events_unmatched"] = len(ev_miss)
    report["unmatched_event_examples"] = sorted(ev_miss)[:15]
    # quotes at tip-off: only the two strikes nearest the player's average before
    # this game (the main line sits there), per player-stat-game
    if stage in ("all", "kalshi", "quotes"):
        st = list(csv.DictReader(open(os.path.join(OUT, "stats.csv"))))
        hist_by = {}
        for r in sorted(st, key=lambda r: r["start_utc"]):
            k = (norm(r["name"]), r["team"])
            hist_by.setdefault(k, []).append(r)
        def avg_before(name, team, start, stat):
            rows = hist_by.get((norm(name), abbr_alias.get(team, team))) or hist_by.get((norm(name), team)) or []
            vals = []
            for r in rows:
                if r["start_utc"] >= start:
                    break
                try:
                    if stat == "pra":
                        v = float(r["pts"]) + float(r["reb"]) + float(r["ast"])
                    else:
                        v = float(r[stat])
                    if float(r["min"] or 0) > 0:
                        vals.append(v)
                except Exception:
                    pass
            return (sum(vals) / len(vals)) if len(vals) >= 3 else None
        groups = {}
        for m in mk:
            g = ev_game.get(m["event"])
            if not g:
                continue
            tip = int(ts(g["start_utc"]).timestamp())
            if ts(m["open"]).timestamp() >= tip - 60:
                continue                            # created in-game: never priced before tip
            groups.setdefault((m["event"], m["player"], m["stat"]), []).append((m, g, tip))
        need = []
        inv_alias = {v: k for k, v in abbr_alias.items()}
        for (ev, player, stat), lst in groups.items():
            m0, g0, tip0 = lst[0]
            tk = m0["team_k"]
            a = avg_before(player, inv_alias.get(tk, tk), g0["start_utc"], stat)
            if a is None:
                a = avg_before(player, tk, g0["start_utc"], stat)
            if a is None:
                continue
            lst.sort(key=lambda x: abs(float(x[0]["line"]) - a))
            need += lst[:2]
        report["markets_open_before_tip"] = sum(len(v) for v in groups.values())
        report["markets_priced"] = len(need)
        print("markets open before tip", report["markets_open_before_tip"], "to price", len(need), flush=True)
        quotes = {}
        live = [x for x in need if x[0]["hist"] == "0"]
        hist = [x for x in need if x[0]["hist"] == "1"]
        from collections import defaultdict
        by_tip = defaultdict(list)
        for m, g, tip in live:
            by_tip[tip].append(m)
        nb = 0
        for tip, ms in by_tip.items():
            for i in range(0, len(ms), 100):
                chunk = ms[i:i + 100]
                j = get(K + "/markets/candlesticks", market_tickers=",".join(x["ticker"] for x in chunk),
                        start_ts=tip - 3600, end_ts=tip, period_interval=1) or {}
                got = 0
                for blk in j.get("markets") or []:
                    tk = blk.get("market_ticker") or blk.get("ticker")
                    q = last_quote(blk.get("candlesticks"), tip)
                    if tk and q:
                        quotes[tk] = q; got += 1
                if not got:
                    for x in chunk:                 # batch shape not as expected: one by one
                        ser = x["ticker"].split("-")[0]
                        jj = get(K + f"/series/{ser}/markets/{x['ticker']}/candlesticks", start_ts=tip - 3600,
                                 end_ts=tip, period_interval=1) or {}
                        q = last_quote(jj.get("candlesticks"), tip)
                        if q:
                            quotes[x["ticker"]] = q
                nb += 1
                if nb % 50 == 0:
                    print("live batches", nb, "quotes", len(quotes), flush=True)
        print("live quotes", len(quotes), "of", len(live), flush=True)
        for n, (m, g, tip) in enumerate(hist):
            j = get(K + f"/historical/markets/{m['ticker']}/candlesticks", start_ts=tip - 3600, end_ts=tip,
                    period_interval=1) or {}
            q = last_quote(j.get("candlesticks"), tip)
            if q:
                quotes[m["ticker"]] = q
            if n % 2000 == 0:
                print("hist", n, len(hist), len(quotes), flush=True)
        rows = []
        for m, g, tip in need:
            q = quotes.get(m["ticker"])
            if not q:
                continue
            b, a, age = q
            rows.append({"ticker": m["ticker"], "game_id": g["game_id"], "start_utc": g["start_utc"],
                         "stat": m["stat"], "player": m["player"], "team_k": m["team_k"], "line": m["line"],
                         "yes_bid": b, "yes_ask": a, "quote_age_min": round(age, 1), "result": m["result"],
                         "actual": m["actual"], "volume": m["volume"]})
        with open(os.path.join(OUT, "odds.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
        report["odds_rows"] = len(rows)
    json.dump(report, open(os.path.join(OUT, "build_report.json"), "w"), indent=1)
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
