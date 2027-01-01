// My Bets: personal placed-bet ledger stored only in this browser (sbb_props_my_bets).
// Never writes to the box-side log. Grades bets at the user's own line from data/results.json.
(function (global) {
  'use strict';
  const KEY = 'sbb_props_my_bets';
  const LEGACY_KEY = 'sbb_props_placed';
  const CLEARED_AT = 'sbb_props_my_bets_cleared_at';

  function normName(n) {
    return global.SBBLive ? global.SBBLive.normName(n) : String(n || '').toLowerCase().trim();
  }
  function normSide(s) {
    const v = String(s || '').trim().toUpperCase();
    return v === 'O' ? 'OVER' : v === 'U' ? 'UNDER' : v;
  }
  function parseKey(key) {
    if (typeof key !== 'string') return null;
    const p = key.split('|');
    if (p.length < 5 || !/^\d{4}-\d{2}-\d{2}$/.test(p[0]) || !p[1] || !p[2] || !p[3] || !p[4]) return null;
    return { date: p[0], sport: p[1], player: p[2], norm_player: normName(p[2]), market: p[3], side: p[4], book: p[5] || '' };
  }
  // Stable across odds, price timestamps, refreshes, lines and sportsbook selection.
  // The line and odds actually taken remain stored on the placed record.
  function betId(b) {
    return [String(b.date || '').slice(0, 10), String(b.sport || '').toLowerCase(),
      normName(b.player || b.norm_player), String(b.market || '').toUpperCase(), normSide(b.side)].join('|');
  }
  function keyId(id) {
    const p = parseKey(id);
    return p ? betId(p) : String(id || '');
  }
  function canonical(raw, fallbackKey) {
    if (typeof raw === 'string') {
      const p = parseKey(raw);
      raw = p || { id: raw };
    }
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return raw;
    const p = parseKey(fallbackKey) || parseKey(raw.id) || parseKey(raw.betKey) || parseKey(raw.bet_id) || {};
    const b = Object.assign({}, raw);
    for (const f of ['date', 'sport', 'player', 'market', 'side']) {
      if ((b[f] == null || b[f] === '') && p[f] != null) b[f] = p[f];
    }
    if (!b.player && b.norm_player) b.player = b.norm_player;
    if (!b.date || !b.player || !b.market || !b.side) return b;
    b.sport = String(b.sport || '').toLowerCase();
    b.norm_player = b.norm_player || normName(b.player);
    b.market = String(b.market).toUpperCase();
    b.side = normSide(b.side);
    if (b.book == null || b.book === '') b.book = p.book || '';
    return b;
  }
  function isBet(b) { return !!b && typeof b === 'object' && !Array.isArray(b) && !!b.date && !!b.player && !!b.market && !!b.side; }
  function assignIds(list) {
    const used = new Set();
    return list.map(raw => {
      const b = canonical(raw);
      if (!isBet(b)) return b;
      const stable = betId(b);
      let id = stable;
      // Preserve separate wagers previously recorded at different sportsbooks or lines.
      if (used.has(id)) {
        const prefix = stable + '|' + String(b.book || '');
        id = prefix;
        let n = 2;
        while (used.has(id)) id = prefix + '|' + n++;
      }
      used.add(id);
      return Object.assign({}, b, { id });
    });
  }
  function decode(v) {
    if (Array.isArray(v)) return v.map(x => canonical(x));
    if (!v || typeof v !== 'object') return null;
    if (Array.isArray(v.bets)) return v.bets.map(x => canonical(x));
    const out = [];
    for (const [k, x] of Object.entries(v)) {
      if (!x) continue;
      if (typeof x === 'object') out.push(canonical(x, k));
      else if (parseKey(k)) out.push(canonical(parseKey(k)));
      else return null;
    }
    return out;
  }
  function readCurrent() {
    try {
      const raw = global.localStorage.getItem(KEY);
      if (raw == null || raw === '') return { list: [], ok: true, raw };
      const list = decode(JSON.parse(raw));
      return list ? { list, ok: true, raw } : { list: [], ok: false, raw };
    } catch (_) { return { list: [], ok: false }; }
  }
  function save(list) {
    try {
      if (!readCurrent().ok) return false;
      global.localStorage.setItem(KEY, JSON.stringify(assignIds(list)));
      return true;
    } catch (_) { return false; }
  }
  function load() {
    const current = readCurrent();
    if (!current.ok) return [];
    const list = assignIds(current.list);
    if (current.raw && current.list.length) {
      const next = JSON.stringify(list);
      if (next !== current.raw) {
        try { global.localStorage.setItem(KEY, next); } catch (_) {}
      }
    }
    return list;
  }

  function present(v) { return v !== null && v !== undefined && v !== '' && Number.isFinite(Number(v)); }
  function titleName(n) { return String(n || '').replace(/\b[a-z]/g, c => c.toUpperCase()); }

  // Import legacy checkbox marks only after the unified ledger has been saved successfully.
  function migrate(sources) {
    const current = readCurrent();
    if (!current.ok) return false;
    let list = assignIds(current.list);
    let changed = false;
    const details = new Map();
    for (const s of sources || []) {
      if (!isBet(s)) continue;
      const id = betId(s);
      if (!details.has(id)) details.set(id, []);
      details.get(id).push(s);
    }
    function lookup(b) {
      const arr = details.get(betId(b)) || [];
      return (b.book && arr.find(s => String(s.book || '').toLowerCase() === String(b.book).toLowerCase() && present(s.line) && present(s.odds))) ||
        arr.find(s => present(s.line) && present(s.odds)) || arr[0] || null;
    }
    function enrich(b) {
      const s = lookup(b);
      if (!s) return b;
      const out = Object.assign({}, b);
      for (const f of ['player', 'matchup', 'book', 'start_utc']) if (s[f] && (out.legacy_details_missing || !out[f])) {
        if (f !== 'book' || !out.book) out[f] = s[f];
      }
      for (const [f, sf] of [['line', 'line'], ['odds', 'odds'], ['shown_line', 'line'], ['shown_odds', 'odds']]) {
        if (!present(out[f]) && present(s[sf])) out[f] = Number(s[sf]);
      }
      out.norm_player = normName(out.player);
      if (present(out.line) && present(out.odds)) delete out.legacy_details_missing;
      return out;
    }
    list = list.map(b => {
      if (!isBet(b) || !b.legacy_details_missing) return b;
      const e = enrich(b);
      if (JSON.stringify(e) !== JSON.stringify(b)) changed = true;
      return e;
    });

    let legacy = null, legacyRaw = null;
    try {
      legacyRaw = global.localStorage.getItem(LEGACY_KEY);
      legacy = legacyRaw ? JSON.parse(legacyRaw) : null;
    } catch (_) { legacy = null; }

    const remaining = {};
    let remainingArray = [];
    const isArray = Array.isArray(legacy);
    const entries = isArray ? legacy.map((v, i) => [i, v]) :
      (legacy && typeof legacy === 'object' ? Object.entries(legacy) : []);
    let legacyChanged = false;
    for (const [k, v] of entries) {
      if (!v) { legacyChanged = true; continue; }
      let b = null;
      if (typeof v === 'object' && !Array.isArray(v)) b = canonical(v, isArray ? null : String(k));
      else if (isArray && typeof v === 'string') b = parseKey(v);
      else if (!isArray) b = parseKey(String(k));
      if (!isBet(b)) {
        if (isArray) remainingArray.push(v); else remaining[k] = v;
        continue;
      }
      legacyChanged = true;
      if (!list.some(x => isBet(x) && betId(x) === betId(b))) {
        const line = present(v.line) ? Number(v.line) : present(v.shown_line) ? Number(v.shown_line) : null;
        const odds = present(v.odds) ? Number(v.odds) : present(v.open_odds) ? Number(v.open_odds) : present(v.shown_odds) ? Number(v.shown_odds) : null;
        let rec = Object.assign({}, typeof v === 'object' ? v : {}, b, {
          player: (typeof v === 'object' && v.player) || titleName(b.player),
          norm_player: normName((typeof v === 'object' && v.player) || b.player),
          matchup: b.matchup || '',
          book: (typeof v === 'object' && v.book) || b.book || '',
          shown_line: present(v.shown_line) ? Number(v.shown_line) : line,
          shown_odds: present(v.shown_odds) ? Number(v.shown_odds) : odds,
          line, odds,
          stake_units: present(v.stake_units) ? Number(v.stake_units) : 1,
          unit_dollars: present(v.unit_dollars) ? Number(v.unit_dollars) : null,
          source: (typeof v === 'object' && v.source) || 'legacy',
          placed_at: (typeof v === 'object' && v.placed_at) || '',
          legacy_details_missing: true
        });
        // Enrichment should fill the display name even when the legacy key supplied a normalized name.
        if (typeof v === 'object' && v.player) {
          const originalPlayer = v.player;
          rec = enrich(rec);
          rec.player = originalPlayer;
        } else rec = enrich(rec);
        list.push(rec);
        changed = true;
      }
    }
    if (changed || (current.raw && JSON.stringify(list) !== current.raw && list.length)) {
      if (!save(list)) return false;
    }
    if (legacyChanged) {
      try {
        const rest = isArray ? remainingArray : remaining;
        if (Object.keys(rest).length) global.localStorage.setItem(LEGACY_KEY, JSON.stringify(rest));
        else global.localStorage.removeItem(LEGACY_KEY);
      } catch (_) {
        // If removal fails, retain compatibility by overwriting the legacy value.
        try { global.localStorage.setItem(LEGACY_KEY, JSON.stringify(isArray ? remainingArray : remaining)); } catch (__) {}
      }
    }
    return true;
  }

  function decimal(o) { o = Number(o); return o > 0 ? 1 + o / 100 : 1 + 100 / Math.abs(o); }
  function breakeven(o) { o = Number(o); return o > 0 ? 100 / (o + 100) : Math.abs(o) / (Math.abs(o) + 100); }

  function find(id, book) {
    const list = load();
    const stable = keyId(id);
    const matches = list.filter(b => isBet(b) && betId(b) === stable);
    if (!matches.length) return null;
    if (book != null) {
      const sameBook = matches.find(b => String(b.book || '').toLowerCase() === String(book).toLowerCase());
      if (sameBook) return sameBook;
    }
    return matches.find(b => b.id === id) || matches[0];
  }

  function place(info) {
    const list = load();
    const id = betId(info);
    const existing = list.find(b => isBet(b) && betId(b) === id);
    if (existing) return existing;
    const rec = {
      id,
      date: info.date, sport: String(info.sport || '').toLowerCase(), player: info.player,
      norm_player: info.norm_player || normName(info.player),
      matchup: info.matchup || '', market: String(info.market || '').toUpperCase(), side: normSide(info.side), book: info.book || '',
      shown_line: Number(info.shown_line), shown_odds: Number(info.shown_odds),
      line: Number(info.line != null ? info.line : info.shown_line),
      odds: Number(info.odds != null ? info.odds : info.shown_odds),
      stake_units: Number(info.stake_units != null ? info.stake_units : 1),
      unit_dollars: info.unit_dollars != null ? Number(info.unit_dollars) : null,
      source: info.source || 'top5',
      placed_at: new Date().toISOString()
    };
    if (info.start_utc) rec.start_utc = info.start_utc;
    list.push(rec);
    if (!save(list)) rec.saveFailed = true;
    return rec;
  }
  function update(id, patch) {
    const list = load();
    const i = list.findIndex(b => b && b.id === id);
    if (i < 0) return false;
    const next = Object.assign({}, list[i], patch);
    if (next.legacy_details_missing && present(next.line) && present(next.odds)) delete next.legacy_details_missing;
    list[i] = next;
    return save(list);
  }
  function remove(id) {
    return save(load().filter(b => !b || b.id !== id));
  }
  function clearAll() {
    try {
      // Remove legacy marks first so they cannot be migrated back after clearing.
      global.localStorage.removeItem(LEGACY_KEY);
      global.localStorage.setItem(KEY, JSON.stringify([]));
      global.localStorage.setItem(CLEARED_AT, new Date().toISOString());
      return true;
    } catch (_) { return false; }
  }

  function grade(b, results) {
    const k = [b.date, b.sport, b.norm_player || normName(b.player), b.market].join('|');
    const r = results && results[k];
    const stake = Number(b.stake_units) || 0;
    if (!present(b.line) || !present(b.odds)) return { result: 'pending', units: null, actual: r ? r.actual : null };
    if (!r) return { result: 'pending', units: null, actual: null };
    if (r.dnp || r.actual === 'DNP') return { result: 'void', units: 0, actual: 'DNP' };
    const a = Number(r.actual), line = Number(b.line);
    if (Math.abs(a - line) < 1e-9) return { result: 'push', units: 0, actual: a };
    const win = (b.side === 'OVER' && a > line) || (b.side === 'UNDER' && a < line);
    return win ? { result: 'W', units: stake * (decimal(b.odds) - 1), actual: a }
               : { result: 'L', units: -stake, actual: a };
  }

  function clv(b, historyPick) {
    if (!historyPick || !historyPick.close_odds) return null;
    const cl = Number(historyPick.close_line), co = Number(historyPick.close_odds);
    let v = (breakeven(co) - breakeven(b.odds)) * 100;
    const dl = b.side === 'OVER' ? (Number(b.line) - cl) : (cl - Number(b.line));
    v += dl * 4.0;
    return Math.round(v * 100) / 100;
  }

  // ---- import helpers ----
  function unzipStored(buf) {
    const dv = new DataView(buf);
    const files = {};
    let off = 0;
    const td = new TextDecoder();
    while (off + 30 <= buf.byteLength && dv.getUint32(off, true) === 0x04034b50) {
      const method = dv.getUint16(off + 8, true);
      const csize = dv.getUint32(off + 18, true);
      const nlen = dv.getUint16(off + 26, true);
      const xlen = dv.getUint16(off + 28, true);
      const name = td.decode(new Uint8Array(buf, off + 30, nlen));
      const start = off + 30 + nlen + xlen;
      files[name] = { method, data: buf.slice(start, start + csize) };
      off = start + csize;
    }
    return files;
  }
  async function inflate(entry) {
    if (!entry) return '';
    if (entry.method === 0) return new TextDecoder().decode(entry.data);
    const ds = new DecompressionStream('deflate-raw');
    const stream = new Blob([entry.data]).stream().pipeThrough(ds);
    return await new Response(stream).text();
  }
  function colIndex(ref) {
    const m = /^([A-Z]+)/.exec(ref || '');
    if (!m) return 0;
    let n = 0;
    for (const ch of m[1]) n = n * 26 + (ch.charCodeAt(0) - 64);
    return n - 1;
  }
  async function readXlsxRows(buf) {
    const files = unzipStored(buf);
    const shared = [];
    if (files['xl/sharedStrings.xml']) {
      const doc = new DOMParser().parseFromString(await inflate(files['xl/sharedStrings.xml']), 'application/xml');
      doc.querySelectorAll('si').forEach(si => shared.push(si.textContent));
    }
    const sheetName = Object.keys(files).filter(n => /^xl\/worksheets\/sheet\d+\.xml$/.test(n)).sort()[0];
    if (!sheetName) throw new Error('No worksheet found');
    const doc = new DOMParser().parseFromString(await inflate(files[sheetName]), 'application/xml');
    const rows = [];
    doc.querySelectorAll('sheetData > row').forEach(row => {
      const arr = [];
      row.querySelectorAll('c').forEach(c => {
        const t = c.getAttribute('t');
        let v;
        if (t === 'inlineStr') v = c.textContent;
        else {
          const ve = c.querySelector('v');
          v = ve ? ve.textContent : '';
          if (t === 's') v = shared[Number(v)] || '';
        }
        arr[colIndex(c.getAttribute('r'))] = v;
      });
      rows.push(arr);
    });
    return rows;
  }
  function rowsToBets(rows) {
    if (!rows.length) return [];
    const head = rows[0].map(h => String(h || '').trim().toLowerCase());
    const col = (...names) => head.findIndex(h => names.includes(h));
    const ix = {
      date: col('date'), sport: col('sport'), player: col('player'), market: col('market'),
      side: col('side'), book: col('book'), line: col('line', 'my line'), odds: col('odds', 'my odds'),
      stake: col('stake (units)', 'stake', 'stake units'), unit: col('unit value ($)', 'unit $'),
      matchup: col('matchup'), source: col('source'), shownLine: col('shown line'), shownOdds: col('shown odds'),
      placed: col('placed at', 'placed_at')
    };
    if (ix.date < 0 || ix.player < 0 || ix.market < 0 || ix.side < 0) throw new Error('File is missing Date, Player, Market, or Side columns');
    const out = [];
    for (const r of rows.slice(1)) {
      const g = i => (i >= 0 && r[i] != null ? String(r[i]).trim() : '');
      if (!g(ix.player)) continue;
      const b = {
        date: g(ix.date).slice(0, 10), sport: g(ix.sport).toLowerCase(), player: g(ix.player),
        market: g(ix.market).toUpperCase(), side: g(ix.side).toUpperCase(), book: g(ix.book),
        line: Number(g(ix.line)), odds: Number(g(ix.odds)),
        stake_units: Number(g(ix.stake)) || 1,
        unit_dollars: g(ix.unit) ? Number(g(ix.unit)) : null,
        matchup: g(ix.matchup), source: g(ix.source) || 'import',
        placed_at: g(ix.placed) || new Date().toISOString()
      };
      b.shown_line = g(ix.shownLine) ? Number(g(ix.shownLine)) : b.line;
      b.shown_odds = g(ix.shownOdds) ? Number(g(ix.shownOdds)) : b.odds;
      if (!/^\d{4}-\d{2}-\d{2}$/.test(b.date) || !Number.isFinite(b.line) || !Number.isFinite(b.odds) || !b.odds) continue;
      b.norm_player = normName(b.player);
      b.id = betId(b);
      out.push(b);
    }
    return out;
  }
  async function parseImport(file) {
    const name = (file.name || '').toLowerCase();
    if (name.endsWith('.json')) {
      const j = JSON.parse(await file.text());
      const arr = Array.isArray(j) ? j : (j.bets || []);
      return arr.map(b => {
        const x = canonical(b);
        x.norm_player = x.norm_player || normName(x.player);
        x.id = betId(x);
        x.line = Number(x.line); x.odds = Number(x.odds);
        x.stake_units = Number(x.stake_units) || 1;
        return x;
      }).filter(x => x.date && x.player && Number.isFinite(x.line) && Number.isFinite(x.odds));
    }
    return rowsToBets(await readXlsxRows(await file.arrayBuffer()));
  }
  function mergeImport(incoming) {
    const list = load();
    let added = 0, updated = 0;
    for (const incomingBet of incoming) {
      const b = canonical(incomingBet);
      const id = betId(b);
      const i = list.findIndex(x => isBet(x) && betId(x) === id &&
        String(x.book || '').toLowerCase() === String(b.book || '').toLowerCase());
      if (i >= 0) { list[i] = Object.assign({}, list[i], b, { id: list[i].id }); updated++; }
      else { list.push(Object.assign({}, b, { id })); added++; }
    }
    if (!save(list)) throw new Error('Could not save imported bets in this browser.');
    return { added, updated };
  }

  global.SBBMyBets = { KEY, LEGACY_KEY, load, save, betId, migrate, find, place, update, remove, clearAll, grade, clv, parseImport, mergeImport, normName };
})(typeof window !== 'undefined' ? window : globalThis);
