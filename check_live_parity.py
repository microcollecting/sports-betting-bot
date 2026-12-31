#!/usr/bin/env python3
"""Compare Python and browser repricing on identical saved feed snapshots.
Usage: python3 check_live_parity.py MODEL_JSON FEED_NBA_JSON FEED_NHL_JSON
"""
import copy
import json
import pathlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import props_engine as pe

ROOT = pathlib.Path(__file__).resolve().parent

JS = r"""
const fs=require('fs'),vm=require('vm');
const ctx={console,Intl,Date,Map,Set,Math};
ctx.window=ctx;vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),ctx);
const x=JSON.parse(fs.readFileSync(0,'utf8'));
const L=ctx.SBBLive;
const r=L.build(x.model,x.feeds,x.now,new Date(x.now));
const earlier=x.history.map(e=>r.evaluateEarlier(e));
// Price every modeled side, including offers that do not qualify.
const all=x.history.filter(e=>e.probe).map(e=>{
 const v=r.evaluateEarlier({...e,result:'',});
 return v.current;
});
process.stdout.write(JSON.stringify({
 candidates:r.candidates,
 bet365:L.select(r,['bet365']),
 all:L.select(r,Object.values(x.model.feed.books)),
 allDirect:all
}));
"""

def key(c):
    return (c["sport"], c["norm_player"], c["market"])

