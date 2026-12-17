"""
seo_pages.py
------------
Server-rendered, indexable SEO landing pages + sitemap/robots.

Why this exists (growth plan #1 traffic lever): the main site is a single-page
app, so Google only ever saw one page ("/"). These are real, crawlable URLs that
target high-intent searches ("nfl predictions today", "nfl player prop
projections", "sports model track record") and funnel visitors into the live
board (/#<sport>) and the Discord. Each page:

  * has its own <title>, meta description, canonical + OG/Twitter cards
  * ships FAQ + WebPage JSON-LD (rich-result eligible)
  * pulls its OWN sport's live record from /api/accuracy, so the page is unique,
    always fresh, and shows real W-L / units / ROI as proof (not thin boilerplate)
  * cross-links every sibling page (internal link graph) + CTAs to board + Discord

Register in main.py:  from seo_pages import router as seo_router; app.include_router(seo_router)
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

router = APIRouter()

BASE = "https://www.thelinelogic.com"
OG_IMG = BASE + "/og-image.png"
DISCORD = "https://discord.gg/WmpF9GdWGE"

# ---- page catalog -----------------------------------------------------------
# slug -> config. Predictions + props pages share a builder; track-record is its own.
import datetime as _dt
import json
import re

_SPORTS = {
    "nfl": "NFL",
    "nba": "NBA",
    "mlb": "MLB",
    "nhl": "NHL",
    "ncaaf": "College Football",
    "ncaab": "College Basketball",
    "soccer": "Soccer",
}
# URL slug per predictions page (SEO: spell out college football, not "ncaaf").
_PRED_SLUG = {
    "nfl": "nfl-predictions",
    "nba": "nba-predictions",
    "mlb": "mlb-predictions",
    "nhl": "nhl-predictions",
    "ncaaf": "college-football-predictions",
    "ncaab": "college-basketball-predictions",
    "soccer": "soccer-predictions",
}
# Short label for the (horizontally scrolling) top nav.
_NAV_LABEL = {"nfl": "NFL", "nba": "NBA", "mlb": "MLB", "nhl": "NHL",
              "ncaaf": "CFB", "ncaab": "CBB", "soccer": "Soccer"}
# which sports get a "player props" page too
_PROP_SPORTS = ["nfl", "nba"]


def _labor_day(y):
    d = _dt.date(y, 9, 1)
    while d.weekday() != 0:  # 0 = Monday
        d += _dt.timedelta(days=1)
    return d


def _nfl_week(today=None):
    """Current NFL regular-season week (1-18), or None out of season.
    NFL opener = Thursday after Labor Day (Labor Day + 3 days). Lets the NFL
    page auto-title 'NFL Week N Predictions' — the exact phrase people search —
    and roll over on its own each week, no manual edits."""
    today = today or _dt.date.today()
    opener = _labor_day(today.year) + _dt.timedelta(days=3)
    if today < opener:  # before this year's opener — maybe still last season's playoffs run
        opener_prev = _labor_day(today.year - 1) + _dt.timedelta(days=3)
        if today >= opener_prev:
            opener = opener_prev
        else:
            return None
    n = (today - opener).days // 7 + 1
    return n if 1 <= n <= 18 else None

# Human intent copy per sport (kept honest + specific; no guaranteed-winner hype).
_SPORT_BLURB = {
    "nfl": "Every NFL game gets a model projection — a fair spread, total and win "
           "probability built from team ratings, matchup and current injuries — "
           "then compared against the live market to find where the number is off.",
    "nba": "Every NBA game gets a model line — projected margin, total and win "
           "probability from team ratings, pace, rest and injuries — stacked against "
           "the market so you can see which side the number actually favors.",
    "mlb": "Every MLB game gets a model price — projected run total and win "
           "probability built from the starters, lineups, park and bullpen — then "
           "measured against the market to surface real edges, not gut calls.",
    "nhl": "Every NHL game gets a model line — projected goals, win probability and "
           "puck-line value from team ratings, goaltending and injuries — compared "
           "against the market to find mispriced sides and totals.",
    "ncaaf": "Every FBS college football game gets a model line — projected spread, "
           "total and win probability from team ratings, matchup and injuries — then "
           "compared against the market across the whole Saturday slate to find the edges.",
    "ncaab": "Every Division I college basketball game gets a model line — projected "
           "margin and win probability from adjusted efficiency ratings, tempo, home court "
           "and injuries — then compared against the market across the full slate.",
    "soccer": "Every match gets a model price — projected result probabilities, goals "
           "and value on the 1X2, totals and both-teams-to-score markets — compared "
           "against the book to surface where the line is mispriced.",
}


def _nav():
    items = ['<a href="/picks">Game Previews</a>']
    for s in _SPORTS:
        items.append(f'<a href="/{_PRED_SLUG[s]}">{_NAV_LABEL[s]} Predictions</a>')
    for s in _PROP_SPORTS:
        items.append(f'<a href="/{s}-player-props">{_NAV_LABEL[s]} Props</a>')
    items.append('<a href="/weekly-recap">This Week</a>')
    items.append('<a href="/model-track-record">Track Record</a>')
    items.append('<a href="/how-it-works">How It Works</a>')
    return '<nav class="xnav">' + "".join(items) + "</nav>"


def _shell(*, title, desc, canonical, h1, body_html, jsonld, data_sport="", data_scope="", og_image=None):
    """Wrap page content in the full HTML document with SEO head + shared chrome."""
    return f"""<!doctype html><html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{title}</title>
