#!/usr/bin/env python3
"""Fit deployable calibration params on all walk-forward OOS rows, and evaluate shrink weights."""
import json, math, os, pathlib
import numpy as np, pandas as pd
import sys

ROOT = pathlib.Path(__file__).resolve().parent
REPO = ROOT.parent
RESEARCH_DATA_DIR = pathlib.Path(os.environ.get("RESEARCH_DATA_DIR", str(REPO / "research_data")))
OOS_DIR = pathlib.Path(os.environ.get("OOS_PREDS_DIR", str(RESEARCH_DATA_DIR / "oos_preds")))
sys.path.insert(0, str(ROOT))

df = pd.read_csv(OOS_DIR / "oos.csv")
df["date"] = df["date"].astype(str).str.replace("-", "")
rh = lambda x: np.floor(x) + 0.5

def ncdf(x):
    return 0.5 * (1 + np.vectorize(math.erf)(np.asarray(x, dtype=float) / math.sqrt(2)))

def pois_cdf_arr(k, lam):
    out = np.zeros(len(lam))
    for j, (kk, l) in enumerate(zip(k, lam)):
        if kk < 0: continue
        term = math.exp(-l); c = term
        for i in range(1, int(kk) + 1):
            term *= l / i; c += term
        out[j] = min(1.0, c)
    return out

def raw_p_over(sport, line, mu, sd):
    if sport == "nba":
        return 1 - ncdf((line - mu) / sd)
    return 1 - pois_cdf_arr(np.floor(line).astype(int), np.clip(mu, 0.05, None))

def ecdf_p_over(line, mu, resid_sorted):
    thr = np.asarray(line) - np.asarray(mu)
    idx = np.searchsorted(resid_sorted, thr, side="right")
    n = len(resid_sorted)
    return (n - idx + 0.5) / (n + 1.0)

def logit(p):
    p = np.clip(p, 1e-4, 1 - 1e-4); return np.log(p / (1 - p))

def platt_fit(p, y):
    X = np.column_stack([np.ones(len(p)), logit(p)]); w = np.zeros(2)
    for _ in range(50):
        q = 1 / (1 + np.exp(-(X @ w)))
        H = X.T @ (X * (q * (1 - q))[:, None]) + 1e-6 * np.eye(2)
        step = np.linalg.solve(H, X.T @ (q - y)); w -= step
        if np.abs(step).max() < 1e-9: break
    return w

def platt_apply(w, p):
    return 1 / (1 + np.exp(-(w[0] + w[1] * logit(p))))

def brier(p, y): return float(np.mean((np.asarray(p) - np.asarray(y)) ** 2))
def logloss(p, y):
    p = np.clip(p, 1e-6, 1 - 1e-6); return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))

params = {"note": "Empirical residual CDF (walk-forward OOS) + Platt scaling; market blend p = w*p_model + (1-w)*p_market_novig", "markets": {}}
rows_all = []
for sport, mkt in [("nba","PTS"),("nba","REB"),("nba","AST"),("nhl","SOG"),("nhl","PTS")]:
    g = df[(df.sport == sport) & (df.market == mkt)].copy()
    sd = max(1.2, float((g.actual - g.pred).std())) if sport == "nba" else 1.0
    rm = np.sort((g.actual - g.pred).values)
    rk = np.sort((g.actual - g.mkt_base).values)
    parts = []
    for off in [-3,-2,-1,0,1,2,3]:
        line = rh(g.mkt_base.values) + off
        line = np.where(line < 0.5, 0.5, line)
        parts.append(pd.DataFrame({
            "date": g.date.values, "sport": sport, "market": mkt, "player_name": g.player_name.values,
            "game_id": g.game_id.values, "off": off, "line": line, "pred": g.pred.values, "mkt_base": g.mkt_base.values,
            "actual": g.actual.values, "is_cat": g.is_cat.values,
            "p_raw": raw_p_over(sport, line, g.pred.values, sd),
            "p_emp": ecdf_p_over(line, g.pred.values, rm),
            "p_mkt": ecdf_p_over(line, g.mkt_base.values, rk),
            "y": (g.actual.values > line).astype(float),
        }))
    R = pd.concat(parts, ignore_index=True)
    pl = platt_fit(R.p_emp.values, R.y.values)
    R["p_cal"] = platt_apply(pl, R.p_emp.values)
    params["markets"][f"{sport}_{mkt}"] = {
        "sport": sport, "market": mkt, "sd_raw": round(sd, 4),
        "resid_model": [round(float(x), 4) for x in rm],
        "resid_market": [round(float(x), 4) for x in rk],
        "platt": [round(float(pl[0]), 5), round(float(pl[1]), 5)],
    }
    rows_all.append(R)
    print(sport, mkt, "platt", np.round(pl, 4), "brier raw %.5f emp %.5f cal %.5f mkt %.5f" % (
        brier(R.p_raw, R.y), brier(R.p_emp, R.y), brier(R.p_cal, R.y), brier(R.p_mkt, R.y)))

R = pd.concat(rows_all, ignore_index=True)
R.to_csv(OOS_DIR / "calib_rows_full.csv", index=False)

# weight sweep on pooled logloss / brier
print("w sweep (pooled): w, brier, logloss")
best = None
for w in np.linspace(0, 1, 21):
    p = w * R.p_cal + (1 - w) * R.p_mkt
    b, l = brier(p, R.y), logloss(p, R.y)
    if best is None or l < best[2]: best = (w, b, l)
    print("  %.2f %.5f %.5f" % (w, b, l))
print("best w by logloss:", best)
params["w_fit_vs_rolling_proxy"] = round(float(best[0]), 2)
json.dump(params, open(REPO / "history" / "calibration_params.json", "w"))
print("saved params; resid counts", {k: len(v["resid_model"]) for k, v in params["markets"].items()})