def compare(model, feeds, now, label, tolerance=0.1):
    model = copy.deepcopy(model)
    model["dateEt"] = now.astimezone(pe.ET).strftime("%Y-%m-%d")
    original_dt, original_http, original_today = pe.datetime, pe.http_get_json, pe.today_et_str

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    parsed = {}
    try:
        pe.datetime = Frozen
        pe.today_et_str = lambda: now.astimezone(pe.ET).strftime("%Y-%m-%d")
        for sport, lid in (("nba", 4), ("nhl", 3)):
            pe.http_get_json = lambda *a, _s=sport, **kw: feeds[_s]
            parsed[sport] = pe.fetch_an_props(lid, sport)
    finally:
        pe.http_get_json = original_http
        # Keep frozen time during evaluation; restored below.

    try:
        raw_candidates = []
        probes = []
        direct = []
        for m in model["players"]:
            d = parsed[m["sport"]]["grouped"].get((m["norm_player"], m["market"]))
            if not d:
                continue
            c = pe.evaluate_candidate(d, m["pred_val"], m["resid_sd"], m["is_poisson"],
                                      m["has_catalyst"], m["catalyst_text"], m["extra"], m["catalyst_side"])
            g = parsed[m["sport"]]["games"].get(d["event_id"], {})
            if c and not pe.game_started(d["start_utc"], g.get("status", ""), now):
                raw_candidates.append(c)

            # Probe every book/side independently to cover nonqualifying offers too.
            for b, sd in d["books"].items():
                for side in ("over", "under"):
                    q = sd.get(side)
                    if not q:
                        continue
                    probes.append({
                        "probe": True, "sport": m["sport"], "player": m["player"],
                        "norm_player": m["norm_player"], "market": m["market"], "book": b,
                        "side": side.upper(), "line": q["line"], "open_odds": q["odds"],
                        "start_utc": d["start_utc"], "matchup": d["matchup"], "date": d["game_date_et"],
                    })
                    pred, sd_ = m["pred_val"], m["resid_sd"]
                    p = pe.poisson_sf(q["line"], pred) if m["is_poisson"] else 1 - pe.norm_cdf((q["line"] - pred) / sd_)
                    cal = pe.calibrated_p_over(m["sport"], m["market"], q["line"], pred, p)
                    cw = cal if side == "over" else 1 - cal
                    mk, _ = pe.market_novig_for_side(d["books"], q["line"], side, q["odds"])
                    pw = pe.LIVE_MODEL_WEIGHT * cw + (1 - pe.LIVE_MODEL_WEIGHT) * mk
                    edge = pw - pe.american_to_breakeven(q["odds"])
                    req = pe.min_edge_for(m["sport"], m["market"], bool(m["has_catalyst"] and side.upper() == m["catalyst_side"]))
                    cat = bool(m["has_catalyst"] and side.upper() == m["catalyst_side"])
                    ev = pe.calc_ev(pw, q["odds"])
                    o = {
                        "model_prob": pw * 100, "calibrated_model_prob": cw * 100,
                        "market_novig_prob": mk * 100, "edge_prob": edge * 100, "ev_pct": ev * 100,
                        "min_odds": pe.minimum_odds_for(pw, req),
                        "stake_pct": pe.stake_pct_for(edge * 100, cat),
                        "qualifies": q["odds"] >= pe.MAX_JUICE and edge >= req and ev > 0,
                    }
                    if b == "bet365":
                        o.update(pe.soft_line_check(d, side, q["line"], q["odds"], pred, sd_, m["is_poisson"]))
                    direct.append(o)

        candidates = pe.review_large_edges(raw_candidates)
        payload = {"model": model, "feeds": feeds, "now": now.isoformat(), "history": probes}
        run = subprocess.run(["node", "-e", JS, str(ROOT / "js/live_pricing.js")],
                             input=json.dumps(payload), text=True, capture_output=True, check=True)
        js = json.loads(run.stdout)
        errors = []
        maximum = 0.0

        def num(a, b, what):
            nonlocal maximum
            if a is None or b is None:
                if a != b:
                    errors.append(f"{what}: {a} != {b}")
                return
            diff = abs(float(a) - float(b))
            maximum = max(maximum, diff)
            if diff > tolerance + 1e-9:
                errors.append(f"{what}: Python {a}, JS {b}")

        def eq(a, b, what):
            if a != b:
                errors.append(f"{what}: Python {a!r}, JS {b!r}")

        py_map = {key(c): c for c in candidates}
        js_map = {key(c): c for c in js["candidates"]}
        eq(set(py_map), set(js_map), "candidate sets")
        for k in py_map.keys() & js_map.keys():
            a, b = py_map[k], js_map[k]
            eq(set(a["books"]), set(b["books"]), f"{k} books")
            eq(bool(a["has_catalyst"]), bool(b["has_catalyst"]), f"{k} catalyst")
            for book in a["books"].keys() & b["books"].keys():
                x, y = a["books"][book], b["books"][book]
                for f in ("side", "line", "odds", "qualifies", "excluded", "verify", "min_odds", "stake_pct", "market_novig_source"):
                    eq(x.get(f), y.get(f), f"{k} {book} {f}")
                if book == "bet365":
                    eq(x.get("soft_line"), y.get("soft_line"), f"{k} soft line")

        reviewed_excluded = 0
        for i, (pr, x) in enumerate(zip(probes, direct)):
            y = js["allDirect"][i]
            if y is None:
                errors.append(f"missing JS offer {pr['player']} {pr['book']} {pr['side']}")
                continue
            label_ = f"{pr['player']} {pr['market']} {pr['book']} {pr['side']}"
            for f in ("model_prob", "calibrated_model_prob", "market_novig_prob", "edge_prob", "ev_pct"):
                num(x[f], y.get(f), f"{label_} {f}")
            for f in ("min_odds", "stake_pct"):
                eq(x[f], y.get(f), f"{label_} {f}")
            if pr["book"] == "bet365":
                eq(x["soft_line"], y.get("soft_line"), f"{label_} soft_line")
                num(x.get("soft_line_gap_pct"), y.get("soft_line_gap_pct"), f"{label_} soft gap")
            if not x["qualifies"]:
                eq(False, y.get("qualifies"), f"{label_} qualifies")
            elif not y.get("qualifies"):
                if y.get("excluded"):
                    reviewed_excluded += 1
                else:
                    errors.append(f"{label_}: Python qualifies, JS does not")

        def picks(items):
            return [(p.get("cand", p)["sport"], p.get("cand", p)["norm_player"], p.get("cand", p)["market"],
                     p.get("offer", p.get("active_offer"))["book"],
                     p.get("offer", p.get("active_offer"))["side"],
                     p.get("offer", p.get("active_offer"))["line"],
                     p.get("offer", p.get("active_offer"))["odds"]) for p in items]

        eq(picks(pe.select_top5(candidates, ["bet365"])), picks(js["bet365"]), "bet365 Top 5")
        books = list(dict.fromkeys(model["feed"]["books"].values()))
        eq(picks(pe.select_top5(candidates, books)), picks(js["all"]), "all-books Top 5")

        # Check review exclusions across all comparable candidate offers.
        print(f"{label}: {len(probes)} offers, {len(candidates)} Python candidates, "
              f"{len(js['candidates'])} JS candidates, {reviewed_excluded} JS role exclusions, "
              f"max numeric difference {maximum:.4f}, errors {len(errors)}")
        for e in errors[:20]:
            print("  ", e)
        if errors:
            raise SystemExit(1)
    finally:
        pe.datetime, pe.http_get_json, pe.today_et_str = original_dt, original_http, original_today


def main():
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    model = json.loads(pathlib.Path(sys.argv[1]).read_text())
    if model.get("encoding") == "gzip-base64":
        import base64, gzip
        model = json.loads(gzip.decompress(base64.b64decode(model["data"])))
    feeds = {"nba": json.loads(pathlib.Path(sys.argv[2]).read_text()),
             "nhl": json.loads(pathlib.Path(sys.argv[3]).read_text())}
    stamp = model.get("generatedAtUtc")
    now = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if stamp else datetime.now(timezone.utc)
    compare(model, feeds, now, "Saved snapshot")

    # Move every line down by one point to check repricing of changed lines.
    moved = copy.deepcopy(feeds)
    for d in moved.values():
        for p in d.get("playerProps", []):
            for ln in p.get("lines", []):
                if ln.get("value") is not None:
                    ln["value"] = float(ln["value"]) - 1.0
    compare(model, moved, now, "Moved lines (-1)")

if __name__ == "__main__":
    main()
