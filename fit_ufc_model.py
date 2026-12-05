"""
fit_ufc_model.py — refit ufc_model_coef.json (offline; needs scikit-learn).

  python fit_ufc_model.py <workdir>
    <workdir>/ufcdata/   Greco1899/scrape_ufc_stats CSVs (ufc_event_details, ufc_fight_results,
                         ufc_fight_stats, ufc_fighter_tott)
    <workdir>/ufcodds/fightr/data/ultimate_ufc_dataset.csv   (benyamindsmith/fightr; R_odds/B_odds)

Walk-forward: the fighter model for year Y is trained only on fights before Y;
the market+model stack for year Y only on priced fights before Y. Prints the
2015-26 log-loss (market vs model vs stack) and the play-rule simulation, then
writes the all-data fit to ufc_model_coef.json.
"""
import sys, pickle, json, datetime as dt, numpy as np, pandas as pd
sys.path.insert(0, __import__('os').path.dirname(__import__('os').path.abspath(__file__)))
import ufc_model as U
from sklearn.linear_model import LogisticRegression
SP = sys.argv[1]
fights, tott = U.load_fights(SP + '/ufcdata')
rows = []
U.walk(fights, tott, lambda f, a, b: rows.append(dict(date=f['date'], na=f['na'], nb=f['nb'], y=f['res'], x=U.features(a, b))) if f['res'] in (0.0, 1.0) else None)
F = U.FEATURES
X = np.array([[r['x'][k] for k in F] for r in rows]); y = np.array([r['y'] for r in rows]); yrs = np.array([r['date'].year for r in rows])
m = pd.read_csv(SP + '/ufcodds/fightr/data/ultimate_ufc_dataset.csv', low_memory=False)
def imp(o): return 100/(o+100) if o > 0 else -o/(-o+100)
od = {}
for _, r in m.iterrows():
    if pd.isna(r.R_odds) or pd.isna(r.B_odds): continue
    d = dt.date.fromisoformat(str(r.date)[:10]); a, b = U.norm_name(r.R_fighter), U.norm_name(r.B_fighter)
    for dd in (d, d - dt.timedelta(days=1), d + dt.timedelta(days=1)):
        od[(dd, a, b)] = (float(r.R_odds), float(r.B_odds)); od[(dd, b, a)] = (float(r.B_odds), float(r.R_odds))
oa = np.array([od.get((r['date'], r['na'], r['nb']), (np.nan, np.nan))[0] for r in rows]); ob = np.array([od.get((r['date'], r['na'], r['nb']), (np.nan, np.nan))[1] for r in rows])
ia = np.where(oa > 0, 100/(oa+100), -oa/(-oa+100)); ib = np.where(ob > 0, 100/(ob+100), -ob/(-ob+100)); pm = ia/(ia+ib)
def lg(p): p = np.clip(p, 1e-4, 1-1e-4); return np.log(p/(1-p))
def LL(p, y): p = np.clip(p, 1e-4, 1-1e-4); return -(y*np.log(p) + (1-y)*np.log(1-p))
def fit(Xa, ya, C): return LogisticRegression(C=C, fit_intercept=False, max_iter=3000).fit(np.vstack([Xa, -Xa]), np.concatenate([ya, 1-ya]))
pmod = np.full(len(y), np.nan)
for Y in range(2012, 2027):
    tr = (yrs < Y) & (yrs >= 2001); te = yrs == Y
    pmod[te] = fit(X[tr], y[tr], 0.5).predict_proba(X[te])[:, 1]
ok = np.isfinite(pm) & (yrs >= 2012)
ps = np.full(len(y), np.nan)
for Y in range(2015, 2027):
    tr = ok & (yrs < Y); te = ok & (yrs == Y)
    Z = np.column_stack([lg(pm), lg(pmod)])
    ps[te] = fit(Z[tr], y[tr], 1.0).predict_proba(Z[te])[:, 1]
