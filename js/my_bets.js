// My Bets: personal placed-bet ledger stored only in this browser (sbb_props_my_bets).
// Never writes to the box-side log. Grades bets at the user's own line from data/results.json.
(function (global) {
  'use strict';
  const KEY = 'sbb_props_my_bets';
  const CLEARED_AT = 'sbb_props_my_bets_cleared_at';

  function load() {
    try {
      const v = JSON.parse(global.localStorage.getItem(KEY) || '[]');
      return Array.isArray(v) ? v : [];
    } catch (_) { return []; }
  }
  function save(list) {
    try { global.localStorage.setItem(KEY, JSON.stringify(list)); return true; }
    catch (_) { return false; }
  }
  function normName(n) {
    return global.SBBLive ? global.SBBLive.normName(n) : String(n || '').toLowerCase().trim();
  }
  function betId(b) {
    return [b.date, b.sport, b.norm_player || normName(b.player), b.market, b.side, b.book || ''].join('|');
  }
  function decimal(o) { o = Number(o); return o > 0 ? 1 + o / 100 : 1 + 100 / Math.abs(o); }
  function breakeven(o) { o = Number(o); return o > 0 ? 100 / (o + 100) : Math.abs(o) / (Math.abs(o) + 100); }

  function find(id) { return load().find(b => b.id === id) || null; }

  function place(info) {
    const list = load();
    const id = betId(info);
    const i = list.findIndex(b => b.id === id);
    const rec = {
      id,
      date: info.date, sport: info.sport, player: info.player,
      norm_player: info.norm_player || normName(info.player),
      matchup: info.matchup || '', market: info.market, side: info.side, book: info.book || '',
      shown_line: Number(info.shown_line), shown_odds: Number(info.shown_odds),
      line: Number(info.line != null ? info.line : info.shown_line),
      odds: Number(info.odds != null ? info.odds : info.shown_odds),
      stake_units: Number(info.stake_units != null ? info.stake_units : 1),
      unit_dollars: info.unit_dollars != null ? Number(info.unit_dollars) : null,
      source: info.source || 'top5',
      placed_at: new Date().toISOString()
    };
    if (i >= 0) list[i] = Object.assign({}, list[i], rec, { placed_at: list[i].placed_at });
    else list.push(rec);
    save(list);
    return rec;
  }
  function update(id, patch) {
    const list = load();
    const i = list.findIndex(b => b.id === id);
    if (i < 0) return false;
    list[i] = Object.assign({}, list[i], patch);
    save(list);
    return true;
  }
  function remove(id) { save(load().filter(b => b.id !== id)); }
  function clearAll() {
    save([]);
    try { global.localStorage.setItem(CLEARED_AT, new Date().toISOString()); } catch (_) {}
  }

  function grade(b, results) {
    const k = [b.date, b.sport, b.norm_player || normName(b.player), b.market].join('|');
    const r = results && results[k];
    const stake = Number(b.stake_units) || 0;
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
        const x = Object.assign({}, b);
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
    for (const b of incoming) {
      const i = list.findIndex(x => x.id === b.id);
      if (i >= 0) { list[i] = Object.assign({}, list[i], b); updated++; }
      else { list.push(b); added++; }
    }
    save(list);
    return { added, updated };
  }

  global.SBBMyBets = { KEY, load, save, betId, find, place, update, remove, clearAll, grade, clv, parseImport, mergeImport, normName };
})(typeof window !== 'undefined' ? window : globalThis);