<meta name="description" content="{desc}">
<link rel="canonical" href="{canonical}">
<meta name="robots" content="index,follow,max-image-preview:large">{gsv_meta()}
<meta property="og:type" content="website">
<meta property="og:site_name" content="Line Logic">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{desc}">
<meta property="og:url" content="{canonical}">
<meta property="og:image" content="{og_image or OG_IMG}">
<meta property="og:image:width" content="1200"><meta property="og:image:height" content="630">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{title}">
<meta name="twitter:description" content="{desc}">
<meta name="twitter:image" content="{og_image or OG_IMG}">
<link rel="icon" href="/favicon.ico">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Archivo:wght@600;700;800;900&family=Hanken+Grotesque:wght@400;500;600;700&family=Space+Mono:wght@400;700&display=swap" rel="stylesheet">
<script type="application/ld+json">{jsonld}</script>
<style>
:root{{--bg:#111211;--panel:#171817;--panel-2:#1E1F1D;--panel-3:#272826;--line:#2A2B29;
--ink:#EDEBE6;--muted:#8E8F8A;--muted-2:#57584F;--win:#5FCF86;--loss:#EE6A54;
--gold:#E8B04B;--gold-soft:#C9932F;--clay-bright:#F2C46A}}
*{{box-sizing:border-box}}
body{{margin:0;background:radial-gradient(130% 80% at 82% -8%,#1a1710 0%,var(--bg) 55%);background-attachment:fixed;color:var(--ink);font:16px/1.6 "Hanken Grotesque",system-ui,sans-serif;-webkit-font-smoothing:antialiased;min-height:100vh}}
a{{color:var(--gold);text-decoration:none}}
.wrap{{max-width:880px;margin:0 auto;padding:0 20px}}
header.top{{border-bottom:1px solid var(--line);background:rgba(17,18,17,.86);backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);position:sticky;top:0;z-index:5}}
header.top .wrap{{display:flex;align-items:center;gap:14px;height:58px}}
.brand{{font-family:"Archivo",sans-serif;font-weight:800;letter-spacing:-.02em;color:var(--ink);font-size:20px}}
.brand .dot{{color:var(--gold)}}
.xnav{{display:flex;gap:16px;overflow-x:auto;margin-left:auto;white-space:nowrap;scrollbar-width:none}}
.xnav::-webkit-scrollbar{{display:none}}
.xnav a{{color:var(--muted);font-size:13px;font-weight:600;font-family:"Archivo",sans-serif}}
.xnav a:hover{{color:var(--ink)}}
.hero{{padding:46px 0 10px}}
h1{{font-family:"Archivo",sans-serif;font-weight:800;font-size:clamp(27px,5.4vw,42px);line-height:1.12;margin:0 0 16px;letter-spacing:-.03em}}
.lede{{font-size:18px;color:var(--muted);margin:0 0 24px;max-width:62ch}}
.cta{{display:flex;flex-wrap:wrap;gap:12px;margin:8px 0 28px}}
.btn{{display:inline-flex;align-items:center;gap:8px;padding:13px 20px;border-radius:12px;font-weight:700;font-size:15px;font-family:"Archivo",sans-serif}}
.btn.p{{background:linear-gradient(180deg,var(--clay-bright),var(--gold));color:#1a1407}}
.btn.p:hover{{filter:brightness(1.05)}}
.btn.s{{background:var(--panel-2);color:var(--ink);border:1px solid var(--line)}}
.btn.s:hover{{border-color:var(--gold)}}
.rec{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px;margin:0 0 30px}}
.rec .u{{font-family:"Space Mono",monospace;font-size:12.5px;margin-top:4px;color:var(--muted)}}.rec .u.pos{{color:var(--win)}}.rec .u.neg{{color:var(--loss)}}
.rec .s{{font-size:11px;color:var(--muted-2);margin-top:6px;line-height:1.35}}
.rec small a{{color:var(--gold)}}
.rec .b{{background:linear-gradient(180deg,var(--panel-2),var(--panel));border:1px solid var(--line);border-radius:14px;padding:16px 10px;text-align:center}}
.rec .n{{font-family:"Archivo",sans-serif;font-size:clamp(20px,6vw,26px);font-weight:900;letter-spacing:-.02em;white-space:nowrap}}
.rec .n.pos{{color:var(--win)}}.rec .n.neg{{color:var(--loss)}}
.rec a.reclink{{text-decoration:none;display:flex;flex-direction:column;justify-content:center}}
.rec a.reclink:hover{{border-color:var(--gold)}}
.rec .k{{font-family:"Space Mono",monospace;font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.08em;margin-top:6px;line-height:1.3}}
.rec small{{display:block;color:var(--muted-2);font-size:11px;margin-top:10px;grid-column:1/-1;text-align:center;font-family:"Space Mono",monospace}}
section{{padding:10px 0 6px}}
h2{{font-family:"Archivo",sans-serif;font-weight:800;font-size:22px;margin:30px 0 10px;letter-spacing:-.02em}}
h3{{font-family:"Archivo",sans-serif;font-size:16px;margin:18px 0 4px}}
p{{margin:0 0 14px;color:#D4D3CC}}
ul{{margin:0 0 16px;padding-left:20px;color:#D4D3CC}}li{{margin:6px 0}}
.faq .q{{font-weight:700;margin:18px 0 4px;color:var(--ink)}}
.foot{{border-top:1px solid var(--line);margin-top:40px;padding:26px 0 48px;color:var(--muted);font-size:13px}}
.foot .links{{display:flex;flex-wrap:wrap;gap:14px;margin-bottom:14px}}
.foot a{{color:var(--muted);font-weight:600}}.foot a:hover{{color:var(--ink)}}
.note{{font-size:12px;color:var(--muted);margin-top:18px}}
</style></head>
<body{(' data-sport="'+data_sport+'"') if data_sport else ''}{(' data-scope="'+data_scope+'"') if data_scope else ''}>
<header class="top"><div class="wrap">
  <a class="brand" href="/">Line Logic<span class="dot">.</span></a>{_nav()}
</div></header>
<main class="wrap">
<div class="hero"><h1>{h1}</h1>
{body_html}
</div>
</main>
<footer class="foot"><div class="wrap">
  <div class="links">
    {''.join(f'<a href="/{_PRED_SLUG[s]}">{l} predictions</a>' for s,l in _SPORTS.items())}
    {''.join(f'<a href="/{s}-player-props">{_SPORTS[s]} props</a>' for s in _PROP_SPORTS)}
    <a href="/picks">Today's game previews</a>
    {''.join(f'<a href="/picks/{s}">{_WU_LAB[s]} previews</a>' for s in _WU_LIST)}
    <a href="/weekly-recap">This week</a>
    <a href="/model-track-record">Track record</a>
    <a href="/how-it-works">How it works</a>
    <a href="{DISCORD}" rel="nofollow">Discord</a>
  </div>
  <div>Line Logic publishes model projections and a public, graded record for
  informational and entertainment purposes. Not financial advice. 21+. If gambling
  stops being fun, call 1-800-GAMBLER.</div>
</div></footer>
<script>

// First-party pageview beacon (privacy-safe: our path + referrer host only).
try{{if(!navigator.webdriver){{var _bp=JSON.stringify({{p:location.pathname,r:document.referrer}});
if(navigator.sendBeacon){{navigator.sendBeacon('/api/hit',new Blob([_bp],{{type:'text/plain'}}));}}
else{{fetch('/api/hit',{{method:'POST',body:_bp,keepalive:true}});}}}}}}catch(e){{}}
</script>
</body></html>"""


_ATS = ("nba", "nfl", "ncaab", "ncaaf", "wnba")


def _perf():
    """The Command Center's graded rows (cached 10 min), or None."""
    try:
        import perf_center
        from main import SessionLocal, _posted_result, _posted_clv, _play_units, _is_push
        return perf_center.payload(SessionLocal, _posted_result, _posted_clv, _play_units, _is_push)
    except Exception as e:
        print(f"[seo] perf rows failed: {e}")
        return None


def _summ(d, pop, sport=None):
    w = l = p = 0
    u = risk = 0.0
    for r in (d or {}).get("rows", []):
        if r[0] != pop or (sport and r[1] != sport):
            continue
        if r[6] == "W":
            w += 1; risk += r[5]
        elif r[6] == "L":
            l += 1; risk += r[5]
        else:
            p += 1
        u += r[7]
    n = w + l
    return {"w": w, "l": l, "p": p, "n": n, "units": round(u, 2),
            "roi": round(100 * u / risk, 1) if risk else None,
            "pct": round(100 * w / n, 1) if n else None}


def _box(s, label, sub, show_units=True):
    if not s or not s["n"]:
        return ""
    rec = f'{s["w"]}–{s["l"]}' + (f'–{s["p"]}' if s["p"] else "")
    if show_units:
        cls = "pos" if s["units"] > 0 else ("neg" if s["units"] < 0 else "")
        line = f'{"+" if s["units"] > 0 else ""}{s["units"]:.2f}u'
        if s["roi"] is not None:
            line += f' · {"+" if s["roi"] > 0 else ""}{s["roi"]}% ROI'
    else:
        cls, line = "", f'{s["pct"]}% hit'
    return (f'<div class="b"><div class="n">{rec}</div><div class="u {cls}">{line}</div>'
            f'<div class="k">{label}</div><div class="s">{sub}</div></div>')


def _rec_box(scope="overall", sport=None):
    """Server-rendered record boxes, so the numbers are in the page itself (no
    blank placeholders while a script loads). Posted plays and the model
    records are separate boxes: they are different groups and never added up."""
    d = _perf()
    if not d:
        return ('<div class="rec"><small>The live record is on the '
                '<a href="/#record">Track Record</a> page.</small></div>')
    boxes = []
    if scope == "props":
        boxes.append(_box(_summ(d, "X", sport), "Prop projections",
                          "priced lines, graded · research only, not part of any record", False))
    else:
        boxes.append(_box(_summ(d, "P", sport), "Posted plays",
                          "since Dec 5, 2026 · the betting record, at the posted price and stake"))
        if sport is None or sport in _ATS:
            boxes.append(_box(_summ(d, "S", sport), "Model spreads",
                              "every game vs the opening line · flat 1u at −110 · measures the model"))
        if sport is None or sport not in _ATS:
            boxes.append(_box(_summ(d, "M", sport), "Model moneylines",
                              "every +EV moneyline read · flat 1u · measures the model"))
    boxes = [b for b in boxes if b]
    if not boxes:
        return ('<div class="rec"><small>No graded results for this yet. Every result, '
                'win or lose, lands on the <a href="/#record">Track Record</a>.</small></div>')
    try:
        upd = _dt.datetime.fromisoformat(d["generated"].rstrip("Z")).strftime("%b %-d, %-I:%M %p UTC")
    except Exception:
        upd = ""
    return ('<div class="rec">' + "".join(boxes) +
            f'<small>Updated {upd}. Different groups are shown separately and never added together. '
            '<a href="/#record">Filter every graded result →</a></small></div>')


def _faq_jsonld(qas):
    items = ",".join(
        '{"@type":"Question","name":%s,"acceptedAnswer":{"@type":"Answer","text":%s}}'
        % (_j(q), _j(a)) for q, a in qas
    )
    return '{"@context":"https://schema.org","@type":"FAQPage","mainEntity":[%s]}' % items


def _j(s):
    # minimal JSON string escaper for embedding in <script type=ld+json>
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def _predictions_page(sport):
    lab = _SPORTS[sport]
    blurb = _SPORT_BLURB[sport]
    # NFL auto-targets the exact weekly search ("NFL Week 7 predictions") and rolls
    # over on its own; other sports (and NFL offseason) use the evergreen "Today".
    wk = _nfl_week() if sport == "nfl" else None
    if wk:
        head = f"{lab} Week {wk} Predictions"          # "NFL Week 6 Predictions"
        desc_lead = f"NFL Week {wk} predictions"
    else:
        head = f"{lab} Predictions Today"              # "College Football Predictions Today"
        desc_lead = f"Today's {lab} predictions"
    title = f"{head} & Model Picks | Line Logic"
    desc = (f"{desc_lead} from a transparent betting model: projected spreads, totals "
            f"and win probabilities vs. the live market — with a public, graded track "
            f"record. Every pick, win or lose.")
    canon = f"{BASE}/{_PRED_SLUG[sport]}"
    h1 = f"{head} — Model vs. the Market"
    qas = [
        (f"How does Line Logic make {lab} predictions?",
         f"Line Logic rates every team, projects each game (spread, total and win "
         f"probability), and compares that projection to the current sportsbook line. "
         f"When the model's number and the market disagree, that gap is the edge. "
         f"Injuries and in-season roster moves are factored in before the line is set."),
        ("Is the track record real?",
         "Yes. Every pick is graded publicly, win or lose — you can see the all-time "
         "record, units and ROI on this page and on the full track-record page. Nothing "
         "is deleted after the fact."),
        (f"Where do I see today's {lab} picks?",
         f"Tap “See today's {lab} board” — it opens the live slate with every game's "
         f"model line and the edge vs. the market. The plays we post go out before the game "
         f"with a stake and a playable-to number. New lines post daily."),
    ]
    jsonld = _faq_jsonld(qas)
    body = f"""<p class="lede">{blurb}</p>
<div class="cta">
  <a class="btn p" href="/#{sport}">See today's {lab} board →</a>
  <a class="btn s" href="{DISCORD}" rel="nofollow">Join the Discord</a>
</div>
{_rec_box("sport", sport)}
<section>
<h2>How the {lab} model works</h2>
<p>{blurb}</p>
<ul>
  <li><b>Model line first.</b> Each {lab} game is projected from team ratings, matchup and situation — before looking at the odds — so the number isn't anchored to the book.</li>
  <li><b>Edge vs. the market.</b> The projection is compared to the live spread, total and moneyline. The disagreement is the edge. Every game shows the model's win % for free; the full projection opens on three free-look games a day, and on every game with Line Logic Pro.</li>
  <li><b>Injuries &amp; trades baked in.</b> A ruled-out starter re-runs the matchup and can flip the side or the margin; in-season trades update the rosters the model reads.</li>
  <li><b>Posted plays carry a stake.</b> When a {lab} game clears the bar it is posted before the game with a stake set by the model (most are 1u, half stake when reads like it have lost to the closing line) and the worst number it is still playable to.</li>
</ul>
<h2>Every pick is graded — win or lose</h2>
<p>The numbers above come straight from the graded results. There's no cherry-picking: wins and losses both count. Posted plays are the betting record; the model record grades every game the model rated, so you can see how the model itself is doing. That's the whole point of Line Logic — receipts, not hype.</p>
<h2>Today's {lab} picks</h2>
<p>The full {lab} slate, with each game's model line, the market comparison and the suggested wager, lives on the board. <a href="/#{sport}">Open today's {lab} board →</a></p>
{_sport_previews_block(sport, lab)}
<h2>{lab} questions</h2>
<div class="faq">
  {''.join(f'<div class="q">{q}</div><p>{a}</p>' for q,a in qas)}
</div>
</section>"""
    return _shell(title=title, desc=desc, canonical=canon, h1=h1, body_html=body,
                  jsonld=jsonld, data_sport=sport, data_scope="sport")


def _sport_previews_block(sport, lab):
    if sport not in _WU_LIST:
        return ""
    try:
        rows = _previews(sport)
    except Exception:
        rows = []
    if not rows:
        return ""
    return (_PV_CSS + f"<h2>Today's {lab} game previews</h2><p>Every game on today's {lab} board, broken down by the model: "
            "form, efficiency, the market and an honest verdict.</p>" + _preview_list_html(rows, limit=20)
            + f'<p><a href="/picks/{sport}">Every {lab} preview today ›</a></p>')


def _props_page(sport):
    lab = _SPORTS[sport]
    title = f"{lab} Player Prop Projections Today | Line Logic"
    desc = (f"Model {lab} player prop projections vs. the posted lines — points, "
            f"yards, assists and more, adjusted for injuries and roster changes. Public, "
            f"graded record. See today's props on the board.")
    canon = f"{BASE}/{sport}-player-props"
    h1 = f"{lab} Player Prop Projections — Model vs. the Line"
    qas = [
        (f"How are {lab} player props projected?",
         f"Each player's prop (points, yards, assists, etc.) is projected from role, "
         f"usage and matchup, then compared to the posted line to find overs and unders "
         f"the market has mispriced."),
        ("What happens to props when a starter is out?",
         "When a starter is ruled out, the model boosts the backups who inherit the "
         "role — more carries, more minutes, more targets — so the prop projections "
         "update automatically instead of using stale baselines."),
        (f"Where are today's {lab} props?",
         f"Open the {lab} board and tap any game — each matchup card lists the player "
         f"props with the model projection next to the line, flagged when a player is "
         f"boosted by an injury or just traded in."),
    ]
    jsonld = _faq_jsonld(qas)
    body = f"""<p class="lede">Every {lab} matchup breaks down to the player level: the model projects
each prop, lines it up against the posted number, and flags the overs and unders where they
disagree — with backups boosted the moment a starter is ruled out.</p>
<div class="cta">
  <a class="btn p" href="/#{sport}">See today's {lab} board →</a>
  <a class="btn s" href="{DISCORD}" rel="nofollow">Join the Discord</a>
</div>
{_rec_box("props", sport)}
<section>
<h2>How {lab} prop projections work</h2>
<ul>
  <li><b>Role-based projections.</b> Each prop is built from the player's usage and the matchup, not last season's average.</li>
  <li><b>Injury boosts.</b> Starter out? The backup who inherits the carries, minutes or targets gets boosted, and the card marks it “↑ [player] out.”</li>
  <li><b>Trades update rosters.</b> An in-season trade moves the player to the new team before props are projected, flagged “↔ traded in.”</li>
  <li><b>Lined up against the market.</b> Every projection sits next to the posted prop line so the over/under edge is obvious.</li>
</ul>
<h2>Graded every night</h2>
<p>Every priced prop projection is graded against what the player actually did, win or lose, and tracked on its own (the box above). Props are research for now: they are not posted as plays and don't count toward the betting record.</p>
<h2>Today's {lab} props</h2>
<p>Props live inside each game card on the board. <a href="/#{sport}">Open today's {lab} board →</a> and tap a matchup.</p>
<h2>{lab} prop questions</h2>
<div class="faq">
  {''.join(f'<div class="q">{q}</div><p>{a}</p>' for q,a in qas)}
</div>
</section>"""
    return _shell(title=title, desc=desc, canonical=canon, h1=h1, body_html=body,
                  jsonld=jsonld, data_sport=sport, data_scope="sport")


def _track_record_page():
    title = "Model Track Record — Every Pick Graded | Line Logic"
    desc = ("Line Logic's public track record: all-time record, units and ROI across "
            "NFL, NBA, MLB, NHL and more. Every pick graded, win or lose — no deleted "
            "losers, no cherry-picking.")
    canon = f"{BASE}/model-track-record"
    h1 = "The Track Record — Every Pick Graded, Win or Lose"
    qas = [
        ("What does Line Logic track?",
         "Two things, kept separate. Posted plays: every play we post before the game, "
         "locked and graded at the posted price and stake. That is the betting record. "
         "Model records: every game the model rated, graded against the opening line "
         "(spreads) or at the price when first seen (moneylines). They measure the model, "
         "not bets anyone was told to make."),
        ("Why does transparency matter?",
         "Most touts show you winners and quietly bury losers. A model is only worth "
         "following if its full record is visible, so Line Logic grades everything in "
         "public and lets the numbers speak."),
        ("How do units work?",
         "1u is 1% of a bankroll. Posted plays carry the stake the model set when they "
         "posted (most are 1u; half stake when reads like it have lost to the closing "
         "line). The model records are flat 1u. Units won is the bottom line; ROI is "
         "units won per unit risked."),
    ]
    jsonld = _faq_jsonld(qas)
    links = "".join(
        f'<a class="btn s" href="/{s}-predictions">{l} picks</a>' for s, l in _SPORTS.items()
    )
    body = f"""<p class="lede">No cherry-picking and no deleted losers. Every play we post, and every
game the model rated, is graded in public, win or lose. The two are kept separate below, and they
update as games settle.</p>
<div class="cta">
  <a class="btn p" href="/">Open the live board →</a>
  <a class="btn s" href="{DISCORD}" rel="nofollow">Join the Discord</a>
</div>
{_rec_box()}
<section>
<h2>Why this page exists</h2>
<p>Anyone can post a hot take. A model is only worth following if you can see its whole record —
so we show it. The numbers above are pulled live from the tracker across every sport.</p>
<h2>How to read it</h2>
<ul>
  <li><b>Posted plays</b> — the betting record: plays posted before the game, graded at the posted price and stake.</li>
  <li><b>Model spreads / moneylines</b> — every game the model rated, flat 1u. They measure the model, not bets.</li>
  <li><b>Units</b> — net profit in units (1u = 1% of a bankroll). <b>ROI</b> — units won per unit risked.</li>
  <li>The groups are never added together. On the <a href="/#record">Track Record</a> you can filter every graded result by sport, market, date, price and model version, with closing-line value and a 95% range on each win rate.</li>
</ul>
<h2>See it by sport</h2>
<div class="cta">{links}</div>
<h2>Track-record questions</h2>
<div class="faq">
  {''.join(f'<div class="q">{q}</div><p>{a}</p>' for q,a in qas)}
</div>
</section>"""
    return _shell(title=title, desc=desc, canonical=canon, h1=h1, body_html=body,
                  jsonld=jsonld, data_sport="", data_scope="overall")


def _how_it_works_page():
    title = "How Line Logic Works — The Model Explained | Line Logic"
    desc = ("How Line Logic works: a betting model that prices every game, compares its "
            "number to the market, factors in injuries and trades, and grades every pick "
            "in public. No touts, no deleted losers — just the model vs. the market.")
    canon = f"{BASE}/how-it-works"
    h1 = "How Line Logic Works"
    qas = [
        ("Is Line Logic legit?",
         "It's a model with a public, graded record — not a tout selling locks. Every "
         "pick is logged at the line it was taken and graded win or lose, so you can "
         "judge it by the receipts instead of taking anyone's word for it."),
        ("Does Line Logic guarantee winners?",
         "No, and anyone who guarantees winners is lying. No model wins every bet. The "
         "goal is to find spots where the model's number beats the market's over a large "
         "sample, and to be honest about the misses."),
        ("What sports does it cover?",
         "NFL, NBA, MLB, NHL, college football and basketball, soccer, tennis and UFC "
         "— each with the same model-vs-market approach and a public, graded record."),
        ("How much does it cost?",
         "The board and the track record are open right now. Live alerts run in the "
         "Discord. A paid monthly tier is on the way — the public record is how you'll "
         "decide if it's worth it."),
    ]
    jsonld = _faq_jsonld(qas)
    body = f"""<p class="lede">No locks, no screenshots of mystery winners, no deleted losers. Line
Logic is a model that prices every game, compares its number to the market, and grades every pick
in public. Here's exactly how it works.</p>
<div class="cta">
  <a class="btn p" href="/">See today's board →</a>
  <a class="btn s" href="{DISCORD}" rel="nofollow">Join the Discord</a>
</div>
{_rec_box()}
<section>
<h2>1. The model prices every game</h2>
<p>Before looking at the odds, the model rates every team and projects each game — a fair spread,
total and win probability — from team ratings, the matchup, rest and situation. That projection is
the model's honest opinion of the game, un-anchored to what the book is offering.</p>
<h2>2. It compares that price to the market</h2>
<p>Then it lines the projection up against the live sportsbook number. When the model and the market
disagree, that gap is the edge. Pro members see it on every game card, so they're never guessing
why a pick is a pick; free visitors get the model's win % on every game and the full projection on
three free-look games a day.</p>
<h2>3. Injuries and trades change the number</h2>
<p>A ruled-out starter re-runs the matchup and can flip the side or the margin — and boosts the
backups who inherit the role in the player props. In-season trades move players to their new team
before lines are set, so the model is never reading a stale roster.</p>
<h2>4. Only clear edges get posted</h2>
<p>A game becomes a posted play only when the edge clears the bar at a real price, before the game
starts. It goes out with a stake set by the model (most are 1u; half stake when reads like it have lost
to the closing line) and a playable-to number: past it, the edge is gone. A key player still listed
questionable holds the play until the status is known.</p>
<h2>5. Every pick is graded in public</h2>
<p>This is the part most services skip. Each posted play is locked when it posts and graded at that
price once the game settles — win or lose. Separately, every game the model rated is graded too, so
the model itself is on the record. The <a href="/model-track-record">track record</a> shows both,
never added together, and whether our numbers beat the closing line. No cherry-picking, because the
whole point is that you can check.</p>
<h2>Questions</h2>
<div class="faq">
  {''.join(f'<div class="q">{q}</div><p>{a}</p>' for q,a in qas)}
</div>
<div class="cta" style="margin-top:22px">
  <a class="btn p" href="/">See today's board →</a>
  <a class="btn s" href="/model-track-record">See the record</a>
</div>
</section>"""
    return _shell(title=title, desc=desc, canonical=canon, h1=h1, body_html=body,
                  jsonld=jsonld, data_sport="", data_scope="overall")


_RECAP_CSS = """<style>
.wsum{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:0 0 24px}
.wsum .b{background:linear-gradient(180deg,var(--panel-2),var(--panel));border:1px solid var(--line);border-radius:14px;padding:16px;text-align:center}
.wsum .n{font-family:"Archivo",sans-serif;font-size:30px;font-weight:900;letter-spacing:-.02em}
.wsum .n.pos{color:var(--win)}.wsum .n.neg{color:var(--loss)}
.wsum .k{font-family:"Space Mono",monospace;font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.08em;margin-top:6px}
.day{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:14px 16px;margin:0 0 12px}
.dh{display:flex;align-items:center;gap:10px;margin-bottom:6px}
.dh .dd{font-family:"Archivo",sans-serif;font-weight:800;font-size:15px}
.dh .dr{font-family:"Space Mono",monospace;font-weight:700;font-size:13px;margin-left:auto}
.dh .duu{font-family:"Space Mono",monospace;font-weight:700;font-size:13px}
.dh .pos,.plist li.won .pi,.pu.pos{color:var(--win)}
.dh .neg,.plist li.lost .pi,.pu.neg{color:var(--loss)}
.plist{list-style:none;margin:0;padding:0}
.plist li{display:flex;align-items:center;gap:8px;padding:7px 0;border-top:1px solid var(--line);font-size:14px}
.plist li:first-child{border-top:0}
.plist .pi{font-weight:800;width:15px;text-align:center;flex:none}
.plist .pk{color:var(--ink)}
.plist .pm{color:var(--muted);font-size:12px}
.plist .pu{margin-left:auto;font-family:"Space Mono",monospace;font-weight:700;font-size:12px;flex:none}
.rempty{color:var(--muted);font-family:"Space Mono",monospace;font-size:13px;padding:18px 0}
</style>"""

_RECAP_JS = """<script>
(function(){
  var box=document.getElementById('recap'); if(!box) return;
  function esc(s){return (s==null?'':String(s)).replace(/[&<>]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;'}[c];});}
  function fmtDay(iso){try{var p=iso.split('-');var dt=new Date(+p[0],+p[1]-1,+p[2]);return dt.toLocaleDateString(undefined,{weekday:'long',month:'short',day:'numeric'});}catch(e){return iso;}}
  fetch('/api/results/recent?days=7').then(function(r){return r.json();}).then(function(d){
    var days=(d&&d.days)||[], sum=(d&&d.summary)||{w:0,l:0};
    var tu=0,hasU=false; days.forEach(function(dy){if(dy.units!=null){tu+=dy.units;hasU=true;}});
    tu=Math.round(tu*100)/100;
    var sw=sum.w||0, sl=sum.l||0;
    var html='<div class="wsum">'+
      '<div class="b"><div class="n '+(sw>sl?'pos':(sl>sw?'neg':''))+'">'+sw+'\\u2013'+sl+'</div><div class="k">Last 7 slates</div></div>'+
      '<div class="b"><div class="n '+(hasU?(tu>=0?'pos':'neg'):'')+'">'+(hasU?((tu>=0?'+':'')+tu+'u'):'\\u2014')+'</div><div class="k">Units</div></div>'+
      '</div>';
    if(!days.length){box.innerHTML=html+'<p class="rempty">No graded picks in the last week yet \\u2014 fresh results post here as this week\\u2019s games settle.</p>';return;}
    days.forEach(function(dy){
      var picks=(dy.picks||[]);
      var items=picks.map(function(p){
        var cls=p.push?'push':(p.won?'won':'lost'), ic=p.push?'\\u2013':(p.won?'\\u2713':'\\u2717');
        var u=(p.units!=null)?(' <span class="pu '+(p.units>=0?'pos':'neg')+'">'+(p.units>=0?'+':'')+p.units+'u</span>'):'';
        var m=p.match?' <span class="pm">'+esc(p.match)+'</span>':'';
        return '<li class="'+cls+'"><span class="pi">'+ic+'</span><span class="pk">'+esc(p.pick)+(p.odds!=null?' <span class="pm">'+(p.odds>0?'+':'')+p.odds+'</span>':'')+'</span>'+m+u+'</li>';
      }).join('');
      var du=(dy.units!=null)?((dy.units>=0?'+':'')+dy.units+'u'):'';
      html+='<div class="day"><div class="dh"><span class="dd">'+fmtDay(dy.date)+'</span>'+
        '<span class="dr '+(dy.w>dy.l?'pos':(dy.l>dy.w?'neg':''))+'">'+esc(dy.record)+'</span>'+
        (du?'<span class="duu '+(dy.units>=0?'pos':'neg')+'">'+du+'</span>':'')+
        '</div><ul class="plist">'+items+'</ul></div>';
    });
    box.innerHTML=html;
  }).catch(function(){box.innerHTML='<p class="rempty">Couldn\\u2019t load results right now \\u2014 try again shortly.</p>';});
})();
</script>"""


def _weekly_recap_page():
    title = "This Week's Results — Every Posted Play, Win or Lose | Line Logic"
    desc = ("Every play we posted in the last 7 slates, graded at the posted price and "
            "stake — daily record and units, win or lose. Line Logic's weekly receipts, "
            "updated as games settle.")
    canon = f"{BASE}/weekly-recap"
    h1 = "This Week's Posted Plays"
    qas = [
        ("How did Line Logic do this week?",
         "This page lists every play we posted over the last seven slates, graded at "
         "the price and stake it was posted at, with the daily record and units. It "
         "updates automatically as games settle."),
        ("Do you show the losses too?",
         "Yes — winners and losers are both here. A recap that only showed winners "
         "would be worthless, and honesty is the whole brand."),
    ]
    jsonld = _faq_jsonld(qas)
    body = (
        _RECAP_CSS +
        '<p class="lede">The receipts from the last seven slates — every play we posted, graded '
        'at the price and stake it was posted at, with the daily record and units. No hiding the misses.</p>'
        '<div class="cta">'
        '<a class="btn p" href="/">See today\u2019s board \u2192</a>'
        '<a class="btn s" href="' + DISCORD + '" rel="nofollow">Get picks in Discord</a>'
        '</div>'
        '<div id="recap"><p class="rempty">Loading this week\u2019s results\u2026</p></div>'
        '<section>'
        '<h2>Want the full picture?</h2>'
        '<p>This is just the last week. The complete, all-time record \u2014 units and ROI across '
        'every sport \u2014 lives on the <a href="/model-track-record">track record</a> page, and '
        'today\u2019s slate is always on the <a href="/">board</a>.</p>'
        '<h2>Questions</h2><div class="faq">' +
        ''.join(f'<div class="q">{q}</div><p>{a}</p>' for q, a in qas) +
        '</div></section>' +
        _RECAP_JS
    )
    return _shell(title=title, desc=desc, canonical=canon, h1=h1, body_html=body,
                  jsonld=jsonld, data_sport="", data_scope="")


# ---- routes -----------------------------------------------------------------
_CACHE = {"Cache-Control": "public, max-age=300"}


def _html(s):
    return HTMLResponse(content=s, headers=_CACHE)


_PG = {}


def _pg(key, fn, ttl=120):
    """Serve a built page for `ttl` seconds: these read several sports' boards
    and took ~2 s cold. The warmer in main rebuilds them every 10 minutes."""
    import time as _t
    hit = _PG.get(key)
    if hit and _t.time() - hit[0] < ttl:
        return hit[1]
    html = fn()
    _PG[key] = (_t.time(), html)
    return html


def warm_pages():
    """Called by main's warmer: rebuild the hub pages so visitors never wait."""
    for key, fn in ([("picks", lambda: _picks_index()), ("how", _how_it_works_page)]
                    + [(f"picks:{sp}", (lambda sp=sp: _picks_index(sp))) for sp in _WU_LIST]
                    + [(f"pred:{sp}", (lambda sp=sp: _predictions_page(sp))) for sp in _PRED_SLUG]):
        try:
            _PG[key] = (__import__("time").time(), fn())
        except Exception as e:
            print(f"[seo] warm {key}: {e}")


for _s in _SPORTS:
    def _mk_pred(s=_s):
        def _r():
            return _html(_pg(f"pred:{s}", lambda: _predictions_page(s)))
        return _r
    router.add_api_route(f"/{_PRED_SLUG[_s]}", _mk_pred(), methods=["GET"], include_in_schema=False)

for _s in _PROP_SPORTS:
    def _mk_prop(s=_s):
        def _r():
            return _html(_props_page(s))
        return _r
    router.add_api_route(f"/{_s}-player-props", _mk_prop(), methods=["GET"], include_in_schema=False)


@router.get("/model-track-record", include_in_schema=False)
def _track():
    return _html(_track_record_page())


@router.get("/how-it-works", include_in_schema=False)
def _how():
    return _html(_pg("how", _how_it_works_page))


@router.get("/how-the-model-works", include_in_schema=False)
@router.get("/track-record", include_in_schema=False)
@router.get("/methodology", include_in_schema=False)
def _seo_aliases(request: Request):
    """Addresses people (and older links) guess at, sent to the real page."""
    from fastapi.responses import RedirectResponse
    dest = "/model-track-record" if request.url.path == "/track-record" else "/how-it-works"
    return RedirectResponse(dest, status_code=301)


@router.get("/weekly-recap", include_in_schema=False)
def _recap():
    # Shorter cache: this is fresh-every-day content.
    return HTMLResponse(content=_weekly_recap_page(),
                        headers={"Cache-Control": "public, max-age=120"})


# ---- game writeups: one public page per posted play -------------------------
def _slug(x):
    return re.sub(r"[^a-z0-9]+", "-", str(x or "").lower()).strip("-")


def _ct_date(iso):
    try:
        from espn_provider import to_ct
        return to_ct(_dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))).date()
    except Exception:
        return None


def writeup_url(sport, ref, head=None):
    tail = ""
    if head:
        try:
            d = _ct_date(head.get("start"))
            day = d.isoformat() if d else str(head.get("start") or "")[:10]
            tail = "/" + _slug(f"{head['away']['short']} vs {head['home']['short']} prediction {day}")
        except Exception:
            tail = ""
    return f"/picks/{sport}/{ref}{tail}"


# sports whose games all get a preview page (the boards the warmer keeps built)
_WU_LIST = ("ncaab", "nba", "nfl", "ncaaf", "nhl", "ufc")
_WU_LAB = {"ncaab": "College Basketball", "nba": "NBA", "nfl": "NFL", "ncaaf": "College Football", "nhl": "NHL", "ufc": "UFC"}


def _pick_kind(d, posted=None):
    pk = (d or {}).get("pick") or {}
    if pk.get("pass"):
        return "pass"
    if pk.get("lean"):
        return "lean"
    if pk.get("pick"):
        return "play"
    return "play" if posted else None


def _previews(sport=None, day=None):
    """Today's games that have (or will get) a preview page, posted plays first,
    then by start time. Built from the boards the site already keeps warm."""
    import main as _m
    import writeups as W
    day = day or _m._ct_today().isoformat()
    try:
        posted = {(r["sport"], str(r["ref"])) for r in _m._writeups_today_rows()}
    except Exception:
        posted = set()
    out = []
    for sp in ([sport] if sport else _WU_LIST):
        try:
            if sp == "ufc":
                gs = [dict(x, start_ts=x.get("kickoff_iso"), neutral=True) for x in (_m.ufc_games(date=day).get("games") or [])]
                k0 = _dt.datetime.fromisoformat(str(gs[0]["start_ts"]).replace("Z", "+00:00")) if gs and gs[0].get("start_ts") else None
                if k0 is None or (k0 - _dt.datetime.now(_dt.timezone.utc)).days > 6:
                    gs = []            # the next card, once it's within a week
            else:
                gs = _m.team_games(sp, day)
        except Exception:
            gs = []
        for g in (gs if isinstance(gs, list) else []):
            ref = str(g.get("id") or "")
            if not ref:
                continue
            st = W.load(sp, ref)
            hd = (st or {}).get("head") or {"away": {"short": (g.get("away") or {}).get("short") or (g.get("away") or {}).get("name")},
                                            "home": {"short": (g.get("home") or {}).get("short") or (g.get("home") or {}).get("name")},
                                            "start": g.get("start_ts")}
            pk = (st or {}).get("pick") or {}
            kind = "play" if (sp, ref) in posted else _pick_kind(st)
            out.append({"sport": sp, "ref": ref, "url": writeup_url(sp, ref, hd),
                        "away": hd["away"].get("short") or "", "home": hd["home"].get("short") or "",
                        "neutral": bool(hd.get("neutral") or g.get("neutral")),
                        "time": g.get("event_time") or "", "start": g.get("start_ts") or "", "status": g.get("status"),
                        "headline": hd.get("headline"), "teaser": (st or {}).get("teaser"), "kind": kind,
                        "pick": pk.get("pick"), "ready": bool(st)})
    try:
        import paywall
        if paywall.paywall_on():
            # Line Logic Pro: public pages show the free play and finished
            # games' verdicts; every other side stays members-only.
            for r in out:
                if paywall.is_free_ref(r["sport"], r["ref"]):
                    r["kind"] = "free"
                elif not paywall.game_final(r["sport"], r["ref"], r["status"], r["start"]):
                    sep = "vs" if r["neutral"] else "at"
                    r.update(kind=None, pick=None, headline=f"{r['away']} {sep} {r['home']}: the model's preview",
                             teaser=paywall.scrub_text(r.get("teaser") or ""))
    except Exception as e:
        print(f"[seo] pro previews: {e}")
    out.sort(key=lambda x: (0 if x["kind"] in ("play", "free") else 1, x["start"] or "", x["away"]))
    return out


def _preview_list_html(rows, limit=None, with_sport=False):
    tag = {"play": ("Our play", "t-play"), "free": ("Free play", "t-play"), "lean": ("Model lean", "t-lean"),
           "pass": ("Model passes", "t-pass")}
    items = []
    for r in rows[:limit] if limit else rows:
        tg = tag.get(r["kind"], ("Preview", "t-prev"))
        sub = " · ".join(x for x in [_WU_LAB.get(r["sport"]) if with_sport else "", r["time"],
                                     {"live": "Live", "finished": "Final"}.get(r["status"] or "", "")] if x)
        items.append(f'<li><a href="{r["url"]}"><span class="pv-tag {tg[1]}">{tg[0]}</span>'
                     f'<b>{_e(r["away"])} {"vs" if r["neutral"] else "@"} {_e(r["home"])}</b>'
                     f'<span class="pv-sub">{_e(sub)}</span>'
                     + (f'<em>{_e(r["headline"])}</em>' if r.get("headline") else "") + "</a></li>")
    return '<ul class="pv-list">' + "".join(items) + "</ul>" if items else ""


_PV_CSS = ('<style>.pv-list{list-style:none;padding:0;margin:10px 0 18px;display:flex;flex-direction:column;gap:8px}'
           '.pv-list a{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 10px;background:var(--panel);border:1px solid var(--line);'
           'border-radius:12px;padding:11px 13px;color:var(--ink);text-decoration:none}.pv-list a:hover{border-color:var(--gold)}'
           '.pv-list b{font-size:15.5px}.pv-sub{font-size:12.5px;color:var(--muted)}.pv-list em{flex-basis:100%;font-style:normal;color:#C7C9C4;font-size:13.5px;line-height:1.45}'
           '.pv-tag{font:700 10.5px/1 "Space Mono",monospace;text-transform:uppercase;letter-spacing:.06em;padding:4px 7px;border-radius:6px;border:1px solid var(--line);color:var(--muted)}'
           '.pv-tag.t-play{color:#16130b;background:var(--gold);border-color:var(--gold)}.pv-tag.t-lean{color:var(--clay-bright);border-color:rgba(232,176,75,.45)}'
           '.crumbs{font-size:12.5px;color:var(--muted);margin:0 0 10px}.crumbs a{color:var(--muted)}</style>')


def _writeup_page(sport, ref):
    import writeups as W
    from main import writeup_payload
    d = writeup_payload(sport, ref)
    if not d:
        return None
    try:
        import paywall
        if (paywall.paywall_on() and not paywall.is_free_ref(sport, ref)
                and not paywall.game_final(sport, ref, None, (d.get("head") or {}).get("start"))):
            d = paywall.redact_writeup(d)
    except Exception as e:
        print(f"[seo] pro writeup: {e}")
    hd = d["head"]
    a, h = hd["away"], hd["home"]
    day = ""
    try:
        day = _dt.datetime.fromisoformat(str(hd["start"]).replace("Z", "+00:00")).astimezone(
            _dt.timezone(_dt.timedelta(hours=-6))).strftime("%b %-d, %Y")
    except Exception:
        pass
    pkd = d.get("pick") or {}
    pk = pkd.get("pick")
    kind = None if pkd.get("locked") else _pick_kind(d)
    vs = "vs" if hd.get("neutral") else "at"
    if kind == "play":
        title = f"{a['short']} vs {h['short']} Prediction & Pick — {day} | Line Logic"
        lead_desc = f"Our pick: {pk} ({pkd.get('price')}). "
        lede = ("An automated, data-driven breakdown of a play Line Logic posted before the game: what the model sees, "
                "where it disagrees with the market, and the case for the other side. Graded at the posted number, win or lose.")
    elif kind == "lean":
        title = f"{a['short']} vs {h['short']} Prediction, Odds & Model Lean — {day} | Line Logic"
        lead_desc = f"Model lean, not a posted play: {pk}. "
        lede = ("Our model's full read on this game: form, efficiency, the market and where the model leans. "
                "It isn't a posted play (those need a real edge at a real price before the game), so it carries no stake.")
    else:
        title = f"{a['short']} vs {h['short']} Prediction & Odds — {day} | Line Logic"
        lead_desc = "The model passes at this number. " if kind == "pass" else ""
        lede = ("Our model's full read on this game: form, efficiency and the market. "
                + ("The raw projection leans one way, but the calibrated edge doesn't clear the bar at this price, so the model passes."
                   if kind == "pass" else ""))
    if sport == "ufc":
        lede = lede.replace("before the game", "before the fight").replace("this game", "this fight").replace(
            "form, efficiency, the market", "striking, grappling, the market").replace("form, efficiency and the market", "striking, grappling and the market")
    desc = (lead_desc + (d.get("teaser") or ""))[:300].replace('"', "'")
    canon = BASE + writeup_url(sport, ref, hd)
    ver = re.sub(r"\W", "", str(d.get("generated_at") or ""))[:14]
    og = f"{BASE}/og/{sport}/{ref}.png?v={ver}"
    lab = _WU_LAB.get(sport) or str(W.SPORT_NAME.get(sport, sport)).title()
    graph = [
        {"@type": "Article", "headline": f"{a['name']} vs {h['name']} prediction{' and pick' if kind == 'play' else ''}, {day}",
         "description": desc, "image": og, "datePublished": d.get("generated_at"), "dateModified": d.get("generated_at"),
         "author": {"@type": "Organization", "name": "Line Logic", "url": BASE},
         "publisher": {"@type": "Organization", "name": "Line Logic", "url": BASE}, "mainEntityOfPage": canon},
        {"@type": "SportsEvent", "name": f"{a['name']} {vs} {h['name']}", "startDate": hd.get("start"),
         "sport": lab, "eventStatus": "https://schema.org/EventScheduled",
         "awayTeam": {"@type": "SportsTeam", "name": a["name"]}, "homeTeam": {"@type": "SportsTeam", "name": h["name"]},
         **({"location": {"@type": "Place", "name": hd["venue"], **({"address": hd["city"]} if hd.get("city") else {})}} if hd.get("venue") else {})},
        {"@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Line Logic", "item": BASE + "/"},
            {"@type": "ListItem", "position": 2, "name": "Game previews", "item": BASE + "/picks"},
            {"@type": "ListItem", "position": 3, "name": f"{lab} previews", "item": f"{BASE}/picks/{sport}"},
            {"@type": "ListItem", "position": 4, "name": f"{a['short']} vs {h['short']}", "item": canon}]},
    ]
    jsonld = json.dumps({"@context": "https://schema.org", "@graph": graph})
    more = ""
    try:
        others = [r for r in _previews(sport) if r["ref"] != str(ref)]
        if others:
            more = (f'<h2>More {_e(lab)} previews today</h2>' + _preview_list_html(others, limit=14)
                    + f'<p><a href="/picks/{sport}">Every {_e(lab)} game today ›</a></p>')
    except Exception as e:
        print(f"[seo] more previews: {e}")
    body = (_PV_CSS + "<style>" + W.CSS + "</style>" +
            f'<nav class="crumbs"><a href="/picks">Game previews</a> › <a href="/picks/{sport}">{_e(lab)}</a></nav>'
            f'<p class="lede">{_e(lede)}</p>' + d["html"] +
            '<div class="cta" style="margin-top:22px"><a class="btn p" href="/#plays">See today\u2019s plays \u2192</a>'
            '<a class="btn s" href="/#record">The full track record</a>'
            '<a class="btn s" href="' + DISCORD + '" rel="nofollow">Get plays in Discord</a></div>' + more)
    return _shell(title=title, desc=desc, canonical=canon,
                  h1=f"{a['short']} vs {h['short']} prediction, {day}", body_html=body, jsonld=jsonld,
                  data_sport=sport, data_scope="writeup", og_image=og)


def _picks_index(sport=None):
    import main as _m
    day = _m._ct_today()
    rows = _previews(sport)
    when = day.strftime("%A, %b %-d")
    if sport:
        lab = _WU_LAB.get(sport, sport.upper())
        title = f"{lab} Predictions & Game Previews Today ({day.strftime('%b %-d')}) | Line Logic"
        desc = f"Every {lab} game today, previewed by a transparent model: form, efficiency, the market line and the model's play, lean or pass."
        h1 = f"{lab} game previews, {when}"
        lede = (f"Every {lab} game on today's board gets a full, automated breakdown: both teams' form and efficiency, "
                "where the model disagrees with the market, and an honest verdict. Posted plays are graded at their number in public.")
        body = lede and f'<p class="lede">{_e(lede)}</p>'
        body += _preview_list_html(rows) if rows else '<p class="rempty">No games on today\u2019s board yet.</p>'
        crumbs = [{"@type": "ListItem", "position": 1, "name": "Line Logic", "item": BASE + "/"},
                  {"@type": "ListItem", "position": 2, "name": "Game previews", "item": BASE + "/picks"},
                  {"@type": "ListItem", "position": 3, "name": f"{lab} previews", "item": f"{BASE}/picks/{sport}"}]
        canon = f"{BASE}/picks/{sport}"
    else:
        title = f"Today's Picks & Game Previews ({day.strftime('%b %-d')}) | Line Logic"
        desc = "Every game on today's board previewed by a transparent model, starting with the plays Line Logic posted. Graded in public, win or lose."
        h1 = f"Today's picks and game previews, {when}"
        body = ('<p class="lede">Every play we post comes with a full, automated breakdown, and so does every other game on the board: '
                'team form and national ranks, where the model disagrees with the market, and the honest case for the other side.</p>')
        plays = [r for r in rows if r["kind"] in ("play", "free")]
        if plays:
            body += ("<h2>Today\u2019s free play</h2>" if all(r["kind"] == "free" for r in plays) else "<h2>Our plays today</h2>") \
                + _preview_list_html(plays, with_sport=True)
        for sp in _WU_LIST:
            rs = [r for r in rows if r["sport"] == sp and r["kind"] not in ("play", "free")]
            if rs:
                body += (f'<h2>{_e(_WU_LAB[sp])} previews</h2>' + _preview_list_html(rs, limit=12)
                         + (f'<p><a href="/picks/{sp}">All {len(rs) + sum(1 for r in plays if r["sport"] == sp)} {_e(_WU_LAB[sp])} games ›</a></p>'))
        if not rows:
            body += '<p class="rempty">No games on today\u2019s boards yet. Previews post as lines open.</p>'
        crumbs = [{"@type": "ListItem", "position": 1, "name": "Line Logic", "item": BASE + "/"},
                  {"@type": "ListItem", "position": 2, "name": "Game previews", "item": BASE + "/picks"}]
        canon = BASE + "/picks"
    jsonld = json.dumps({"@context": "https://schema.org", "@graph": [
        {"@type": "CollectionPage", "name": h1, "url": canon},
        {"@type": "ItemList", "itemListElement": [{"@type": "ListItem", "position": i + 1, "url": BASE + r["url"]}
                                                  for i, r in enumerate(rows[:100])]},
        {"@type": "BreadcrumbList", "itemListElement": crumbs}]})
    body = _PV_CSS + body + ('<div class="cta" style="margin-top:18px"><a class="btn p" href="/#plays">Today\u2019s plays \u2192</a>'
                             '<a class="btn s" href="/#record">Track record</a></div>')
    return _shell(title=title, desc=desc, canonical=canon, h1=h1, body_html=body, jsonld=jsonld,
                  data_sport=sport or "", data_scope="writeups")


def _e(x):
    import html as _hh
    return _hh.escape(str(x)) if x is not None else ""


@router.get("/picks", include_in_schema=False)
def _picks():
    return HTMLResponse(content=_pg("picks", lambda: _picks_index()), headers={"Cache-Control": "public, max-age=120"})


@router.get("/picks/{sport}", include_in_schema=False)
def _picks_sport(sport: str):
    if sport not in _WU_LIST:
        return HTMLResponse(content=_picks_index(), status_code=404)
    return HTMLResponse(content=_pg(f"picks:{sport}", lambda: _picks_index(sport)), headers={"Cache-Control": "public, max-age=120"})


# ---- IndexNow: tell Bing (and the engines that share it) about new pages ------
INDEXNOW_KEY = "8f3c1a6e2b9d4f70a5c7e1d3b6f9a248"
_IN_SENT = ("/data/indexnow_sent.json" if __import__("os").path.isdir("/data")
            else __import__("os").path.join(__import__("os").path.dirname(__import__("os").path.abspath(__file__)), ".indexnow_sent.json"))


def _gsv_parts():
    v = __import__("os").environ.get("GOOGLE_SITE_VERIFICATION", "")
    return [x.strip() for x in v.split(",") if x.strip()]


def gsv_meta():
    """Search Console's "HTML tag" method: any GOOGLE_SITE_VERIFICATION value
    that isn't a file name (the whole <meta ...> tag Google shows, or just its
    content) becomes a verification meta tag on the home page and SEO pages."""
    import re as _re, html as _h
    out = []
    for part in _gsv_parts():
        m = _re.search(r'content="([^"]+)"', part)
        tok = m.group(1) if m else (None if part.endswith(".html") or "<" in part else part)
        if tok:
            out.append(f'<meta name="google-site-verification" content="{_h.escape(tok)}">')
    return "".join(out)


@router.get("/google{code}.html", include_in_schema=False)
def _google_verify(code: str):
    """Search Console's "HTML file" method. Set GOOGLE_SITE_VERIFICATION to the
    file name Google gives (e.g. google1a2b3c4d5e6f.html); several values can be
    comma-separated (one per property)."""
    name = f"google{code}.html"
    if name in _gsv_parts():
        return Response(content=f"google-site-verification: {name}", media_type="text/html")
    return Response(status_code=404)


@router.get(f"/{INDEXNOW_KEY}.txt", include_in_schema=False)
def _indexnow_key():
    return Response(content=INDEXNOW_KEY, media_type="text/plain")


def indexnow_ping(urls):
    """Submit URLs we haven't sent before (IndexNow: Bing, Yandex, Seznam, Naver).
    Best-effort; returns how many were sent."""
    try:
        sent = set(json.load(open(_IN_SENT)))
    except Exception:
        sent = set()
    new = [u for u in dict.fromkeys(urls) if u and u not in sent][:500]
    if not new:
        return 0
    try:
        import httpx
        r = httpx.post("https://api.indexnow.org/indexnow", timeout=15, json={
            "host": "www.thelinelogic.com", "key": INDEXNOW_KEY,
            "keyLocation": f"{BASE}/{INDEXNOW_KEY}.txt", "urlList": new})
        if r.status_code in (200, 202):
            sent.update(new)
            keep = list(sent)[-5000:]
            json.dump(keep, open(_IN_SENT, "w"))
            return len(new)
        print(f"[indexnow] {r.status_code} {r.text[:120]}")
    except Exception as e:
        print(f"[indexnow] {e}")
    return 0


def preview_urls():
    """Absolute URLs of today's preview pages and hubs (for IndexNow)."""
    out = [BASE + "/picks"] + [f"{BASE}/picks/{sp}" for sp in _WU_LIST]
    try:
        out += [BASE + r["url"] for r in _previews() if r["ready"]]
    except Exception as e:
        print(f"[seo] preview urls: {e}")
    return out


@router.get("/picks/{sport}/{ref}", include_in_schema=False)
@router.get("/picks/{sport}/{ref}/{slug}", include_in_schema=False)
def _pick_page(sport: str, ref: str, slug: str = ""):
    try:
        page = _writeup_page(sport, ref)
    except Exception as e:
        print(f"[seo] writeup {sport}/{ref}: {e}")
        page = None
    if not page:
        return HTMLResponse(content=_shell(title="Writeup not available | Line Logic", desc="", canonical=BASE + "/picks",
                                           h1="This writeup isn't available", body_html='<p class="lede"><a href="/picks">See today\u2019s writeups</a></p>',
                                           jsonld="{}"), status_code=404)
    return HTMLResponse(content=page, headers={"Cache-Control": "public, max-age=300"})


@router.get("/sitemap.xml", include_in_schema=False)
def _sitemap():
    urls = [BASE + "/"]
    urls += [f"{BASE}/{_PRED_SLUG[s]}" for s in _SPORTS]
    urls += [f"{BASE}/{s}-player-props" for s in _PROP_SPORTS]
    urls += [BASE + "/weekly-recap", BASE + "/model-track-record",
             BASE + "/how-it-works", BASE + "/portal"]
    urls.append(BASE + "/picks")
    urls += [f"{BASE}/picks/{sp}" for sp in _WU_LIST]
    lastmod = {}
    try:
        import os as _os
        import time as _time
        import writeups as _W
        cut = _time.time() - 5 * 86400
        for fn in _os.listdir(_W._STORE):
            fp = _os.path.join(_W._STORE, fn)
            if not fn.endswith(".json") or _os.path.getmtime(fp) < cut:
                continue
            try:
                st = json.load(open(fp))
            except Exception:
                continue
            if not st.get("head") or not st.get("sport") or not st.get("ref"):
                continue
            u = BASE + writeup_url(st["sport"], st["ref"], st["head"])
            urls.append(u)
            lastmod[u] = str(st.get("generated_at") or "")[:10]
    except Exception as e:
        print(f"[seo] sitemap writeups: {e}")
    urls = list(dict.fromkeys(urls))
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(
            f"<url><loc>{u}</loc>" + (f"<lastmod>{lastmod[u]}</lastmod>" if lastmod.get(u) else "")
            + f"<changefreq>{'hourly' if '/picks' in u and u not in lastmod else 'daily'}</changefreq>"
            f"<priority>{'1.0' if u.endswith('/') else '0.7' if u in lastmod else '0.8'}</priority></url>"
            for u in urls
        )
        + "</urlset>"
    )
    return Response(content=body, media_type="application/xml", headers=_CACHE)


@router.get("/robots.txt", include_in_schema=False)
def _robots():
    body = f"User-agent: *\nAllow: /\nSitemap: {BASE}/sitemap.xml\n"
    return Response(content=body, media_type="text/plain", headers=_CACHE)