ev = ok & (yrs >= 2015)
g = LL(pm[ev], y[ev]) - LL(ps[ev], y[ev])
summ = {"n": int(ev.sum()), "years": "2015-2026", "logloss_market": round(float(LL(pm[ev], y[ev]).mean()), 4),
        "logloss_model_alone": round(float(LL(pmod[ev], y[ev]).mean()), 4), "logloss_blend": round(float(LL(ps[ev], y[ev]).mean()), 4),
        "gain": round(float(g.mean()), 5), "gain_se": round(float(g.std()/np.sqrt(len(g))), 5),
        "acc_model_alone": round(float(np.mean((pmod[ev] > .5) == y[ev])), 3), "acc_market": round(float(np.mean((pm[ev] > .5) == y[ev])), 3)}
print(summ)
# play rule sim: edge = p_blend - implied(with vig) in pp, odds -250..+250, quarter-Kelly capped 3u, min .5u
def dec(o): return np.where(o > 0, 1 + o/100, 1 + 100/np.abs(o))
da, db = dec(oa), dec(ob)
ea = (ps - ia)*100; eb = ((1-ps) - ib)*100
pa_ = ea >= eb; e = np.where(pa_, ea, eb); o = np.where(pa_, oa, ob); d_ = np.where(pa_, da, db); p_ = np.where(pa_, ps, 1-ps)
win = np.where(pa_, y == 1, y == 0)
kel = np.clip(0.25*(p_ - (1-p_)/(d_-1))*100, 0.5, 3.0)
sims = {}
for lo in (1.0, 2.0, 3.0, 4.0):
    sel = ev & (e >= lo) & (e <= 15) & (o >= -250) & (o <= 250)
    pnl1 = np.where(win, d_ - 1, -1); pnlk = pnl1 * kel
    r = {"bets": int(sel.sum()), "per_year": round(sel.sum()/11.9, 1), "win": round(float(win[sel].mean()), 3),
         "roi_flat": round(float(pnl1[sel].mean()), 3), "units_kelly": round(float(pnlk[sel].sum()), 1),
         "roi_kelly": round(float(pnlk[sel].sum()/kel[sel].sum()), 3),
         "since_2022": {"bets": int((sel & (yrs >= 2022)).sum()), "roi_flat": round(float(pnl1[sel & (yrs >= 2022)].mean()), 3)}}
    # by year flat roi
    r["by_year"] = {int(Y): round(float(pnl1[sel & (yrs == Y)].mean()), 3) for Y in range(2015, 2027) if (sel & (yrs == Y)).sum()}
    sims[str(lo)] = r; print(lo, r)
# favourite/dog split at 2pp
sel = ev & (e >= 2) & (e <= 15) & (o >= -250) & (o <= 250); pnl1 = np.where(win, d_ - 1, -1)
print('dogs', (sel & (o > 0)).sum(), pnl1[sel & (o > 0)].mean().round(3), 'favs', (sel & (o < 0)).sum(), pnl1[sel & (o < 0)].mean().round(3))
# final fits
lr = fit(X[yrs >= 2001], y[yrs >= 2001], 0.5)
st = fit(np.column_stack([lg(pm[ok]), lg(pmod[ok])]), y[ok], 1.0)
coef = {"version": "ufc-fm-1", "fitted": dt.date.today().isoformat(), "trained_through": str(fights[-1]['date']),
        "n_train": int((yrs >= 2001).sum()), "w": {k: round(float(c), 4) for k, c in zip(F, lr.coef_[0])},
        "blend": {"market": round(float(st.coef_[0][0]), 4), "model": round(float(st.coef_[0][1]), 4),
                  "note": "p = sigmoid(market*logit(no-vig price) + model*logit(model p)), fit on 2012-26 market prices (Ultimate UFC Dataset odds)"},
        "backtest": summ, "play_sim": sims}
json.dump(coef, open(U.COEF_FILE, 'w'), indent=1)
print(coef['blend'], coef['w'])
# calibration of blend in test
for lo, hi in ((0, .3), (.3, .45), (.45, .55), (.55, .7), (.7, 1)):
    s = ev & (ps >= lo) & (ps < hi); print('blend %.2f-%.2f n=%d pred %.3f act %.3f' % (lo, hi, s.sum(), ps[s].mean(), y[s].mean()))
