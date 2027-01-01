// Browser-side repricing of the precomputed model. Read-only with respect to the bet log.
(function (global) {
  'use strict';

  const dayFmt = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit'
  });
  const clockFmt = new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit', hour12: true
  });
  function day(d) {
    const p = {};
    dayFmt.formatToParts(d).forEach(x => { p[x.type] = x.value; });
    return p.year + '-' + p.month + '-' + p.day;
  }
  function clock(d) { return clockFmt.format(d) + ' ET'; }
  function normName(name) {
    if (!name) return '';
    const s = String(name).normalize('NFKD').replace(/[^\x00-\x7F]/g, '').toLowerCase().trim();
    return s.replace(/\b(jr|sr|ii|iii|iv|v)\b\.?/g, '')
      .replace(/[^a-z0-9 ]+/g, '').replace(/\s+/g, ' ').trim();
  }
  function round(x, n = 2) { return Number(x.toFixed(n)); }
  function pyRound(x) {
    const f = Math.floor(x);
    if (x - f === 0.5) return f % 2 === 0 ? f : f + 1;
    return Math.round(x);
  }
  function breakeven(o) { o = Number(o); return o > 0 ? 100 / (o + 100) : Math.abs(o) / (Math.abs(o) + 100); }
  function decimal(o) { o = Number(o); return o > 0 ? 1 + o / 100 : 1 + 100 / Math.abs(o); }
  function mean(a) { return a.reduce((s, x) => s + x, 0) / a.length; }
  const same = (a, b) => Math.abs(Number(a) - Number(b)) < 1e-6;

  // Numerical Recipes erfc approximation; relative error below 1.2e-7.
  function normCdf(x) {
    const z = Math.abs(x) / Math.SQRT2;
    const t = 1 / (1 + 0.5 * z);
    const c = t * Math.exp(-z * z - 1.26551223 + t * (1.00002368 + t * (0.37409196 +
      t * (0.09678418 + t * (-0.18628806 + t * (0.27886807 + t * (-1.13520398 +
      t * (1.48851587 + t * (-0.82215223 + t * 0.17087277)))))))));
    return x >= 0 ? 1 - 0.5 * c : 0.5 * c;
  }
  function poisson(line, lam) {
    if (lam <= 0) return 0;
    const k = Math.floor(line);
    let cdf = 0, term = Math.exp(-lam);
    cdf += term;
    for (let i = 1; i <= k; i++) { term *= lam / i; cdf += term; }
    return Math.max(0, Math.min(1, 1 - cdf));
  }
  function started(start, status, now) {
    const st = String(status || '').toLowerCase();
    if (st && !['scheduled', 'pre', 'pregame', 'pre-game', 'not_started', 'unknown'].includes(st)) return true;
    if (!start) return false;
    const t = Date.parse(start);
    return Number.isFinite(t) && t <= now.getTime();
  }
  function parseDate(v) {
    if (!v) return null;
    let s = String(v);
    if (!/(Z|[+-]\d\d:?\d\d)$/i.test(s)) s += 'Z';
    const d = new Date(s);
    return Number.isFinite(d.getTime()) ? d : null;
  }

  function parseFeed(model, sport, data, fetchedAt, now = new Date()) {
    if (!data || typeof data !== 'object' || !Array.isArray(data.playerProps)) {
      throw new Error('Unexpected ' + sport.toUpperCase() + ' odds response');
    }
    const cfg = model.feed;
    const today = day(now);
    const games = new Map();
    const alias = (cfg.teamAliases && cfg.teamAliases[sport]) || {};
    const team = v => {
      const a = String(v || '').toUpperCase();
      return alias[a] || a;
    };
    for (const g of data.games || []) {
      const teams = new Map((g.teams || []).map(t => [t.id, team(t.abbr)]));
      const away = teams.get(g.away_team_id) || '';
      const home = teams.get(g.home_team_id) || '';
      const st = g.start_time || '';
      const dt = parseDate(st);
      games.set(g.id, {
        event_id: g.id, away_id: g.away_team_id, home_id: g.home_team_id,
        away, home, matchup: away && home ? away + ' @ ' + home : '',
        start_utc: st, game_date_et: dt ? day(dt) : today, status: g.status || ''
      });
    }
    const players = new Map((data.players || []).map(p => [p.id, p]));
    const grouped = new Map();
    const booksSeen = new Set();
    const markets = cfg.markets[sport];
    for (const prop of data.playerProps) {
      const market = markets[prop.custom_pick_type_display_name];
      if (!market) continue;
      const p = players.get(prop.player_id) || {};
      const name = p.full_name || p.abbr || prop.player_abbr || '';
      if (!name) continue;
      const n = normName(name);
      const tid = prop.team_id || p.team_id;
      for (const ln of prop.lines || []) {
        if (ln.is_alt_market || ln.is_live) continue;
        if (cfg.inactiveStatuses.includes(String(ln.line_status || '').trim().toLowerCase())) continue;
        const book = cfg.books[String(ln.book_id)];
        if (!book) continue;
        const g = games.get(ln.event_id);
        if (!g || g.game_date_et !== today) continue;
        const side = String(ln.side == null ? '' : ln.side).toLowerCase();
        if (side !== 'over' && side !== 'under') continue;
        if (ln.value == null || ln.odds == null) continue;
        const line = Number(ln.value), rawOdds = Number(ln.odds);
        if (!Number.isFinite(line) || !Number.isFinite(rawOdds)) continue;
        const odds = pyRound(rawOdds);
        const key = n + '|' + market;
        if (!grouped.has(key)) {
          const home = tid === g.home_id;
          grouped.set(key, {
            sport, player: name, norm_player: n, team: home ? g.home : g.away,
            opp: home ? g.away : g.home, matchup: g.matchup, event_id: g.event_id,
            start_utc: g.start_utc, game_date_et: g.game_date_et, market, books: {}
          });
        }
        const d = grouped.get(key);
        const b = d.books[book] || (d.books[book] = {});
        const updated = parseDate(ln.updated_at);
        const quote = {
          line, odds,
          price_as_of_utc: updated ? updated.toISOString() : fetchedAt,
          price_time_source: updated ? 'feed' : 'fetch'
        };
        const prev = b[side];
        if (!prev || Math.abs(odds + 110) < Math.abs(prev.odds + 110)) b[side] = quote;
        booksSeen.add(book);
      }
    }
    return { games, grouped, booksSeen: Array.from(booksSeen).sort() };
  }

  function context(model) {
    const cache = new Map();
    function probabilities(m, line) {
      const id = m._id + '|' + line;
      if (m._id != null && cache.has(id)) return cache.get(id);
      const raw = m.is_poisson ? poisson(line, m.pred_val) :
        1 - normCdf((line - m.pred_val) / m.resid_sd);
      const prm = model.calibration[m.sport + '_' + m.market];
      let cal = raw;
      if (prm) {
        const res = prm.resid_model, n = res.length;
        const x = line - m.pred_val;
        let lo = 0, hi = n;
        while (lo < hi) {
          const mid = (lo + hi) >>> 1;
          if (res[mid] <= x) lo = mid + 1; else hi = mid;
        }
        let emp = (n - lo + 0.5) / (n + 1);
        emp = Math.min(Math.max(emp, 1e-4), 1 - 1e-4);
        const z = prm.platt[0] + prm.platt[1] * Math.log(emp / (1 - emp));
        cal = 1 / (1 + Math.exp(-z));
      }
      const out = { raw, cal };
      if (m._id != null && cache.has(id)) return cache.get(id);
      if (m._id != null) cache.set(id, out);
      return out;
    }

    function twoSided(sd, line, side) {
      const opp = side === 'over' ? 'under' : 'over';
      if (sd && sd[side] && sd[opp] && same(sd[side].line, line) && same(sd[opp].line, line)) {
        const x = breakeven(sd[side].odds), y = breakeven(sd[opp].odds);
        return x / (x + y);
      }
      return null;
    }

    function market(books, line, side, odds) {
      const opp = side === 'over' ? 'under' : 'over';
      const b365 = twoSided(books.bet365, line, side);
      if (b365 != null) return [b365, 'same-book pair'];
      const named = ['DraftKings', 'FanDuel', 'Caesars', 'BetMGM'];
      const pairs = [];
      for (const b of named) {
        const nv = twoSided(books[b], line, side);
        if (nv != null) pairs.push(nv);
      }
      if (pairs.length) return [mean(pairs), 'consensus two-sided'];
      const ss = [], oo = [];
      for (const sd of Object.values(books)) {
        if (sd[side] && same(sd[side].line, line)) ss.push(breakeven(sd[side].odds));
        if (sd[opp] && same(sd[opp].line, line)) oo.push(breakeven(sd[opp].odds));
      }
      if (ss.length && oo.length) {
        const a = mean(ss), c = mean(oo);
        return [a / (a + c), 'cross-book pair'];
      }
      return [Math.max(0.02, breakeven(odds) - model.halfHold), 'devig posted side'];
    }

    function minimum(pWin, req) {
      const rules = model.rules;
      const p = pWin - req;
      if (p <= 0) return null;
      if (p >= 1) return rules.maxJuice;
      const raw = p < 0.5 ? 100 * (1 - p) / p : -100 * p / (1 - p);
      let odds = Math.ceil(raw - 1e-7);
      if (odds > -100 && odds < 100) odds = (p >= 0.5 || odds === 0) ? 100 : odds;
      return Math.max(odds, rules.maxJuice);
    }

    function soft(m, books, side, line, odds) {
      const out = { soft_line: false, soft_line_gap_pct: null, consensus_novig_prob: null, consensus_books: [] };
      const mine = books.bet365 || {};
      const opp = side === 'over' ? 'under' : 'over';
      if (mine[opp] && same(mine[opp].line, line)) return out;
      const devig = o => Math.min(0.98, Math.max(0.02, breakeven(o) - model.halfHold));
      const at = (q, l) => !!q && same(q.line, l);
      const target = probabilities(m, line).cal;

      function estimates(onlySame) {
        const est = [], names = [];
        for (const [b, sd] of Object.entries(books)) {
          if (b === 'bet365') continue;
          const a = sd[side], c = sd[opp];
          let av = [];
          if (a) av.push([a, side]);
          if (c) av.push([c, opp]);
          if (onlySame) av = av.filter(x => at(x[0], line));
          if (!av.length) continue;
          let l, fair;
          if (av.length === 2 && at(c, a.line)) {
            const x = breakeven(a.odds), y = breakeven(c.odds);
            l = Number(a.line);
            fair = x / (x + y);
          } else {
            let best = av[0];
            for (const x of av.slice(1)) {
              if (Math.abs(Number(x[0].line) - line) < Math.abs(Number(best[0].line) - line)) best = x;
            }
            l = Number(best[0].line);
            fair = devig(best[0].odds);
            if (best[1] !== side) fair = 1 - fair;
          }
          if (!same(l, line)) {
            if (Math.abs(l - line) > Math.max(1.5 * Number(m.resid_sd), 1.5)) continue;
            const delta = target - probabilities(m, l).cal;
            fair += side === 'over' ? delta : -delta;
            fair = Math.min(0.98, Math.max(0.02, fair));
          }
          est.push(fair);
          names.push(b);
        }
        return [est, names];
      }
      let [est, used] = estimates(true);
      if (!est.length) [est, used] = estimates(false);
      if (!est.length) return out;
      const sorted = est.slice().sort((a, b) => a - b);
      const mid = Math.floor(sorted.length / 2);
      const consensus = sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
      const gap = consensus - devig(odds);
      return {
        soft_line: Math.abs(gap) > model.rules.softLineGap,
        soft_line_gap_pct: round(gap * 100),
        consensus_novig_prob: round(consensus * 100),
        consensus_books: used
      };
    }

    function review(m, o) {
      o.verify = false;
      o.review_note = '';
      o.excluded = false;
      if (!o.qualifies || o.edge_prob < model.rules.roleReviewEdgePct) return;
      const role = m.role, side = o.side, line = Number(o.line), marketName = m.market;
      const reasons = [];
      let explained = false;
      if (!role) {
        reasons.push('insufficient game log to verify role');
      } else {
        if (m.sport === 'nba' && role.st_stat != null && role.bn_stat != null) {
          if (side === 'UNDER' && line >= role.st_stat - 0.5 && m.model_proj <= (role.st_stat + role.bn_stat) / 2) {
            explained = true;
            reasons.push('line matches starter-role production; model projects bench-level role');
          }
          if (side === 'OVER' && line <= role.bn_stat + 0.5 && m.model_proj >= (role.st_stat + role.bn_stat) / 2 && role.l5_starter < 0.4) {
            explained = true;
            reasons.push('line matches bench-role production; recent starts do not support model');
          }
        }
        if (side === 'UNDER' && role.l5_min >= role.season_min + 4) {
          explained = true;
          reasons.push('L5 minutes up sharply vs season (bigger role)');
        }
        if (side === 'OVER' && role.l5_min <= role.season_min - 4) {
          explained = true;
          reasons.push('L5 minutes down sharply vs season (smaller role)');
        }
        if (Math.abs(role.l5_stat - line) + 0.25 < Math.abs(role.l5_stat - m.model_proj) &&
            Math.abs(m.model_proj - line) >= 0.3 * Math.max(1, Math.abs(line))) {
          explained = true;
          reasons.push('L5 production is closer to the line than to the model projection');
        }
        if (side === 'UNDER' && m.vacated >= 30) {
          explained = true;
          reasons.push(m.vacated_reason);
        }
        reasons.push(role.summary);
      }
      if (!explained && o.edge_prob <= model.rules.staleEdgePct) return;
      if (explained) {
        o.qualifies = false;
        o.excluded = true;
        o.review_note = 'EXCLUDED (stale/role): ' + reasons.join(' | ');
      } else {
        o.verify = true;
        o.review_note = 'VERIFY: post-calibration edge > 12% | ' + reasons.join(' | ');
      }
    }

    function offer(m, books, book, side) {
      const q = (books[book] || {})[side];
      if (!q) return null;
      const sideU = side.toUpperCase();
      const cat = !!(m.has_catalyst && sideU === m.catalyst_side);
      const req = m.gates[sideU];
      const line = Number(q.line), odds = Number(q.odds);
      const pr = probabilities(m, line);
      const rawWin = side === 'over' ? pr.raw : 1 - pr.raw;
      const calWin = side === 'over' ? pr.cal : 1 - pr.cal;
      const [mk, src] = market(books, line, side, odds);
      const w = model.modelWeight;
      const pWin = w * calWin + (1 - w) * mk;
      const be = breakeven(odds);
      const edge = pWin - be;
      const ev = pWin * decimal(odds) - 1;
      const passes = odds >= model.rules.maxJuice;
      const qualifies = passes && edge >= req && ev > 0;
      const rules = model.rules;
      let tier = edge * 100 < rules.stakeThresholds[0] ? 0 : (edge * 100 < rules.stakeThresholds[1] ? 1 : 2);
      if (cat) tier = Math.min(2, tier + 1);
      const o = {
        book, side: sideU, line, odds,
        breakeven: round(be * 100),
        model_prob: round(pWin * 100),
        raw_model_prob: round(rawWin * 100),
        calibrated_model_prob: round(calWin * 100),
        market_novig_prob: round(mk * 100),
        market_novig_source: src,
        edge_prob: round(edge * 100),
        ev_pct: round(ev * 100),
        rank_score: round(ev * (cat ? rules.catalystEvMult : 1) * 100, 3),
        passes_juice: passes, qualifies, has_catalyst: cat,
        req_edge_pct: round(req * 100, 1),
        stake_pct: rules.stakeTiers[tier],
        min_odds: minimum(pWin, req),
        price_as_of_utc: q.price_as_of_utc,
        price_time_source: q.price_time_source,
        price_as_of_et: clock(new Date(q.price_as_of_utc))
      };
      if (book === 'bet365') Object.assign(o, soft(m, books, side, line, odds));
      return o;
    }
    return { offer, review };
  }

  function abbrevKey(name) {
    const n = normName(name);
    const parts = n.split(' ').filter(Boolean);
    return parts.length >= 2 ? (parts[0][0] + ' ' + parts[parts.length - 1]) : n;
  }

  function defaultGate(sport, market) {
    if ((sport === 'nba' && market === 'AST') || (sport === 'nhl' && market === 'PTS')) return 0.06;
    return 0.05;
  }

  function build(model, rawFeeds, fetchedAt, now = new Date()) {
    const today = day(now);
    const staleModelFallback = model.dateEt !== today;
    if (staleModelFallback && !(model.fallbackBaselines && Object.keys(model.fallbackBaselines).length)) {
      throw new Error('The precomputed model is for ' + model.dateEt + ', not today');
    }
    const feeds = {};
    for (const sport of Object.keys(model.feed.leagues)) {
      feeds[sport] = parseFeed(model, sport, rawFeeds[sport], fetchedAt, now);
    }
    const ctx = context(model);
    const candidates = [], models = {};
    let activePlayers = model.players;
    if (staleModelFallback) {
      activePlayers = [];
      const fb = model.fallbackBaselines || {};
      for (const sport of Object.keys(feeds)) {
        for (const d of feeds[sport].grouped.values()) {
          const pkey = sport === 'nba' ? d.norm_player : abbrevKey(d.player);
          const base = fb[sport + '|' + pkey + '|' + d.market];
          if (!base) continue;
          const gate = defaultGate(sport, d.market);
          activePlayers.push({
            sport, player: d.player, norm_player: d.norm_player, pos: d.pos || '',
            team: d.team, opp: d.opp, matchup: d.matchup, event_id: d.event_id,
            start_utc: d.start_utc, start_et: d.start_utc ? clock(new Date(d.start_utc)) : '',
            game_date_et: d.game_date_et, market: d.market,
            pred_val: base.pred_val, model_proj: round(base.pred_val),
            resid_sd: base.resid_sd, is_poisson: !!base.is_poisson,
            has_catalyst: false, catalyst_text: '', catalyst_side: 'OVER',
            gates: { OVER: gate, UNDER: gate },
            role: base.role || null, vacated: 0, vacated_reason: '',
            snapshot_flags: {}, extra: {}
          });
        }
      }
    }
    activePlayers.forEach((p, i) => {
      p._id = i;
      models[p.sport + '|' + p.norm_player + '|' + p.market] = p;
    });
    let unmatched = 0;
    for (const sport of Object.keys(feeds)) {
      for (const d of feeds[sport].grouped.values()) {
        if (!models[sport + '|' + d.norm_player + '|' + d.market]) unmatched++;
      }
    }

    for (const m of activePlayers) {
      const feed = feeds[m.sport];
      const d = feed && feed.grouped.get(m.norm_player + '|' + m.market);
      if (!d) continue;
      const g = feed.games.get(d.event_id) || {};
      if (started(d.start_utc, g.status, now)) continue;
      const books = {};
      let any = false, bestScore = -999, bestSide = 'OVER';
      for (const [book, sd] of Object.entries(d.books)) {
        let best = null;
        for (const side of ['over', 'under']) {
          if (!sd[side]) continue;
          const o = ctx.offer(m, d.books, book, side);
          if (!best || (o.qualifies && !best.qualifies) ||
              (o.qualifies === best.qualifies && o.rank_score > best.rank_score)) best = o;
        }
        if (best) {
          books[book] = best;
          if (best.qualifies) any = true;
          if (best.rank_score > bestScore) {
            bestScore = best.rank_score;
            bestSide = best.side;
          }
        }
      }
      if (!any) continue;
      const notes = [], excluded = [];
      let ok = false;
      for (const [book, o] of Object.entries(books)) {
        ctx.review(m, o);
        if (o.qualifies) ok = true;
        if (o.verify) notes.push(book + ': ' + o.review_note);
        if (o.excluded) excluded.push(book + ': ' + o.review_note);
      }
      if (!ok) continue;
      const cat = !!(m.has_catalyst && bestSide === m.catalyst_side);
      candidates.push({
        sport: m.sport, player: m.player, norm_player: m.norm_player, pos: m.pos,
        team: d.team, opp: d.opp, matchup: d.matchup, event_id: d.event_id,
        start_utc: d.start_utc, start_et: d.start_utc ? clock(new Date(d.start_utc)) : '',
        game_date_et: d.game_date_et, market: m.market,
        model_proj: m.model_proj, resid_sd: round(m.resid_sd), is_poisson: m.is_poisson,
        has_catalyst: cat, catalyst_text: cat ? m.catalyst_text : '',
        catalyst_side: m.catalyst_side, req_edge_pct: round(m.gates[bestSide] * 100, 1),
        best_side: bestSide, extra: m.extra, books,
        review_notes: notes, excluded_notes: excluded
      });
    }
    const bookSet = new Set();
    Object.values(feeds).forEach(f => f.booksSeen.forEach(b => bookSet.add(b)));

    function evaluateEarlier(e) {
      const feed = feeds[e.sport];
      const n = e.norm_player || normName(e.player);
      const d = feed && feed.grouped.get(n + '|' + e.market);
      const side = String(e.side).toLowerCase();
      const q = d && d.books[e.book] && d.books[e.book][side];
      const m = models[e.sport + '|' + n + '|' + e.market];
      let gameStatus = '';
      if (feed) {
        for (const g of feed.games.values()) {
          if (g.matchup === e.matchup && g.game_date_et === e.date) { gameStatus = g.status; break; }
        }
      }
      const isStarted = started((d && d.start_utc) || e.start_utc, gameStatus, now);
      let current = null;
      if (q && m) {
        current = ctx.offer(m, d.books, e.book, side);
        ctx.review(m, current);
      } else if (q) {
        current = { line: q.line, odds: q.odds, edge_prob: null, qualifies: false };
      } else if (d && d.books[e.book]) {
        // Book still lists this market, only the other side: a move, not a pull.
        const other = side === 'over' ? 'under' : 'over';
        const oq = d.books[e.book][other];
        if (oq) current = { line: Number(oq.line) === Number(e.line) ? Number(e.line) + 0.5 : oq.line, odds: oq.odds, edge_prob: null, qualifies: false };
      }
      return classify(e, current, isStarted);
    }

    return {
      candidates, booksAvailable: Array.from(bookSet).sort(),
      feedStatus: {
        nbaProps: feeds.nba ? feeds.nba.grouped.size : 0,
        nhlProps: feeds.nhl ? feeds.nhl.grouped.size : 0,
        nhlBet365Posted: !!(feeds.nhl && feeds.nhl.booksSeen.includes('bet365'))
      },
      unmatched, evaluateEarlier, staleModelFallback, modelDateEt: model.dateEt, dateEt: today
    };
  }

  function loggedReason(e) {
    const r = String(e.pulled_reason || '').toLowerCase();
    if (r.includes('stale/role') || r.includes('role review')) return 'role excluded';
    if (r.includes('line ') && r.includes(' vanished; now ')) return 'line moved';
    if (r.includes('line moved')) return 'line moved';
    if (r.includes('vanished') || r.includes('pulled from feed')) return 'pulled';
    if (r.includes('worse than minimum')) return 'price moved';
    return 'edge below gate';
  }

  function classify(e, current, isStarted) {
    let reason = '';
    if (isStarted) reason = e.result === 'pulled/moved' ? loggedReason(e) : 'game started';
    else if (!current) reason = 'pulled';
    else if (!same(current.line, e.line)) reason = 'line moved';
    else if (current.excluded) reason = 'role excluded';
    else if (!current.qualifies) {
      if (e.min_odds != null && Number(current.odds) < Number(e.min_odds)) reason = 'price moved';
      else if (Number(current.odds) < Number(e.open_odds)) reason = 'price moved';
      else reason = 'edge below gate';
    } else if (e.result === 'pulled/moved') {
      reason = 'outside top 5';
    }
    return {
      current: isStarted ? null : current,
      reason,
      inactive: !!reason,
      started: !!isStarted
    };
  }

  function select(data, allowed) {
    const rules = (data && data.rules) || {};
    const maxPlayer = rules.maxPerPlayer != null ? rules.maxPerPlayer : 1;
    const maxGame = rules.maxPerGame != null ? rules.maxPerGame : 2;
    const top = rules.topK != null ? rules.topK : 5;
    const scored = [];
    for (const c of (data && data.candidates) || []) {
      const pool = Object.keys(c.books || {}).filter(b => allowed.includes(b) && c.books[b].qualifies).map(b => c.books[b]);
      if (!pool.length) continue;
      pool.sort((a, b) => b.rank_score - a.rank_score ||
        (b.book === 'bet365' ? 1 : 0) - (a.book === 'bet365' ? 1 : 0));
      scored.push({ c, o: pool[0] });
    }
    scored.sort((a, b) => b.o.rank_score - a.o.rank_score);
    const players = {}, games = {}, out = [];
    for (const x of scored) {
      const p = x.c.sport + '|' + x.c.norm_player, g = x.c.sport + '|' + x.c.matchup;
      if ((players[p] || 0) >= maxPlayer || (games[g] || 0) >= maxGame) continue;
      players[p] = (players[p] || 0) + 1;
      games[g] = (games[g] || 0) + 1;
      out.push({ cand: x.c, offer: x.o });
      if (out.length >= top) break;
    }
    return out;
  }

  global.SBBLive = { build, parseFeed, normName, classify, loggedReason, started, select, day };
})(typeof window !== 'undefined' ? window : globalThis);
