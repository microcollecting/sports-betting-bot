// Top 5 Bets of the Day — Player Prop Dashboard Controller
// Single clean screen: NBA & NHL player props, bet365 default + multi-book switching,
// 1.5% flat bankroll staking, automated CLV & boxscore-graded Track Record, and .xlsx exports.

(function (global) {
  'use strict';

  const PRIMARY_BOOK = 'bet365';
  const UNIT_PCT = 0.01; // 1u = 1.0% of bankroll; tiered stakes are 1.0%, 1.5%, or 2.0%
  function stakePctFor(edgeProbPct, hasCatalyst) {
    let t = edgeProbPct < 6 ? 0 : (edgeProbPct < 9 ? 1 : 2);
    if (hasCatalyst) t = Math.min(2, t + 1);
    return [1.0, 1.5, 2.0][t];
  }
  function offerStakePct(offer) {
    return (offer && offer.stake_pct != null) ? Number(offer.stake_pct) : stakePctFor(Number(offer.edge_prob) || 0, !!(offer && offer.has_catalyst));
  }
  const MAX_PER_PLAYER = 1;
  const MAX_PER_GAME = 2;
  const TOP_K = 5;

  const LS_BANKROLL = 'sbb_bankroll';
  const LS_BOOKS = 'sbb_books';
  const LS_PLACED = 'sbb_props_placed';
  const LS_CLEARED = 'sbb_props_track_cleared';

  let propsData = null;
  let clvData = null;
  let allBooks = [PRIMARY_BOOK];

  // --- Storage helpers ---
  function lsGet(key, fallback) {
    try {
      const raw = global.localStorage.getItem(key);
      if (raw == null) return fallback;
      return JSON.parse(raw);
    } catch (_) {
      return fallback;
    }
  }
  function lsSet(key, val) {
    try { global.localStorage.setItem(key, JSON.stringify(val)); } catch (_) {}
  }

  // --- Formatting helpers ---
  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  function r2(x) { return Math.round((Number(x) || 0) * 100) / 100; }
  function money(n) {
    const v = Math.abs(Number(n) || 0);
    return '$' + v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  function signedMoney(n) {
    const v = Number(n) || 0;
    if (Math.abs(v) < 0.005) return '$0.00';
    return (v > 0 ? '+' : '-') + money(v);
  }
  function fmtOdds(o) {
    const n = Math.round(Number(o));
    if (!Number.isFinite(n)) return '—';
    return n > 0 ? ('+' + n) : String(n);
  }
  function fmtPct(p) {
    const n = Number(p);
    if (!Number.isFinite(n)) return '—';
    return n.toFixed(1) + '%';
  }
  function fmtSignedPct(p) {
    const n = Number(p);
    if (!Number.isFinite(n)) return '—';
    return (n > 0 ? '+' : '') + n.toFixed(1) + '%';
  }
  function fmtSigned2(x) {
    const n = Number(x);
    if (!Number.isFinite(n)) return '—';
    return (n > 0 ? '+' : '') + n.toFixed(2);
  }
  function todayEtIso() {
    try {
      const parts = new Intl.DateTimeFormat('en-CA', {
        timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit'
      }).formatToParts(new Date());
      const m = {};
      parts.forEach((p) => { m[p.type] = p.value; });
      return m.year + '-' + m.month + '-' + m.day;
    } catch (_) {
      return new Date().toISOString().slice(0, 10);
    }
  }
  function priceTime(o) {
    return (o && o.price_as_of_utc) || (propsData && propsData.generatedAtUtc) || '';
  }
  function fmtClockEt(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (!Number.isFinite(d.getTime())) return '';
    const clock = d.toLocaleTimeString('en-US', {
      timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit', hour12: true
    });
    const day = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit'
    }).formatToParts(d);
    const parts = {};
    day.forEach((x) => { parts[x.type] = x.value; });
    const ds = parts.year + '-' + parts.month + '-' + parts.day;
    if (ds !== todayEtIso()) {
      const label = d.toLocaleDateString('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric' });
      return label + ', ' + clock + ' ET';
    }
    return clock + ' ET';
  }
  function softLineDetail(o) {
    if (!o || !o.soft_line) return '';
    const books = (o.consensus_books || []).join(', ');
    return 'No-vig difference of ' + fmtPct(Math.abs(Number(o.soft_line_gap_pct))) +
      ' from other books' + (books ? (' (' + books + ')') : '') +
      '; other-book consensus ' + fmtPct(o.consensus_novig_prob) + '.';
  }
  function wlpStr(b) {
    if (!b) return '0-0-0';
    return (b.w || 0) + '-' + (b.l || 0) + (b.p ? ('-' + b.p) : '');
  }

  // --- Bankroll (shared sbb_bankroll, 1u = 1.5%) ---
  function getBankroll() {
    const raw = global.localStorage.getItem(LS_BANKROLL);
    if (raw == null || String(raw).trim() === '') return 0;
    const n = Number(raw);
    return (Number.isFinite(n) && n > 0) ? n : 0;
  }
  function setBankroll(val) {
    const n = Math.max(0, Number(val) || 0);
    try { global.localStorage.setItem(LS_BANKROLL, String(n)); } catch (_) {}
  }
  function unitDollars() {
    return r2(getBankroll() * UNIT_PCT);
  }

  // --- Sportsbooks (shared sbb_books, bet365 default) ---
  function isPrimaryBook(b) {
    return String(b || '').toLowerCase() === PRIMARY_BOOK.toLowerCase();
  }
  function getBooksMap() {
    const m = lsGet(LS_BOOKS, null);
    if (m && typeof m === 'object') return m;
    return { [PRIMARY_BOOK]: true };
  }
  function ensureBooks(books) {
    const m = getBooksMap();
    let changed = false;
    books.forEach((b) => {
      if (!(b in m)) {
        m[b] = isPrimaryBook(b);
        changed = true;
      }
    });
    if (!Object.values(m).some(Boolean)) {
      m[PRIMARY_BOOK] = true;
      changed = true;
    }
    if (changed) lsSet(LS_BOOKS, m);
  }
  function bookEnabled(b) {
    const m = getBooksMap();
    return (b in m) ? !!m[b] : isPrimaryBook(b);
  }
  function setBookEnabled(b, enabled) {
    const m = getBooksMap();
    m[b] = !!enabled;
    if (!Object.values(m).some(Boolean)) m[PRIMARY_BOOK] = true;
    lsSet(LS_BOOKS, m);
  }
  function setPrimaryOnlyBooks(books) {
    const m = {};
    books.forEach((b) => { m[b] = isPrimaryBook(b); });
    m[PRIMARY_BOOK] = true;
    lsSet(LS_BOOKS, m);
  }
  function setAllBooksEnabled(books) {
    const m = {};
    books.forEach((b) => { m[b] = true; });
    lsSet(LS_BOOKS, m);
  }
  function enabledBooksList(books) {
    const list = books.filter((b) => bookEnabled(b));
    return list.length ? list : [PRIMARY_BOOK];
  }
  function isPrimaryOnlyMode(books) {
    const en = enabledBooksList(books);
    return en.length === 1 && isPrimaryBook(en[0]);
  }
  function bookBasisLabel(books) {
    const en = enabledBooksList(books);
    if (en.length === 1 && isPrimaryBook(en[0])) return 'bet365 only';
    if (en.length === books.length) return 'Best across all ' + en.length + ' books';
    return en.join(', ');
  }

  // --- Permanent Clear History (sbb_props_track_cleared, no undo) ---
  function isTrackCleared() {
    try { return global.localStorage.getItem(LS_CLEARED) === '1'; } catch (_) { return false; }
  }
  function clearTrackPermanently() {
    try { global.localStorage.setItem(LS_CLEARED, '1'); } catch (_) {}
  }

  // --- Dynamic Top 5 Selection across Enabled Books ---
  function selectTop5ForBooks(data, allowedBooks) {
    const cands = (data && Array.isArray(data.candidates)) ? data.candidates : [];
    const allowedSet = new Set(allowedBooks);
    const scored = [];

    cands.forEach((c) => {
      const bmap = c.books || {};
      const pool = [];
      Object.keys(bmap).forEach((b) => {
        if (allowedSet.has(b) && bmap[b] && bmap[b].qualifies) {
          pool.push(bmap[b]);
        }
      });
      if (!pool.length) return;
      pool.sort((a, b) => {
        if (b.rank_score !== a.rank_score) return b.rank_score - a.rank_score;
        return (isPrimaryBook(b.book) ? 1 : 0) - (isPrimaryBook(a.book) ? 1 : 0);
      });
      scored.push({ score: pool[0].rank_score, cand: c, offer: pool[0] });
    });

    scored.sort((a, b) => b.score - a.score);

    const picked = [];
    const playerCnt = {};
    const gameCnt = {};
    for (let i = 0; i < scored.length; i++) {
      const { cand, offer } = scored[i];
      const pk = cand.sport + '|' + cand.norm_player;
      const gk = cand.sport + '|' + cand.matchup;
      const caps = (data && data.rules) || {};
      if ((playerCnt[pk] || 0) >= (caps.maxPerPlayer != null ? caps.maxPerPlayer : MAX_PER_PLAYER)) continue;
      if ((gameCnt[gk] || 0) >= (caps.maxPerGame != null ? caps.maxPerGame : MAX_PER_GAME)) continue;
      playerCnt[pk] = (playerCnt[pk] || 0) + 1;
      gameCnt[gk] = (gameCnt[gk] || 0) + 1;
      picked.push({
        rank: picked.length + 1,
        cand,
        offer,
        betKey: (cand.game_date_et || todayEtIso()) + '|' + cand.sport + '|' + cand.norm_player + '|' + cand.market + '|' + offer.side,
      });
      if (picked.length >= (caps.topK != null ? caps.topK : TOP_K)) break;
    }
    return picked;
  }

  let xlsxPromise = null;
  function ensureXlsx() {
    if (global.SBBXlsx) return Promise.resolve(true);
    if (!xlsxPromise) {
      xlsxPromise = new Promise(function (resolve) {
        const script = document.createElement('script');
        script.src = 'js/xlsx_export.js?v=20261231-ui-cleanup';
        script.async = true;
        script.onload = function () {
          if (global.SBBXlsx) resolve(true);
          else fail();
        };
        function fail() {
          script.remove();
          xlsxPromise = null;
          global.alert('Could not load the Excel exporter. Please try again.');
          resolve(false);
        }
        script.onerror = fail;
        document.head.appendChild(script);
      });
    }
    return xlsxPromise;
  }

  // --- Excel (.xlsx) Exports via SBBXlsx ---
  async function exportTop5Xlsx(picks) {
    if (!(await ensureXlsx())) return;
    if (!global.SBBXlsx || !global.SBBXlsx.downloadXlsx) return;
    const uVal = unitDollars();
    const dt = (propsData && propsData.dateEt) || todayEtIso();

    const cols = [
      ['Rank', 7, 'int'],
      ['Sport', 8, 'text'],
      ['Player', 22, 'text'],
      ['Matchup', 14, 'text'],
      ['Time (ET)', 13, 'text'],
      ['Pick', 18, 'text'],
      ['Book', 13, 'text'],
      ['Odds', 9, 'int'],
      ['Bet Only At Or Better', 18, 'int'],
      ['Price As Of (ET)', 23, 'text'],
      ['Soft Line', 28, 'text'],
      ['Break-Even %', 13, 'pct'],
      ['Model Proj', 12, 'dec2'],
      ['Model Win %', 13, 'pct'],
      ['Prob Edge %', 13, 'spct'],
      ['EV %', 11, 'spct'],
      ['Catalyst', 11, 'text'],
      ['Catalyst Detail', 34, 'text'],
      ['Stake (% BR)', 12, 'dec2'],
      ['Stake ($)', 12, 'usd'],
    ];

    const rows = picks.map((p) => {
      const c = p.cand;
      const o = p.offer;
      const hasCat = !!o.has_catalyst;
      return [
        p.rank,
        c.sport.toUpperCase(),
        c.player,
        c.matchup,
        c.start_et || '',
        o.side + ' ' + o.line + ' ' + c.market,
        o.book,
        o.odds,
        o.min_odds != null ? o.min_odds : '',
        fmtClockEt(priceTime(o)),
        o.soft_line ? 'Soft line, may move fast' : '',
        o.breakeven / 100,
        c.model_proj,
        o.model_prob / 100,
        o.edge_prob / 100,
        o.ev_pct / 100,
        hasCat ? 'YES' : 'NO',
        hasCat ? (c.catalyst_text || '') : '',
        offerStakePct(o),
        r2(offerStakePct(o) * uVal),
      ];
    });

    const cmpCols = [
      ['Rank', 7, 'int'],
      ['Sport', 8, 'text'],
      ['Player', 22, 'text'],
      ['Market', 10, 'text'],
      ['Book', 13, 'text'],
      ['Side & Line', 14, 'text'],
      ['Odds', 9, 'int'],
      ['Bet Only At Or Better', 18, 'int'],
      ['Price As Of (ET)', 23, 'text'],
      ['Soft Line', 28, 'text'],
      ['Prob Edge %', 13, 'spct'],
      ['EV %', 11, 'spct'],
      ['Qualifies', 11, 'text'],
    ];
    const cmpRows = [];
    picks.forEach((p) => {
      const c = p.cand;
      Object.values(c.books || {}).sort((a, b) => b.ev_pct - a.ev_pct).forEach((b) => {
        cmpRows.push([
          p.rank, c.sport.toUpperCase(), c.player, c.market, b.book,
          b.side + ' ' + b.line, b.odds,
          b.min_odds != null ? b.min_odds : '',
          fmtClockEt(priceTime(b)),
          b.soft_line ? 'Soft line, may move fast' : '',
          b.edge_prob / 100, b.ev_pct / 100,
          b.qualifies ? 'YES' : 'NO',
        ]);
      });
    });

    global.SBBXlsx.downloadXlsx('Top5_Props_' + dt + '.xlsx', [
      { name: 'Top 5 Picks', columns: cols, rows: rows },
      { name: 'Compare Books', columns: cmpCols, rows: cmpRows },
    ]);
  }

  function bucketSheet(obj, uVal, keyHeader) {
    const cols = [
      [keyHeader, 18, 'text'],
      ['Bets', 9, 'int'],
      ['Record', 12, 'text'],
      ['Risked (u)', 12, 'dec2'],
      ['Net (u)', 12, 'dec2'],
      ['Profit ($)', 14, 'susd'],
      ['ROI %', 11, 'spct'],
    ];
    const rows = Object.keys(obj || {}).map((k) => {
      const b = obj[k];
      return [
        k, b.bets || 0, wlpStr(b), b.risked || 0, b.net || 0,
        r2((b.net || 0) * uVal),
        b.roi == null ? null : (b.roi / 100),
      ];
    });
    return { cols, rows };
  }

  async function exportTrackXlsx(tr) {
    if (!(await ensureXlsx())) return;
    if (!global.SBBXlsx || !global.SBBXlsx.downloadXlsx) return;
    const uVal = unitDollars();
    const o = tr.overall || { bets: 0, w: 0, l: 0, p: 0, risked: 0, net: 0, roi: null };
    const clv = tr.clv || { captured: 0, avgClvProbPp: null, beatClosePct: null };

    const summaryCols = [
      ['Metric', 28, 'text'],
      ['Value', 20, 'text'],
    ];
    const summaryRows = [
      ['Graded Bets', String(o.bets || 0)],
      ['Record (W-L-P)', wlpStr(o)],
      ['Pending Bets', String(tr.pending || 0)],
      ['Units Risked', (o.risked || 0).toFixed(2) + 'u'],
      ['Net Units', fmtSigned2(o.net || 0) + 'u'],
      ['Profit ($ at ' + money(uVal) + '/u)', signedMoney((o.net || 0) * uVal)],
      ['ROI %', o.roi == null ? '—' : fmtSignedPct(o.roi)],
      ['CLV Lines Captured', String(clv.captured || 0)],
      ['Avg CLV (Prob pp)', clv.avgClvProbPp == null ? '—' : (fmtSigned2(clv.avgClvProbPp) + ' pp')],
      ['Beat Closing Line %', clv.beatClosePct == null ? '—' : fmtPct(clv.beatClosePct)],
    ];

    const bySport = bucketSheet(tr.by_sport, uVal, 'Sport');
    const byMarket = bucketSheet(tr.by_market, uVal, 'Market');
    const byDate = bucketSheet(tr.by_date, uVal, 'Date');

    const logCols = [
      ['Date', 12, 'text'],
      ['Sport', 8, 'text'],
      ['Player', 22, 'text'],
      ['Matchup', 14, 'text'],
      ['Pick', 18, 'text'],
      ['Book', 12, 'text'],
      ['Open Odds', 11, 'int'],
      ['Close Odds', 11, 'text'],
      ['CLV (pp)', 11, 'text'],
      ['Model Proj', 11, 'dec2'],
      ['Actual', 10, 'text'],
      ['Result', 9, 'text'],
      ['Net Units', 11, 'dec2'],
    ];
    const logRows = (tr.bets || []).map((b) => [
      b.date || '', (b.sport || '').toUpperCase(), b.player || '', b.matchup || '',
      (b.side || '') + ' ' + (b.line || '') + ' ' + (b.market || ''),
      b.book || '', Number(b.open_odds) || 0,
      b.close_odds ? fmtOdds(b.close_odds) : '—',
      b.clv_prob_pp ? (fmtSigned2(b.clv_prob_pp) + ' pp') : '—',
      Number(b.model_proj) || 0,
      b.actual || '—',
      b.result || 'PENDING',
      b.net_units ? Number(b.net_units) : 0,
    ]);

    global.SBBXlsx.downloadXlsx('Props_Track_Record_CLV_' + todayEtIso() + '.xlsx', [
      { name: 'Summary', columns: summaryCols, rows: summaryRows },
      { name: 'By Sport', columns: bySport.cols, rows: bySport.rows },
      { name: 'By Market', columns: byMarket.cols, rows: byMarket.rows },
      { name: 'By Date', columns: byDate.cols, rows: byDate.rows },
      { name: 'Prop Bet & CLV Log', columns: logCols, rows: logRows },
    ]);
  }

  function signClass(n) {
    if (n == null || n === '' || !Number.isFinite(Number(n))) return '';
    return Number(n) > 0 ? 'pos' : (Number(n) < 0 ? 'neg' : '');
  }

  // --- Render Helpers ---
  function getVisibleTrack() {
    if (isTrackCleared() || !clvData) {
      return {
        totalLogged: 0, pending: 0,
        clv: { captured: 0, avgClvProbPp: null, beatCloseCount: 0, beatClosePct: null },
        overall: { bets: 0, w: 0, l: 0, p: 0, risked: 0, net: 0, roi: null, avg_clv: null },
        by_sport: {}, by_market: {}, by_date: {}, by_catalyst: {}, bets: [],
      };
    }
    return clvData;
  }

  function renderBucketTable(title, obj, uVal) {
    const keys = Object.keys(obj || {});
    if (!keys.length) {
      return '<div class="tr-box"><h3>' + esc(title) + '</h3><div class="tr-empty">No graded bets yet.</div></div>';
    }
    const rowsHtml = keys.map((k) => {
      const b = obj[k];
      const cls = b.net > 0 ? 'pos' : (b.net < 0 ? 'neg' : '');
      return '<tr>' +
        '<td><strong>' + esc(k) + '</strong></td>' +
        '<td>' + esc(wlpStr(b)) + '</td>' +
        '<td>' + (b.risked || 0).toFixed(1) + 'u</td>' +
        '<td class="' + cls + '">' + fmtSigned2(b.net || 0) + 'u</td>' +
        '<td class="' + cls + '">' + (hasBankroll() ? signedMoney((b.net || 0) * uVal) : fmtUnits(b.net || 0)) + '</td>' +
        '<td class="' + cls + '">' + (b.roi == null ? '—' : fmtSignedPct(b.roi)) + '</td>' +
      '</tr>';
    }).join('');
    return '<div class="tr-box"><h3>' + esc(title) + '</h3>' +
      '<div class="table-scroll"><table class="cmp-table breakdown-table"><thead><tr><th>Group</th><th>W-L</th><th>Risk</th><th>Net</th><th>Profit</th><th>ROI</th></tr></thead>' +
      '<tbody>' + rowsHtml + '</tbody></table></div></div>';
  }

  function renderPickCard(p, uVal) {
    const c = p.cand;
    const o = p.offer;
    const placed = !!MB.find(placedId(c.game_date_et || (propsData && propsData.dateEt) || todayEtIso(), c.sport, c.norm_player, c.market, o.side, o.book));
    const spEmoji = c.sport === 'nba' ? '🏀' : '🏒';
    const spLabel = c.sport.toUpperCase();
    const hasCat = !!o.has_catalyst;

    let ctxLine = '';
    if (c.sport === 'nba' && c.extra) {
      ctxLine = 'Proj ' + c.extra.pred_min + ' min (avg ' + c.extra.s_min + 'm)';
      if (c.extra.vac_min > 0) ctxLine += ' · ' + c.extra.vac_min + 'm vacated';
    } else if (c.sport === 'nhl' && c.extra) {
      ctxLine = 'TOI ' + c.extra.s_toi + 'm (L5 ' + c.extra.l5_toi + 'm)';
      if (c.extra.icf60 > 0) ctxLine += ' · iCF/60 ' + c.extra.icf60;
    }

    const bookRows = Object.values(c.books || {}).sort((a, b) => b.ev_pct - a.ev_pct);
    const bestBook = bookRows.length ? bookRows[0].book : '';
    const cmpHtml = bookRows.length
      ? '<details class="cmp-details"><summary>Compare Books (' + bookRows.length + ' posted · Active: ' + esc(o.book) + ')</summary>' +
          '<div class="table-scroll"><table class="cmp-table comparison-table"><thead><tr><th>Book</th><th>Pick</th><th>Odds</th><th>BE%</th><th>Win Prob</th><th>Edge</th><th>EV%</th><th>Gate</th></tr></thead><tbody>' +
          bookRows.map((b) => {
            const cls = [isPrimaryBook(b.book) ? 'primary-row' : '', b.book === bestBook ? 'best-row' : ''].filter(Boolean).join(' ');
            return '<tr class="' + cls + '">' +
              '<td>' + esc(b.book) + (isPrimaryBook(b.book) ? ' ★' : '') + '</td>' +
              '<td><strong>' + esc(b.side + ' ' + b.line + ' ' + c.market) + '</strong></td>' +
              '<td>' + fmtOdds(b.odds) + '</td>' +
              '<td>' + fmtPct(b.breakeven) + '</td>' +
              '<td>' + fmtPct(b.model_prob) + '</td>' +
              '<td class="' + signClass(b.edge_prob) + '">' + fmtSignedPct(b.edge_prob) + '</td>' +
              '<td class="' + signClass(b.ev_pct) + '">' + fmtSignedPct(b.ev_pct) + '</td>' +
              '<td>' + (b.qualifies ? '<span class="pos">PASS</span>' : '<span class="muted">NO</span>') + '</td>' +
            '</tr>';
          }).join('') +
          '</tbody></table></div></details>'
      : '';

    return '<div class="card ' + (hasCat ? 't-max' : 't-strong') + (placed ? ' placed' : '') + '">' +
      '<div class="card-head">' +
        '<div class="card-title-row">' +
          '<span class="rank-pill">#' + p.rank + '</span>' +
          '<span class="sport-badge ' + c.sport + '">' + spEmoji + ' ' + spLabel + '</span>' +
          '<span class="matchup">' + esc(c.player) + '</span>' +
          '<span class="time-tag">' + esc(c.team) + ' vs ' + esc(c.opp) + ' · ' + esc(c.start_et || '') + '</span>' +
          '<span class="flag">' + esc(c.market) + '</span>' +
          (hasCat ? '<span class="catalyst-pill">🔥 Catalyst (1.25×)</span>' : '') +
          (o.soft_line ? '<span class="soft-line-pill" title="' + esc(softLineDetail(o)) + '">Soft line, may move fast</span>' : '') +
        '</div>' +
        placedControls({ date: c.game_date_et || (propsData && propsData.dateEt) || todayEtIso(), start_utc: c.start_utc, sport: c.sport, player: c.player, norm: c.norm_player, matchup: c.matchup,
          market: c.market, side: o.side, book: o.book, line: o.line, odds: o.odds, stake: offerStakePct(o), source: 'top5' }) +
      '</div>' +
      '<div class="pick-row">' +
        '<div class="pick-cell">' +
          '<div class="lbl">Pick (' + esc(o.book) + (isPrimaryBook(o.book) ? ' ★' : '') + ')</div>' +
          '<div class="val">' + esc(o.side + ' ' + o.line + ' ' + c.market) + '</div>' +
          '<div class="subv">Odds: <strong>' + fmtOdds(o.odds) + '</strong> · BE ' + fmtPct(o.breakeven) + '</div>' +
        '</div>' +
        '<div class="pick-cell">' +
          '<div class="lbl">Model Projection</div>' +
          '<div class="val">' + Number(c.model_proj).toFixed(2) + ' ' + esc(c.market) + '</div>' +
          '<div class="subv">' + esc(ctxLine) + '</div>' +
        '</div>' +
        '<div class="pick-cell">' +
          '<div class="lbl">Prob Edge &amp; Calibrated Win %</div>' +
          '<div class="val pos">' + fmtSignedPct(o.edge_prob) + '</div>' +
          '<div class="subv">Calibrated win prob: ' + fmtPct(o.model_prob) + (o.market_novig_prob != null ? (' · Mkt no-vig ' + fmtPct(o.market_novig_prob)) : '') + ' · Gate ≥' + fmtPct(o.req_edge_pct || c.req_edge_pct) + '</div>' +
        '</div>' +
        '<div class="pick-cell">' +
          '<div class="lbl">Expected Value &amp; Stake</div>' +
          '<div class="val pos">' + fmtSignedPct(o.ev_pct) + ' EV</div>' +
          '<div class="subv">' + stakeText(offerStakePct(o), uVal) + '</div>' +
        '</div>' +
      '</div>' +
      '<div class="price-guard">' +
        (o.min_odds != null ? '<strong>Bet only at ' + esc(fmtOdds(o.min_odds)) + ' or better</strong>' : '<strong>Minimum price unavailable</strong>') +
        '<span class="price-time" title="' + esc(o.price_time_source === 'feed' ? 'Last update reported by the odds feed' : 'Time the odds were fetched') + '">Price as of ' + esc(fmtClockEt(priceTime(o)) || 'unknown time') + '</span>' +
      '</div>' +
      (o.soft_line ? '<div class="catalyst-bar"><strong>Soft line, may move fast:</strong> ' + esc(softLineDetail(o)) + '</div>' : '') +
      (hasCat && c.catalyst_text ? '<div class="catalyst-bar">🔥 <strong>Catalyst:</strong> ' + esc(c.catalyst_text) + '</div>' : '') +
      (o.verify ? '<div class="catalyst-bar">⚠️ <strong>Verify before betting:</strong> ' + esc(o.review_note || 'post-calibration edge above 12%') + '</div>' : '') +
      cmpHtml +
    '</div>';
  }

  function updateGlobalControls() {
    const brInput = document.getElementById('globalBankroll');
    const unitEl = document.getElementById('globalUnitValue');
    if (brInput && document.activeElement !== brInput) brInput.value = hasBankroll() ? getBankroll() : '';
    if (unitEl) unitEl.textContent = hasBankroll() ? money(unitDollars()) : 'set bankroll';

    const listEl = document.getElementById('globalBooksList');
    const srcEl = document.getElementById('globalBooksSource');
    const primaryBtn = document.getElementById('globalBooksPrimaryBtn');
    const allBtn = document.getElementById('globalBooksAllBtn');

    if (listEl) {
      listEl.innerHTML = allBooks.map((b) => {
        const en = bookEnabled(b);
        const prim = isPrimaryBook(b);
        return '<label class="bk-chip' + (en ? '' : ' off') + (prim ? ' primary' : '') + '">' +
          '<input type="checkbox" data-global-book="' + esc(b) + '"' + (en ? ' checked' : '') + '> ' +
          esc(b) + (prim ? ' ★' : '') +
        '</label>';
      }).join('');
      listEl.querySelectorAll('[data-global-book]').forEach((cb) => {
        cb.addEventListener('change', () => {
          setBookEnabled(cb.getAttribute('data-global-book'), cb.checked);
          renderAll();
        });
      });
    }
    const isPrimOnly = isPrimaryOnlyMode(allBooks);
    const isAll = enabledBooksList(allBooks).length === allBooks.length;
    if (primaryBtn) primaryBtn.classList.toggle('active-mode', isPrimOnly);
    if (allBtn) allBtn.classList.toggle('active-mode', isAll && !isPrimOnly);
    if (srcEl) srcEl.textContent = 'Active pricing: ' + bookBasisLabel(allBooks);
  }

  function detailKey(d) {
    const card = d.closest ? d.closest('.card') : null;
    const title = card ? card.querySelector('.card-title-row .matchup') : null;
    const sum = d.querySelector('summary');
    return (title ? title.textContent : '') + '|' + (sum ? sum.textContent.split(' (')[0] : '');
  }

  const NUMERIC_HEADERS = new Set([
    'W-L', 'Risk', 'Net', 'Profit', 'ROI', 'Open', 'Close', 'CLV', 'Actual',
    'Odds', 'BE%', 'Win Prob', 'Edge', 'EV%', 'Logged Odds', 'My Line / Odds',
    'Stake', 'P/L'
  ]);

  function updateTableHints() {
    document.querySelectorAll('#mainView .table-scroll').forEach(function (wrap) {
      const hint = wrap.previousElementSibling;
      if (hint && hint.classList.contains('scroll-hint')) {
        const scrollable = wrap.scrollWidth > wrap.clientWidth + 1;
        hint.classList.toggle('is-scrollable', scrollable);
        if (scrollable) wrap.tabIndex = 0;
        else wrap.removeAttribute('tabindex');
      }
    });
  }

  function renderAll() {
    const main = document.getElementById('mainView');
    const previous = main ? Array.from(main.querySelectorAll('.table-scroll')).map(function (w) {
      return w.scrollLeft;
    }) : [];
    renderView();
    if (!main) return;
    main.querySelectorAll('table.cmp-table').forEach(function (table) {
      const headers = Array.from(table.querySelectorAll('thead th'));
      headers.forEach(function (th, i) {
        const name = th.textContent.trim();
        const cls = NUMERIC_HEADERS.has(name) ? 'num' : ((name === 'Result' || name === 'Gate') ? 'center' : '');
        if (!cls) return;
        table.querySelectorAll('tr').forEach(function (row) {
          const cell = row.cells[i];
          if (cell && cell.colSpan === 1) cell.classList.add(cls);
        });
      });
    });
    main.querySelectorAll('.table-scroll').forEach(function (wrap, i) {
      const hint = document.createElement('div');
      hint.className = 'scroll-hint';
      hint.textContent = 'Swipe or scroll horizontally to see all columns.';
      wrap.parentNode.insertBefore(hint, wrap);
      wrap.setAttribute('role', 'region');
      const section = wrap.closest('.tr-box, details, .panel');
      const heading = section && (section.matches('details') ? section.querySelector('summary') : section.querySelector('h3, h2'));
      wrap.setAttribute('aria-label', heading ? heading.textContent.trim() : 'Table');
      if (previous[i]) wrap.scrollLeft = previous[i];
    });
    updateTableHints();
  }

  let tableResizeFrame = 0;
  global.addEventListener('resize', function () {
    if (tableResizeFrame) return;
    tableResizeFrame = global.requestAnimationFrame(function () {
      tableResizeFrame = 0;
      updateTableHints();
    });
  });
  document.addEventListener('toggle', function (e) {
    if (e.target && e.target.matches && e.target.matches('details')) updateTableHints();
  }, true);

  function renderView() {
    migratePlacedBets();
    updateGlobalControls();
    const main = document.getElementById('mainView');
    if (!main) return;

    const uVal = unitDollars();
    const enabledBooks = enabledBooksList(allBooks);
    const picks = selectTop5ForBooks(propsData, enabledBooks);
    shownTop5(picks);
    renderLiveBar();
    const tr = getVisibleTrack();
    const o = tr.overall || { bets: 0, w: 0, l: 0, p: 0, risked: 0, net: 0, roi: null };
    const clv = tr.clv || { captured: 0, avgClvProbPp: null, beatClosePct: null };

    const catCount = picks.filter((p) => p.offer.has_catalyst).length;
    const avgEdge = picks.length ? (picks.reduce((s, p) => s + p.offer.edge_prob, 0) / picks.length) : 0;
    const avgEv = picks.length ? (picks.reduce((s, p) => s + p.offer.ev_pct, 0) / picks.length) : 0;
    const placedCount = picks.filter((p) => MB.find(placedId(p.cand.game_date_et || (propsData && propsData.dateEt) || todayEtIso(), p.cand.sport, p.cand.norm_player, p.cand.market, p.offer.side, p.offer.book))).length;
    const updatedStr = propsData ? fmtClockEt(propsData.generatedAtUtc) : '';
    const dateEt = (propsData && propsData.dateEt) || todayEtIso();

    const headerMeta = document.getElementById('headerMeta');
    if (headerMeta) {
      headerMeta.textContent = 'Slate: ' + dateEt + (updatedStr ? (' · Model updated ' + updatedStr) : '');
    }

    let noticesHtml = '';
    if (propsData && propsData._error) {
      noticesHtml += '<div class="warn-banner">Could not load today\'s props JSON (' + esc(propsData._error) + '). Run <code>python3 sync_data.py --push</code> on the box to refresh.</div>';
    }
    if (liveState.status === 'fallback') {
      noticesHtml += '<div class="warn-banner" role="status"><strong>Live prices unavailable, showing ' + esc(updatedStr || 'unavailable') + ' snapshot</strong></div>';
    }
    if (liveState.status === 'live' && propsData.dateEt !== todayEtIso()) {
      noticesHtml += '<div class="warn-banner">The date has changed. Refresh prices to load today’s bets.</div>';
    }
    if (liveState.status === 'live' && propsData.staleModelFallback) {
      noticesHtml += '<div class="info-banner">Live today’s slate (' + esc(propsData.dateEt) + ') priced in-browser from player baselines while waiting for today’s first scheduled server refresh (last server model: ' + esc(propsData.modelDateEt || updatedStr) + '). Injury catalysts will attach once the server refreshes.</div>';
    } else if (liveState.status === 'live' && propsData.generatedAtUtc &&
        (Date.now() - new Date(propsData.generatedAtUtc).getTime()) > 90 * 60000) {
      noticesHtml += '<div class="info-banner">Prices are live, but the model was last updated ' + esc(updatedStr) + '. Injuries and roles may have changed since then.</div>';
    }
    if (liveState.status !== 'live' && propsData && !propsData._error && propsData.generatedAtUtc) {
      const ageMin = (Date.now() - new Date(propsData.generatedAtUtc).getTime()) / 60000;
      if (ageMin > 90 || (propsData.dateEt && propsData.dateEt !== todayEtIso())) {
        noticesHtml += '<div class="warn-banner"><strong>These prices may be stale.</strong> Last refresh was ' + esc(updatedStr) + '. Check the current odds at the sportsbook before betting.</div>';
      }
    }
    if (picks.length > 0 && picks.length < 3) {
      noticesHtml += '<div class="info-banner">Only <strong>' + picks.length + '</strong> bet' + (picks.length === 1 ? '' : 's') + ' cleared the strict qualification gate today at ' + esc(bookBasisLabel(allBooks)) + ' (target is 3–5; never padded with weak picks).</div>';
    }
    if (propsData && propsData.feedStatus && !propsData.feedStatus.nhlBet365Posted && isPrimaryOnlyMode(allBooks)) {
      noticesHtml += '<div class="info-banner">ℹ️ Action Network does not carry bet365 NHL player props (only DraftKings, FanDuel, Caesars, and BetMGM). Toggle <strong>Compare all books</strong> above to include NHL props from those books.</div>';
    }

    const cardsHtml = picks.length
      ? '<div class="cards">' + picks.map((p) => renderPickCard(p, uVal)).join('') + '</div>'
      : '<div class="empty-state">' +
          '<strong>No Qualifying Bets Today</strong><br>' +
          'Zero NBA or NHL player props cleared the strict gate (≥5% prob edge, ≥4% with confirmed catalyst, ≥6% for NBA AST / NHL PTS, max juice -125) on ' + esc(bookBasisLabel(allBooks)) + '. ' +
          'Standing pat protects bankroll — never forcing plays.' +
        '</div>';

    const netCls = (o.net || 0) > 0 ? 'pos' : ((o.net || 0) < 0 ? 'neg' : '');
    const clvCls = (clv.avgClvProbPp || 0) > 0 ? 'pos' : ((clv.avgClvProbPp || 0) < 0 ? 'neg' : '');

    const recentLogHtml = (tr.bets && tr.bets.length)
      ? '<div class="tr-box log-box"><h3>Recent Logged Prop Bets &amp; CLV (' + tr.bets.length + ')</h3>' +
          '<div class="table-scroll"><table class="cmp-table recent-table"><thead><tr>' +
            '<th>Date</th><th>Sport</th><th>Player</th><th>Pick</th><th>Book</th>' +
            '<th>Open</th><th>Close</th><th>CLV</th><th>Actual</th><th>Result</th><th>Net</th>' +
          '</tr></thead><tbody>' +
          tr.bets.slice(0, 50).map((b) => {
            const rCls = b.result === 'W' ? 'pos' : (b.result === 'L' ? 'neg' : '');
            const cCls = Number(b.clv_prob_pp) > 0 ? 'pos' : (Number(b.clv_prob_pp) < 0 ? 'neg' : '');
            return '<tr>' +
              '<td>' + esc(b.date) + '</td>' +
              '<td><span class="sport-badge ' + esc(b.sport) + '" style="padding:2px 6px;font-size:.7rem">' + esc((b.sport || '').toUpperCase()) + '</span></td>' +
              '<td><strong>' + esc(b.player) + '</strong> <span class="muted">(' + esc(b.matchup) + ')</span></td>' +
              '<td>' + esc(b.side + ' ' + b.line + ' ' + b.market) + (b.catalyst === '1' ? ' 🔥' : '') + '</td>' +
              '<td>' + esc(b.book) + '</td>' +
              '<td>' + fmtOdds(b.open_odds) + '</td>' +
              '<td>' + (b.close_odds ? fmtOdds(b.close_odds) : '<span class="muted">—</span>') + '</td>' +
              '<td class="' + cCls + '">' + (b.clv_prob_pp ? (fmtSigned2(b.clv_prob_pp) + ' pp') : '<span class="muted">—</span>') + '</td>' +
              '<td>' + (b.actual ? esc(b.actual) : '<span class="muted">—</span>') + '</td>' +
              '<td class="' + rCls + '"><strong>' + esc(b.result || 'PENDING') + '</strong></td>' +
              '<td class="' + rCls + '">' + (b.net_units ? (fmtSigned2(b.net_units) + 'u') : '—') + '</td>' +
            '</tr>';
          }).join('') +
          '</tbody></table></div></div>'
      : '<div class="tr-empty" style="margin-top:12px">No prop bets logged yet. Surfacing today\'s Top 5 automatically logs each pick for CLV tracking and boxscore grading.</div>';

    const pulled = (tr.pulledBets || []);
    const pulledHtml = pulled.length
      ? '<details class="cmp-details" style="margin-top:14px"><summary>Pulled/moved picks (' + (tr.pulled || pulled.length) + ') · still counted in the track record</summary>' +
          '<div class="table-scroll"><table class="cmp-table pulled-table"><thead><tr><th>Date</th><th>Player</th><th>Pick</th><th>Book</th><th>Logged Odds</th><th>Result</th><th>Reason</th></tr></thead><tbody>' +
          pulled.slice(0, 50).map((b) => '<tr><td>' + esc(b.date) + '</td><td>' + esc(b.player) + '</td><td>' +
            esc(b.side + ' ' + b.line + ' ' + b.market) + '</td><td>' + esc(b.book) + '</td><td>' + esc(fmtOdds(b.open_odds)) +
            '</td><td>pulled/moved</td><td>' + esc(b.pulled_reason || '') + '</td></tr>').join('') +
          '</tbody></table></div></details>'
      : '';

    if (viewDate && viewDate !== todayEtIso()) {
      main.innerHTML = renderPastDay(viewDate);
      bindDayNav(main);
      bindPlacedControls(main);
      bindMyBets(main);
      return;
    }
    const retainedPlacedHtml = renderRetainedPlaced(picks);
    const earlierHtml = renderEarlier(picks, enabledBooks);
    // Preserve expanded comparisons across automatic price updates.
    const detailKeys = [];
    main.querySelectorAll('details').forEach((d, i) => {
      if (d.open) detailKeys.push(detailKey(d));
    });
    main.innerHTML =
      renderDayNav() +
      '<section class="panel">' +
        '<div class="topbar">' +
          '<div>' +
            '<h1>⭐ Top 5 Bets of the Day <span class="rule-pill nba">' + esc(dateEt) + '</span></h1>' +
            '<p class="meta-line">Strict edge filter: ≥5% prob edge (≥4% with confirmed injury/starter/PP1 catalyst; ≥6% NBA AST &amp; NHL PTS) · Max juice -125 · ≤1/player, ≤2/game · Probabilities calibrated on walk-forward results and shrunk toward the market no-vig price · Tiered stakes (1–2% cap): <6%→1.0%, 6–9%→1.5%, ≥9%→2.0% (+1 tier w/ catalyst, max 2.0%).</p>' +
          '</div>' +
          '<div class="actions" style="margin-top:0">' +
            '<button type="button" class="primary" id="exportTop5Btn"' + (!picks.length ? ' disabled' : '') + '>Export Top 5 (.xlsx)</button>' +
            '<button type="button" id="clearPlacedBtn">Clear Placed</button>' +
          '</div>' +
        '</div>' +
        '<div class="summary">' +
          '<div class="stat"><div class="lbl">Qualifying Bets</div><div class="val">' + picks.length + ' / 5</div><div class="sub">' + placedCount + ' marked placed' +
          (MB.load().filter(b => b && b.date === todayEtIso() && !picks.some(p => pickIdentity(p) === MB.betId(b))).length
            ? ' · ' + MB.load().filter(b => b && b.date === todayEtIso() && !picks.some(p => pickIdentity(p) === MB.betId(b))).length + ' more placed but no longer in Top 5' : '') +
          '</div></div>' +
          '<div class="stat"><div class="lbl">Catalyst-Backed</div><div class="val">' + catCount + '</div><div class="sub">Injury / starter / PP1</div></div>' +
          '<div class="stat"><div class="lbl">Total Risk</div><div class="val">' + picks.reduce((s, p) => s + offerStakePct(p.offer), 0).toFixed(1) + '% BR</div><div class="sub">' + (hasBankroll() ? money(picks.reduce((s, p) => s + offerStakePct(p.offer) * uVal, 0)) : picks.reduce((s, p) => s + offerStakePct(p.offer), 0).toFixed(1)) + (hasBankroll() ? ' total stake' : 'u total · set bankroll for $') + '</div></div>' +
          '<div class="stat"><div class="lbl">Avg Edge / EV</div><div class="val ' + (picks.length ? signClass(avgEdge) : '') + '">' + (picks.length ? fmtSignedPct(avgEdge) : '—') + '</div><div class="sub">' + (picks.length ? (fmtSignedPct(avgEv) + ' avg EV') : 'No plays') + '</div></div>' +
          '<div class="stat"><div class="lbl">Historical CLV</div><div class="val ' + clvCls + '">' + (clv.avgClvProbPp == null ? '—' : (fmtSigned2(clv.avgClvProbPp) + ' pp')) + '</div><div class="sub">' + (clv.captured ? (clv.beatClosePct + '% beat close (' + clv.captured + ')') : 'Awaiting first close') + '</div></div>' +
        '</div>' +
        noticesHtml +
        cardsHtml +
        retainedPlacedHtml +
        earlierHtml +
        '<p class="footnote">Ohio regulatory note: NCAAB player props are excluded (banned in Ohio since March 2024; not offered on bet365 Ohio). Focus is NBA &amp; NHL player props.</p>' +
      '</section>' +

      '<section class="panel" style="margin-top:18px">' +
        '<div class="topbar">' +
          '<div>' +
            '<h2>📊 Props Track Record &amp; CLV</h2>' +
            '<p class="meta-line">Auto-graded from final ESPN NBA &amp; NHL boxscores. Profit reflects your current bankroll (1u = 1.0%' + (hasBankroll() ? ' = ' + money(uVal) : '') + '; tiered stakes 1.0%–2.0%). Clearing history is permanent and cannot be undone.</p>' +
          '</div>' +
          '<div class="actions" style="margin-top:0">' +
            '<button type="button" class="primary" id="exportTrackBtn">Export Track Record &amp; CLV (.xlsx)</button>' +
            '<button type="button" class="danger" id="clearTrackBtn">Clear Props History</button>' +
          '</div>' +
        '</div>' +
        '<div class="summary">' +
          '<div class="stat"><div class="lbl">Record (W-L-P)</div><div class="val">' + esc(wlpStr(o)) + '</div><div class="sub">' + (o.bets || 0) + ' graded · ' + (tr.pending || 0) + ' pending</div></div>' +
          '<div class="stat"><div class="lbl">Net Units</div><div class="val ' + netCls + '">' + fmtSigned2(o.net || 0) + 'u</div><div class="sub">' + (o.risked || 0).toFixed(1) + 'u risked</div></div>' +
          '<div class="stat"><div class="lbl">Net Profit ($)</div><div class="val ' + netCls + '">' + (hasBankroll() ? signedMoney((o.net || 0) * uVal) : fmtUnits(o.net || 0)) + '</div><div class="sub">' + (hasBankroll() ? 'at ' + money(uVal) + ' / unit' : 'set bankroll for $') + '</div></div>' +
          '<div class="stat"><div class="lbl">ROI %</div><div class="val ' + netCls + '">' + (o.roi == null ? '—' : fmtSignedPct(o.roi)) + '</div><div class="sub">tiered 1–2% stakes</div></div>' +
          '<div class="stat"><div class="lbl">Avg CLV</div><div class="val ' + clvCls + '">' + (clv.avgClvProbPp == null ? '—' : (fmtSigned2(clv.avgClvProbPp) + ' pp')) + '</div><div class="sub">' + (clv.captured ? (clv.beatCloseCount + '/' + clv.captured + ' beat close') : 'No closes captured yet') + '</div></div>' +
        '</div>' +
        '<div class="tr-grid">' +
          renderBucketTable('By Sport', tr.by_sport, uVal) +
          renderBucketTable('By Market', tr.by_market, uVal) +
          renderBucketTable('Catalyst vs Standard', tr.by_catalyst, uVal) +
          renderBucketTable('By Date', tr.by_date, uVal) +
        '</div>' +
        recentLogHtml + pulledHtml +
      '</section>' +
      renderMyBets();

    main.querySelectorAll('details').forEach((d) => {
      if (detailKeys.includes(detailKey(d))) d.open = true;
    });

    bindDayNav(main);
    bindPlacedControls(main);
    bindMyBets(main);

    // Bind events
    const expTop5 = document.getElementById('exportTop5Btn');
    if (expTop5) expTop5.addEventListener('click', () => exportTop5Xlsx(picks));

    const clrPlaced = document.getElementById('clearPlacedBtn');
    if (clrPlaced) clrPlaced.addEventListener('click', clearAllPlacedWithConfirm);

    const expTrack = document.getElementById('exportTrackBtn');
    if (expTrack) expTrack.addEventListener('click', () => exportTrackXlsx(tr));

    const clrTrack = document.getElementById('clearTrackBtn');
    if (clrTrack) {
      clrTrack.addEventListener('click', () => {
        if (global.confirm('Permanently clear your Props Track Record and CLV history on this browser? This cannot be undone and there is no restore option.')) {
          clearTrackPermanently();
          renderAll();
        }
      });
    }
  }


  const LS_SEEN = 'sbb_props_seen_today';
  let snapshotData = null;
  let liveModelCache = null;
  let liveState = { status: 'loading', fetchedAt: null, result: null, error: '' };
  let loadPromise = null;
  let lastAttempt = 0;

  function historyGroup(e) {
    return [e.date, e.sport, e.norm_player || global.SBBLive.normName(e.player), e.market, e.side, e.book].join('|');
  }

  function readSeen() {
    const v = lsGet(LS_SEEN, null);
    return v && v.date === todayEtIso() && Array.isArray(v.items) ? v.items : [];
  }

  function mergedHistory() {
    const today = todayEtIso();
    const published = snapshotData && snapshotData.dateEt === today ? (snapshotData.todayHistory || []) : [];
    const seen = readSeen();
    const all = published.filter(e => e.date === today).concat(seen.filter(e => e.date === today));
    all.sort((a, b) => Date.parse(a.first_shown_utc || 0) - Date.parse(b.first_shown_utc || 0));
    const groups = new Map();
    for (const e of all) {
      const k = historyGroup(e);
      if (!groups.has(k)) {
        groups.set(k, { first: e, latest: e, published: !e.localOnly ? e : null });
      } else {
        const g = groups.get(k);
        g.latest = e;
        if (!e.localOnly) g.published = e;
      }
    }
    return Array.from(groups.values()).map(g => {
      const latest = g.latest;
      const pub = g.published;
      return {
        ...latest,
        line: g.first.line,
        open_odds: g.first.open_odds,
        first_shown_utc: g.first.first_shown_utc,
        snapshot_current: pub ? pub.snapshot_current : null,
        snapshot_started: pub ? pub.snapshot_started : false,
        snapshotUnknown: !pub
      };
    });
  }

  function shownTop5(picks) {
    // Record recommendations seen in this browser so they remain available between hourly refreshes.
    if (!propsData || propsData._error || liveState.status !== 'live') return;
    const today = todayEtIso();
    if (propsData.dateEt !== today) return;
    const seen = readSeen();
    const published = (snapshotData && snapshotData.todayHistory) || [];
    const merged = mergedHistory();
    let changed = false;
    for (const p of picks) {
      const c = p.cand, o = p.offer;
      const e = {
        bet_id: today + '|' + c.sport + '|' + c.norm_player + '|' + c.market + '|' + o.side,
        date: today, sport: c.sport, player: c.player, norm_player: c.norm_player,
        matchup: c.matchup, start_utc: c.start_utc, market: c.market, side: o.side,
        book: o.book, line: o.line, open_odds: o.odds, min_odds: o.min_odds,
        first_shown_utc: liveState.fetchedAt || new Date().toISOString(),
        result: '', pulled_reason: '', localOnly: true
      };
      const k = historyGroup(e);
      const existing = merged.find(x => historyGroup(x) === k);
      if (!existing) {
        seen.push(e);
        changed = true;
      }
    }
    if (changed) {
      try { lsSet(LS_SEEN, { date: today, items: seen }); } catch (_) {}
    }
  }

  function renderEarlier(picks, enabledBooks) {
    if (!global.SBBLive || !snapshotData || snapshotData.dateEt !== todayEtIso()) return '';
    const live = liveState.status === 'live' && liveState.result;
    const rows = [];
    const savedPlaced = MB.load();
    for (const e of mergedHistory()) {
      // Placed picks outside Top 5 are shown in their own section, independent of history.
      if (savedPlaced.some(b => b && b.player && MB.betId(b) === MB.betId(e))) continue;
      // Earlier picks stay visible regardless of the book filter.
      const inTop = picks.some(p =>
        p.cand.sport === e.sport && p.cand.norm_player === e.norm_player &&
        p.cand.market === e.market && p.offer.side === e.side && p.offer.book === e.book);
      if (inTop) continue;

      let info;
      if (live) {
        info = liveState.result.evaluateEarlier(e);
      } else {
        const isStarted = !!e.snapshot_started || global.SBBLive.started(e.start_utc, '', new Date());
        info = global.SBBLive.classify(e, e.snapshot_current, isStarted);
      }
      let reason = info.reason;
      if (!reason && live) {
        const still = liveState.result.candidates.some(c =>
          c.sport === e.sport && c.norm_player === e.norm_player && c.market === e.market &&
          c.books[e.book] && c.books[e.book].side === e.side && c.books[e.book].qualifies);
        reason = still ? 'outside top 5' : 'edge below gate';
      }
      if (!reason) reason = e.result === 'pulled/moved' ? global.SBBLive.loggedReason(e) : 'outside top 5';

      const cur = info.current;
      let currentText;
      if (!live && e.snapshotUnknown) currentText = 'unavailable';
      else if (cur) currentText = esc(e.side + ' ' + cur.line + ' ' + e.market + ' · ' + e.book + ' ') + '<strong>' + esc(fmtOdds(cur.odds)) + '</strong>';
      else currentText = 'no longer posted';

      const edgeText = cur && cur.edge_prob != null
        ? esc(fmtSignedPct(cur.edge_prob)) + (cur.req_edge_pct != null ? ' <span class="earlier-small">(gate ≥' + esc(fmtPct(cur.req_edge_pct)) + ')</span>' : '')
        : '—';
      rows.push('<article class="earlier-card">' +
        '<div class="earlier-head"><span class="earlier-tag">EARLIER</span>' +
          '<strong class="earlier-time">First shown ' + esc(fmtClockEt(e.first_shown_utc)) + '</strong>' +
          '<span class="earlier-reason">' + esc(reason) + '</span></div>' +
        '<div class="earlier-player"><strong>' + esc(e.player) + '</strong> <span>' + esc(e.sport.toUpperCase()) + ' · ' + esc(e.matchup) + '</span></div>' +
        '<div class="earlier-notbet">Not a bet now</div>' +
        placedControls({ date: e.date, sport: e.sport, player: e.player, norm: e.norm_player || MB.normName(e.player), matchup: e.matchup,
          start_utc: e.start_utc, market: e.market, side: e.side, book: e.book, line: (cur && cur.line != null && reason !== 'pulled') ? cur.line : e.line,
          odds: (cur && cur.odds != null && reason !== 'pulled') ? cur.odds : e.open_odds, stake: 1, source: 'earlier' }) +
        '<div class="earlier-grid">' +
          '<div><div class="earlier-label">Original</div><div class="earlier-original">' + esc(e.side + ' ' + e.line + ' ' + e.market + ' · ' + e.book + ' ') + '<s>' + esc(fmtOdds(e.open_odds)) + '</s></div></div>' +
          '<div><div class="earlier-label">' + (live ? 'Current live' : 'At last snapshot') + '</div><div>' + currentText + '</div></div>' +
          '<div><div class="earlier-label">' + (live ? 'Current edge' : 'Snapshot edge') + '</div><div>' + edgeText + '</div></div>' +
        '</div>' +
      '</article>');
    }
    if (!rows.length) return '';
    return '<section class="earlier-section" aria-label="Earlier picks — no longer a bet">' +
      '<h2>Earlier picks — no longer a bet</h2>' +
      '<p class="earlier-intro">Shown only for reference (' + rows.length + '). These are not included in the current Top 5.</p>' +
      '<div class="earlier-list">' + rows.join('') + '</div></section>';
  }

  function renderLiveBar() {
    const label = document.getElementById('livePriceStatus');
    const btn = document.getElementById('refreshPricesBtn');
    if (btn) {
      btn.disabled = !!loadPromise;
      btn.textContent = loadPromise ? 'Refreshing…' : 'Refresh prices';
    }
    if (!label) return;
    if (liveState.status === 'live' && liveState.fetchedAt) {
      const t = new Date(liveState.fetchedAt).toLocaleTimeString('en-US', {
        timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit', second: '2-digit', hour12: true
      });
      label.textContent = 'Live prices as of ' + t + ' ET';
      label.className = 'live-price-status is-live';
    } else if (liveState.status === 'fallback') {
      label.textContent = 'Live prices unavailable, showing ' +
        (fmtClockEt(snapshotData && snapshotData.generatedAtUtc) || 'unavailable') + ' snapshot';
      label.className = 'live-price-status is-fallback';
    } else {
      label.textContent = 'Fetching live prices…';
      label.className = 'live-price-status';
    }
    const modelLabel = document.getElementById('liveModelTime');
    if (modelLabel) {
      modelLabel.textContent = snapshotData && snapshotData.generatedAtUtc
        ? 'Model updated ' + fmtClockEt(snapshotData.generatedAtUtc) + ' · Prices refresh every 2 min while this page is open'
        : '';
    }
  }

  async function getJson(url, local) {
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timer = controller ? global.setTimeout(() => controller.abort(), 15000) : null;
    try {
      const opts = controller ? { signal: controller.signal } : {};
      if (local) opts.cache = 'no-cache';
      else opts.credentials = 'omit';
      // External reads are simple CORS GETs; do not add custom request headers.
      const r = await fetch(url, opts);
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return await r.json();
    } finally {
      if (timer != null) global.clearTimeout(timer);
    }
  }

  function loadData() {
    if (loadPromise) return loadPromise;
    lastAttempt = Date.now();
    loadPromise = (async () => {
      try {
        // Start both live requests alongside the model download to shorten mobile load time.
        const defaultUrls = {
          nba: 'https://api.actionnetwork.com/web/v2/leagues/4/projections/available?bookIds=1971,2031,2028,2029,1665,2400&limit=5000',
          nhl: 'https://api.actionnetwork.com/web/v2/leagues/3/projections/available?bookIds=1971,2031,2028,2029,1665,2400&limit=5000'
        };
        if (liveModelCache && liveModelCache.feed) {
          for (const s of Object.keys(liveModelCache.feed.leagues)) {
            defaultUrls[s] = liveModelCache.feed.url.replace('{league}', String(liveModelCache.feed.leagues[s]));
          }
        }
        const initial = {};
        for (const s of Object.keys(defaultUrls)) {
          initial[s] = { url: defaultUrls[s], promise: getJson(defaultUrls[s], false).then(
            data => ({ data, at: new Date().toISOString() }),
            error => ({ error })) };
        }

        let [pRes, cRes] = await Promise.all([
          getJson('data/top5_props.json', true).catch(err => ({
            _error: String(err.message || err), picks: [], candidates: [], booksAvailable: [PRIMARY_BOOK]
          })),
          getJson('data/clv_summary.json', true).catch(() => null)
        ]);
        if (pRes._error && snapshotData && !snapshotData._error) pRes = snapshotData;
        snapshotData = pRes;
        if (cRes || !clvData) clvData = cRes;

        try {
          if (pRes._error) throw new Error(pRes._error);
          if (!global.SBBLive || !pRes.liveModelFile) throw new Error('Browser pricing model is unavailable');
          let model = liveModelCache;
          if (!model || model.generatedAtUtc !== pRes.generatedAtUtc) {
            model = await getJson(pRes.liveModelFile + '?v=' + encodeURIComponent(pRes.generatedAtUtc), true);
            if (model && model.encoding === 'gzip-base64') {
              if (typeof DecompressionStream === 'undefined') throw new Error('Browser cannot decompress the pricing model');
              const bin = atob(model.data);
              const bytes = new Uint8Array(bin.length);
              for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
              const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'));
              model = await new Response(stream).json();
            }
          }
          if (!model || model.generatedAtUtc !== pRes.generatedAtUtc) {
            throw new Error('Model and snapshot versions do not match');
          }
          liveModelCache = model;
          const raw = {};
          await Promise.all(Object.keys(model.feed.leagues).map(async s => {
            const url = model.feed.url.replace('{league}', String(model.feed.leagues[s]));
            let result;
            if (initial[s] && initial[s].url === url) result = await initial[s].promise;
            else result = { data: await getJson(url, false), at: new Date().toISOString() };
            if (result.error) throw result.error;
            raw[s] = result.data;
          }));
          const at = new Date().toISOString();
          const result = global.SBBLive.build(model, raw, at, new Date());
          liveState = { status: 'live', fetchedAt: at, result, error: '' };
          propsData = {
            ...pRes,
            dateEt: result.staleModelFallback ? result.dateEt : pRes.dateEt,
            staleModelFallback: !!result.staleModelFallback,
            modelDateEt: result.modelDateEt || pRes.dateEt,
            candidates: result.candidates,
            picks: [],
            booksAvailable: Array.from(new Set([PRIMARY_BOOK, ...result.booksAvailable])).sort(),
            feedStatus: { ...(pRes.feedStatus || {}), ...result.feedStatus },
            rules: { ...(pRes.rules || {}), maxPerPlayer: model.rules.maxPerPlayer,
              maxPerGame: model.rules.maxPerGame, topK: model.rules.topK }
          };
        } catch (err) {
          liveState = { status: 'fallback', fetchedAt: null, result: null, error: String(err && err.message || err) };
          propsData = pRes;
          console.warn('Live prices unavailable:', err);
        }

        const bookSet = new Set([PRIMARY_BOOK]);
        (propsData.booksAvailable || []).forEach(b => bookSet.add(b));
        (propsData.candidates || []).forEach(c => Object.keys(c.books || {}).forEach(b => bookSet.add(b)));
        allBooks = Array.from(bookSet).sort((a, b) => {
          if (isPrimaryBook(a)) return -1;
          if (isPrimaryBook(b)) return 1;
          return a.localeCompare(b);
        });
        ensureBooks(allBooks);
      } finally {
        loadPromise = null;
        renderLiveBar();
      }
    })();
    renderLiveBar();
    return loadPromise;
  }


  // ===================== My Bets, placed picks, day navigation =====================
  const MB = global.SBBMyBets;
  let resultsData = null;
  let picksHistory = null;
  let viewDate = null; // null = today
  let editingBetId = null;
  let myBetsMsg = '';

  function hasBankroll() {
    try {
      const raw = global.localStorage.getItem(LS_BANKROLL);
      if (raw == null || String(raw).trim() === '') return false;
      const n = Number(raw);
      return Number.isFinite(n) && n > 0;
    } catch (_) { return false; }
  }
  function unitDollarValue() { return hasBankroll() ? r2(getBankroll() * UNIT_PCT) : null; }
  function stakeText(units, uVal) {
    const u = Number(units) || 0;
    if (!hasBankroll()) return '<strong>' + u.toFixed(1) + 'u</strong> <span class="muted">· <a href="#globalBankroll" class="set-bankroll">set bankroll</a> for $</span>';
    return '<strong>' + u.toFixed(1) + 'u</strong> = <strong>' + money(u * uVal) + '</strong>';
  }
  function fmtUnits(u) { return (u > 0 ? '+' : '') + (Number(u) || 0).toFixed(2) + 'u'; }
  function moneyPL(units) {
    const ud = unitDollarValue();
    if (ud == null) return '';
    return ' <span class="muted">(' + signedMoney(units * ud) + ')</span>';
  }

  let myBetsDataPromise = null;
  function loadMyBetsData() {
    if (myBetsDataPromise) return myBetsDataPromise;
    myBetsDataPromise = (async function () {
      try {
        const [res, hist] = await Promise.all([
          getJson('data/results.json', true).catch(() => null),
          getJson('data/picks_history.json', true).catch(() => null)
        ]);
        if (res) resultsData = res.results || {};
        if (hist) picksHistory = hist;
      } finally {
        myBetsDataPromise = null;
      }
    })();
    return myBetsDataPromise;
  }
  function historyPickFor(b) {
    if (!picksHistory || !picksHistory.days || !picksHistory.days[b.date]) return null;
    const n = b.norm_player || MB.normName(b.player);
    return (picksHistory.days[b.date].picks || []).find(p =>
      p.sport === b.sport && (p.norm_player || MB.normName(p.player)) === n && p.market === b.market && p.side === b.side) || null;
  }

  function clearAllPlacedWithConfirm() {
    if (global.confirm('Permanently clear all placed bets and all of My Bets on this browser, across all days? This cannot be undone and there is no restore option.')) {
      if (MB.clearAll()) myBetsMsg = 'Placed bets and My Bets cleared.';
      else myBetsMsg = 'Could not clear placed bets in this browser.';
      editingBetId = null;
      renderAll();
    }
  }

  function migratePlacedBets() {
    const legacy = lsGet(LS_PLACED, {});
    const hasLegacy = legacy && typeof legacy === 'object' && Object.keys(legacy).length > 0;
    const pending = MB.load().some(b => b && b.legacy_details_missing);
    if (!hasLegacy && !pending) return;

    const sources = [];
    const addHistory = e => {
      if (!e || !e.player) return;
      sources.push({
        date: e.date, sport: e.sport, player: e.player, norm_player: e.norm_player || MB.normName(e.player),
        market: e.market, side: e.side, book: e.book || '', matchup: e.matchup || '',
        start_utc: e.start_utc || '', line: e.line, odds: e.open_odds != null ? e.open_odds : e.odds
      });
    };
    // First-shown records are the best available reconstruction of a legacy boolean mark.
    if (picksHistory && picksHistory.days) {
      Object.values(picksHistory.days).forEach(d => ((d && d.picks) || []).forEach(addHistory));
    }
    ((snapshotData && snapshotData.todayHistory) || []).forEach(addHistory);
    const seen = lsGet(LS_SEEN, null);
    if (seen && Array.isArray(seen.items)) seen.items.forEach(addHistory);
    for (const data of [snapshotData, propsData]) {
      if (!data) continue;
      for (const c of (data.candidates || []).concat(data.picks || [])) {
        const offers = Object.values(c.books || {});
        if (c.active_offer) offers.unshift(c.active_offer);
        offers.sort((a, b) =>
          (Number(!!b.qualifies) - Number(!!a.qualifies)) ||
          (Number(isPrimaryBook(b.book)) - Number(isPrimaryBook(a.book))));
        for (const o of offers) {
          sources.push({
            date: c.game_date_et || data.dateEt, sport: c.sport, player: c.player,
            norm_player: c.norm_player || MB.normName(c.player), market: c.market,
            side: o.side, book: o.book, matchup: c.matchup || '', start_utc: c.start_utc || '',
            line: o.line, odds: o.odds
          });
        }
      }
    }
    MB.migrate(sources);
  }

  function betIdentity(b) { return MB.betId(b); }
  function pickIdentity(p) {
    const c = p.cand, o = p.offer;
    return MB.betId({ date: c.game_date_et || (propsData && propsData.dateEt) || todayEtIso(),
      sport: c.sport, player: c.player, norm_player: c.norm_player, market: c.market, side: o.side });
  }

  function placedBetStatus(b) {
    const today = todayEtIso();
    const hp = historyPickFor(b);
    const h = b.date === today ? mergedHistory().find(e => MB.betId({
      date: e.date, sport: e.sport, player: e.player, norm_player: e.norm_player, market: e.market, side: e.side
    }) === betIdentity(b)) : null;
    const data = propsData || snapshotData || {};
    const c = (data.candidates || []).find(x =>
      (x.game_date_et || data.dateEt) === b.date &&
      String(x.sport || '').toLowerCase() === String(b.sport || '').toLowerCase() &&
      MB.normName(x.player) === MB.normName(b.player) && x.market === b.market);
    const allOffers = c ? Object.values(c.books || {}) : [];
    const sameSide = allOffers.filter(o => o.side === b.side);
    let current = sameSide.find(o => o.book === b.book) || sameSide[0] || null;
    const start = b.start_utc || (h && h.start_utc) || (hp && hp.start_utc) || (c && c.start_utc) || '';
    const e = {
      date: b.date, sport: b.sport, player: b.player, norm_player: b.norm_player || MB.normName(b.player),
      matchup: b.matchup || '', market: b.market, side: b.side, book: b.book || 'bet365',
      line: b.shown_line != null ? b.shown_line : b.line,
      open_odds: b.shown_odds != null ? b.shown_odds : b.odds,
      start_utc: start, result: ''
    };
    let info = null;
    if (b.date === today && global.SBBLive) {
      if (liveState.status === 'live' && liveState.result && liveState.result.evaluateEarlier) {
        info = liveState.result.evaluateEarlier(e);
      } else if (current) {
        info = global.SBBLive.classify(e, current, global.SBBLive.started(start, '', new Date()));
      } else if (h) {
        info = global.SBBLive.classify(Object.assign({}, e, { result: h.result, pulled_reason: h.pulled_reason }),
          h.snapshot_current, !!h.snapshot_started || global.SBBLive.started(start, '', new Date()));
      }
    }
    if (info && info.current) current = info.current;
    let reason;
    if (b.date !== today) reason = 'previous day';
    else if (info && info.reason) reason = info.reason;
    else if (global.SBBLive && global.SBBLive.started(start, '', new Date())) reason = 'game started';
    else if (current && b.shown_line != null && Number(current.line) !== Number(b.shown_line)) reason = 'line moved';
    else if (!current) reason = 'pulled';
    else reason = 'no longer in the displayed Top 5';
    return { reason, current: info && info.started ? null : current };
  }

  function renderRetainedPlaced(picks, pastDate) {
    const all = MB.load().filter(b => b && b.date && b.player);
    const visible = new Set(picks.map(pickIdentity));
    const today = pastDate || todayEtIso();
    const retained = all.filter(b => {
      if (visible.has(betIdentity(b))) return false;
      if (b.date === today) return true;
      if (pastDate) return false;
      // Keep unresolved bets visible after the daily slate rolls over.
      return b.date < today && MB.grade(b, resultsData || {}).result === 'pending';
    }).sort((a, b) => String(b.date).localeCompare(String(a.date)));

    const summary = all.length
      ? '<p class="meta-line placed-summary"><a href="#myBets" data-my-bets-link>View all ' + all.length +
        (all.length === 1 ? ' placed bet' : ' placed bets') + ' in My Bets</a></p>'
      : '';
    if (!retained.length) return summary;
    const cards = retained.map(b => {
      const st = placedBetStatus(b);
      const line = b.line == null ? '—' : b.line;
      const cur = st.current;
      return '<article class="card placed retained-placed">' +
        '<div class="earlier-head"><span class="earlier-tag">PLACED</span>' +
          '<strong class="earlier-reason">' + esc(st.reason) + '</strong>' +
          '<span class="muted">' + esc(b.date) + '</span></div>' +
        '<div class="earlier-player"><strong>' + esc(b.player) + '</strong> <span>' +
          esc(String(b.sport || '').toUpperCase()) + (b.matchup ? ' · ' + esc(b.matchup) : '') + '</span></div>' +
        '<div class="retained-placed-detail">Your placed bet: ' + esc(b.side + ' ' + line + ' ' + b.market) +
          ' · ' + (b.odds == null ? '—' : esc(fmtOdds(b.odds))) + ' · ' + esc(b.book || 'book not recorded') +
          '. It remains recorded at your placed line and odds.</div>' +
        (b.date === todayEtIso() ? '<div class="muted mb-small">Current: ' +
          (cur ? esc(b.side + ' ' + cur.line + ' ' + b.market + ' · ' + fmtOdds(cur.odds) + (cur.book ? ' · ' + cur.book : '')) : 'no longer posted or game started') +
          '</div>' : '') +
        placedControls({ date: b.date, sport: b.sport, player: b.player, norm: b.norm_player || MB.normName(b.player),
          matchup: b.matchup, market: b.market, side: b.side, book: b.book,
          line: b.line, odds: b.odds, stake: b.stake_units, source: b.source || 'top5',
          start_utc: b.start_utc, storedId: b.id }) +
      '</article>';
    }).join('');
    return '<section class="earlier-section retained-placed-section" aria-label="Placed bets no longer in Top 5">' +
      '<h2>Placed bets — no longer in Top 5</h2>' +
      '<p class="earlier-intro">These bets are still marked Placed. Pulling or moving a pick does not cancel a bet you already placed.</p>' +
      '<div class="earlier-list">' + cards + '</div>' + summary + '</section>';
  }

  function placedId(date, sport, norm, market, side, book) {
    return MB.betId({ date, sport, player: norm, norm_player: norm, market, side });
  }

  function placedControls(info) {
    const key = MB.betId({ date: info.date, sport: info.sport, player: info.player || info.norm,
      norm_player: info.norm, market: info.market, side: info.side });
    const b = info.storedId
      ? (MB.load().find(x => x && x.id === info.storedId) || null)
      : MB.find(key, info.book || '');
    const id = b ? b.id : key;
    const attrs = ' data-mb-id="' + esc(id) + '" data-date="' + esc(info.date) + '" data-sport="' + esc(info.sport) +
      '" data-player="' + esc(info.player) + '" data-norm="' + esc(info.norm) + '" data-matchup="' + esc(info.matchup || '') +
      '" data-market="' + esc(info.market) + '" data-side="' + esc(info.side) + '" data-book="' + esc(info.book || '') +
      '" data-line="' + esc(info.line) + '" data-odds="' + esc(info.odds) + '" data-stake="' + esc(info.stake) +
      '" data-source="' + esc(info.source) + '" data-start="' + esc(info.start_utc || '') + '"';
    let html = '<div class="mb-placed"' + attrs + '>' +
      '<label class="placed-box"><input type="checkbox" data-mb-toggle="' + esc(id) + '"' + (b ? ' checked' : '') + '> Placed</label>';
    if (b) {
      html += '<div class="mb-fields">' +
        '<label>My line<input type="number" step="0.5" inputmode="decimal" data-mb-field="line" value="' + esc(b.line == null ? '' : b.line) + '"></label>' +
        '<label>My odds<input type="number" step="1" inputmode="numeric" data-mb-field="odds" value="' + esc(b.odds == null ? '' : b.odds) + '"></label>' +
        '<label>Stake (u)<input type="number" step="0.1" min="0" inputmode="decimal" data-mb-field="stake_units" value="' + esc(b.stake_units) + '"></label>' +
        '<span class="mb-saved muted">Saved in My Bets</span>' +
      '</div>';
      if (!info.storedId) {
        const notes = [];
        if (b.book && info.book && String(b.book).toLowerCase() !== String(info.book).toLowerCase()) notes.push('Placed at ' + b.book);
        if (b.shown_line != null && info.line != null && Number(b.shown_line) !== Number(info.line)) notes.push('Line moved from ' + b.shown_line + ' to ' + info.line);
        else if (b.shown_odds != null && info.odds != null && Number(b.shown_odds) !== Number(info.odds)) notes.push('Odds moved from ' + fmtOdds(b.shown_odds) + ' to ' + fmtOdds(info.odds));
        if (notes.length) html += '<div class="muted mb-small">' + esc(notes.join(' · ')) + '. Your placed bet keeps its saved line and odds unless you edit it.</div>';
      }
    }
    return html + '</div>';
  }

  function placedStorageError() {
    myBetsMsg = 'This browser could not save your placed-bet change. Check that browser storage is available.';
    global.alert(myBetsMsg);
  }

  function bindPlacedControls(root) {
    root.querySelectorAll('[data-mb-toggle]').forEach(cb => {
      cb.addEventListener('change', () => {
        const box = cb.closest('.mb-placed');
        const id = cb.getAttribute('data-mb-toggle');
        let saved = true;
        if (!cb.checked) {
          saved = MB.remove(id);
        } else {
          const d = box.dataset;
          const stake = hasBankroll() ? Number(d.stake) || 1 : 1;
          const rec = MB.place({
            date: d.date, sport: d.sport, player: d.player, norm_player: d.norm, matchup: d.matchup,
            market: d.market, side: d.side, book: d.book, start_utc: d.start,
            shown_line: Number(d.line), shown_odds: Number(d.odds),
            line: Number(d.line), odds: Number(d.odds), stake_units: stake,
            unit_dollars: unitDollarValue(), source: d.source
          });
          saved = !rec.saveFailed;
        }
        if (!saved) placedStorageError();
        renderAll();
      });
    });
    root.querySelectorAll('[data-mb-field]').forEach(inp => {
      inp.addEventListener('change', () => {
        const box = inp.closest('.mb-placed');
        const id = box.getAttribute('data-mb-id');
        const f = inp.getAttribute('data-mb-field');
        const v = Number(inp.value);
        if (inp.value === '' || !Number.isFinite(v) || (f === 'odds' && Math.abs(v) < 100) || (f === 'stake_units' && v < 0)) {
          myBetsMsg = 'Enter a valid ' + (f === 'stake_units' ? 'stake' : f) + '.';
          renderAll();
          return;
        }
        if (!MB.update(id, { [f]: v })) placedStorageError();
        renderAll();
      });
    });
  }

  function gradedBets() {
    return MB.load().map(b => {
      const g = MB.grade(b, resultsData || {});
      const hp = historyPickFor(b);
      return Object.assign({}, b, { g, clv: MB.clv(b, hp), actual: g.actual });
    }).sort((a, b) => (b.date + (b.placed_at || '')).localeCompare(a.date + (a.placed_at || '')));
  }

  function myBetsSummary(bets) {
    const s = { w: 0, l: 0, p: 0, v: 0, pending: 0, units: 0, risked: 0, clv: [] };
    bets.forEach(b => {
      const r = b.g.result;
      if (r === 'W') s.w++; else if (r === 'L') s.l++; else if (r === 'push') s.p++; else if (r === 'void') s.v++; else s.pending++;
      if (b.g.units != null) s.units += b.g.units;
      if (r === 'W' || r === 'L') s.risked += Number(b.stake_units) || 0;
      if (b.clv != null) s.clv.push(b.clv);
    });
    s.roi = s.risked ? s.units / s.risked * 100 : null;
    s.avgClv = s.clv.length ? s.clv.reduce((a, c) => a + c, 0) / s.clv.length : null;
    return s;
  }

  function resultLabel(r) {
    return r === 'push' ? 'Push' : r === 'void' ? 'Void' : r === 'pending' ? 'Pending' : r;
  }

  function renderMyBets() {
    const bets = gradedBets();
    const s = myBetsSummary(bets);
    const ud = unitDollarValue();
    const plDollars = ud == null ? '<span class="muted">set bankroll for $</span>' : signedMoney(s.units * ud);
    const mobileRows = [];
    const rows = bets.map(b => {
      const cls = b.g.result === 'W' ? 'pos' : (b.g.result === 'L' ? 'neg' : '');
      const editing = editingBetId === b.id;
      const editHtml = editing
        ? '<div class="mb-fields" data-mb-edit="' + esc(b.id) + '">' +
            '<label>Line<input type="number" step="0.5" data-edit="line" value="' + esc(b.line) + '"></label>' +
            '<label>Odds<input type="number" step="1" data-edit="odds" value="' + esc(b.odds) + '"></label>' +
            '<label>Stake (u)<input type="number" step="0.1" min="0" data-edit="stake_units" value="' + esc(b.stake_units) + '"></label>' +
            '<button type="button" class="primary" data-edit-save="' + esc(b.id) + '">Save</button>' +
            '<button type="button" data-edit-cancel="1">Cancel</button></div>'
        : '';
      mobileRows.push('<article class="mb-card">' +
        '<div class="mb-card-top"><span class="muted">' + esc(b.date) + '</span><strong class="' + cls + '">' + esc(resultLabel(b.g.result)) + '</strong></div>' +
        '<div class="mb-card-pick"><strong>' + esc(b.player) + '</strong> <span class="muted">' + esc((b.sport || '').toUpperCase()) + '</span> · ' + esc(b.side + ' ' + b.line + ' ' + b.market) + ' <strong>' + esc(fmtOdds(b.odds)) + '</strong> <span class="muted">' + esc(b.book || '') + '</span></div>' +
        (Number(b.line) !== Number(b.shown_line) || Number(b.odds) !== Number(b.shown_odds) ? '<div class="muted mb-small">shown ' + esc(b.shown_line + ' ' + fmtOdds(b.shown_odds)) + '</div>' : '') +
        '<div class="mb-card-meta">Stake ' + (Number(b.stake_units) || 0).toFixed(1) + 'u' + (b.unit_dollars ? ' (' + money(b.stake_units * b.unit_dollars) + ')' : '') +
          ' · Actual ' + (b.actual == null ? '—' : esc(b.actual)) +
          ' · P/L <span class="' + cls + '">' + (b.g.units == null ? '—' : fmtUnits(b.g.units) + (b.unit_dollars ? ' (' + signedMoney(b.g.units * b.unit_dollars) + ')' : '')) + '</span>' +
          ' · CLV ' + (b.clv == null ? '—' : fmtSigned2(b.clv) + ' pp') + '</div>' +
        '<div class="mb-actions"><button type="button" data-mb-edit-btn="' + esc(b.id) + '">Edit</button> <button type="button" data-mb-unmark="' + esc(b.id) + '">Unmark</button></div>' +
        editHtml +
      '</article>');
      return '<tr>' +
        '<td>' + esc(b.date) + '</td>' +
        '<td><strong>' + esc(b.player) + '</strong> <span class="muted">' + esc((b.sport || '').toUpperCase()) + '</span></td>' +
        '<td>' + esc(b.market) + '</td>' +
        '<td>' + esc(b.side) + '</td>' +
        '<td>' + esc(b.line) + ' <span class="muted">' + esc(fmtOdds(b.odds)) + '</span>' + (Number(b.line) !== Number(b.shown_line) || Number(b.odds) !== Number(b.shown_odds) ? '<div class="muted mb-small">shown ' + esc(b.shown_line) + ' ' + esc(fmtOdds(b.shown_odds)) + '</div>' : '') + '</td>' +
        '<td>' + esc(b.book || '') + '</td>' +
        '<td>' + (Number(b.stake_units) || 0).toFixed(1) + 'u' + (b.unit_dollars ? ' <span class="muted">' + money(b.stake_units * b.unit_dollars) + '</span>' : '') + '</td>' +
        '<td>' + (b.actual == null ? '—' : esc(b.actual)) + '</td>' +
        '<td class="' + cls + '"><strong>' + esc(resultLabel(b.g.result)) + '</strong></td>' +
        '<td class="' + cls + '">' + (b.g.units == null ? '—' : fmtUnits(b.g.units) + (b.unit_dollars ? ' <span class="muted">' + signedMoney(b.g.units * b.unit_dollars) + '</span>' : moneyPL(b.g.units))) + '</td>' +
        '<td class="' + signClass(b.clv) + '">' + (b.clv == null ? '—' : fmtSigned2(b.clv) + ' pp') + '</td>' +
        '<td class="mb-actions"><button type="button" data-mb-edit-btn="' + esc(b.id) + '">Edit</button> <button type="button" data-mb-unmark="' + esc(b.id) + '">Unmark</button></td>' +
      '</tr>' + (editing ? '<tr><td colspan="12">' + editHtml + '</td></tr>' : '');
    }).join('');

    return '<section class="panel mybets" id="myBets" style="margin-top:18px">' +
      '<div class="topbar"><div><h2>🎟️ My Bets</h2>' +
        '<p class="meta-line">Your personal record of bets you marked Placed, across all days. Graded at the line and odds you entered. Stored only in this browser; use export/import to move between devices.</p></div>' +
        '<div class="actions" style="margin-top:0">' +
          '<button type="button" class="primary" id="mbExportXlsx"' + (!bets.length ? ' disabled' : '') + '>Export my bets (.xlsx)</button>' +
          '<label class="mb-import">Import my bets<input type="file" id="mbImport" accept=".xlsx,.json,application/json"></label>' +
          '<button type="button" class="danger" id="mbClear">Clear My Bets</button>' +
        '</div></div>' +
      (myBetsMsg ? '<div class="info-banner">' + esc(myBetsMsg) + '</div>' : '') +
      '<div class="summary">' +
        '<div class="stat"><div class="lbl">Record (W-L-P)</div><div class="val">' + s.w + '-' + s.l + '-' + s.p + (s.v ? '-' + s.v + ' void' : '') + '</div><div class="sub">' + s.pending + ' pending · ' + bets.length + ' bets</div></div>' +
        '<div class="stat"><div class="lbl">Units</div><div class="val ' + (s.units > 0 ? 'pos' : s.units < 0 ? 'neg' : '') + '">' + fmtUnits(s.units) + '</div><div class="sub">' + s.risked.toFixed(1) + 'u risked</div></div>' +
        '<div class="stat"><div class="lbl">$ P/L</div><div class="val ' + (ud == null ? '' : signClass(s.units)) + '">' + plDollars + '</div><div class="sub">' + (ud == null ? 'no bankroll set' : 'at ' + money(ud) + ' / unit') + '</div></div>' +
        '<div class="stat"><div class="lbl">ROI</div><div class="val ' + signClass(s.roi) + '">' + (s.roi == null ? '—' : fmtSignedPct(s.roi)) + '</div><div class="sub">profit / risked</div></div>' +
        '<div class="stat"><div class="lbl">Avg CLV</div><div class="val ' + signClass(s.avgClv) + '">' + (s.avgClv == null ? '—' : fmtSigned2(s.avgClv) + ' pp') + '</div><div class="sub">' + s.clv.length + ' with closing line</div></div>' +
      '</div>' +
      (bets.length
        ? '<div class="mb-cards">' + mobileRows.join('') + '</div><div class="table-scroll mb-desktop"><table class="cmp-table mybets-table"><thead><tr><th>Date</th><th>Player</th><th>Market</th><th>Side</th><th>My Line / Odds</th><th>Book</th><th>Stake</th><th>Actual</th><th>Result</th><th>P/L</th><th>CLV</th><th></th></tr></thead><tbody>' + rows + '</tbody></table></div>'
        : '<div class="tr-empty">No bets marked Placed yet. Tick <strong>Placed</strong> on a Top 5 pick or an earlier pick to add it here.</div>') +
    '</section>';
  }

  function myBetsSheetRows(bets) {
    return bets.map(b => [
      b.date, (b.sport || '').toUpperCase(), b.player, b.matchup || '', b.market, b.side, b.book || '',
      Number(b.line), Number(b.odds), Number(b.shown_line), Number(b.shown_odds), Number(b.stake_units),
      b.unit_dollars == null ? '' : Number(b.unit_dollars),
      b.actual == null ? '' : b.actual, resultLabel(b.g.result),
      b.g.units == null ? '' : Math.round(b.g.units * 1000) / 1000,
      b.g.units == null || !b.unit_dollars ? '' : Math.round(b.g.units * b.unit_dollars * 100) / 100,
      b.clv == null ? '' : b.clv, b.source || '', b.placed_at || ''
    ]);
  }
  const MYBETS_COLS = [
    ['Date', 12, 'text'], ['Sport', 8, 'text'], ['Player', 22, 'text'], ['Matchup', 14, 'text'],
    ['Market', 9, 'text'], ['Side', 8, 'text'], ['Book', 11, 'text'],
    ['Line', 8, 'dec1'], ['Odds', 8, 'odds'], ['Shown Line', 10, 'dec1'], ['Shown Odds', 10, 'odds'],
    ['Stake (units)', 12, 'dec1'], ['Unit Value ($)', 12, 'usd'], ['Actual', 9, 'text'], ['Result', 9, 'text'],
    ['P/L (units)', 11, 'signed2'], ['P/L ($)', 11, 'susd'], ['CLV (pp)', 9, 'signed2'], ['Source', 9, 'text'], ['Placed At', 22, 'text']
  ];

  async function exportMyBetsXlsx() {
    if (!(await ensureXlsx())) return;
    if (!global.SBBXlsx) return;
    const bets = gradedBets();
    const s = myBetsSummary(bets);
    const ud = unitDollarValue();
    global.SBBXlsx.downloadXlsx('My_Bets_' + todayEtIso() + '.xlsx', [
      { name: 'Summary', columns: [['Metric', 24, 'text'], ['Value', 18, 'text']], rows: [
        ['Record (W-L-P)', s.w + '-' + s.l + '-' + s.p], ['Void', String(s.v)], ['Pending', String(s.pending)],
        ['Net Units', fmtUnits(s.units)], ['$ P/L', ud == null ? 'set bankroll' : signedMoney(s.units * ud)],
        ['ROI %', s.roi == null ? '—' : fmtSignedPct(s.roi)], ['Avg CLV (pp)', s.avgClv == null ? '—' : fmtSigned2(s.avgClv)]
      ] },
      { name: 'My Bets', columns: MYBETS_COLS, rows: myBetsSheetRows(bets) }
    ]);
  }
  function bindMyBets(root) {
    const on = (id, ev, fn) => { const el = document.getElementById(id); if (el) el.addEventListener(ev, fn); };
    on('mbExportXlsx', 'click', exportMyBetsXlsx);
    on('mbClear', 'click', clearAllPlacedWithConfirm);
    on('mbImport', 'change', async (e) => {
      const f = e.target.files && e.target.files[0];
      if (!f) return;
      try {
        const bets = await MB.parseImport(f);
        const r = MB.mergeImport(bets);
        myBetsMsg = 'Imported ' + bets.length + ' bets (' + r.added + ' new, ' + r.updated + ' updated).';
      } catch (err) {
        myBetsMsg = 'Import failed: ' + (err && err.message || err);
      }
      renderAll();
    });
    root.querySelectorAll('[data-mb-unmark]').forEach(btn => btn.addEventListener('click', () => {
      MB.remove(btn.getAttribute('data-mb-unmark'));
      renderAll();
    }));
    root.querySelectorAll('[data-mb-edit-btn]').forEach(btn => btn.addEventListener('click', () => {
      editingBetId = btn.getAttribute('data-mb-edit-btn');
      renderAll();
    }));
    root.querySelectorAll('[data-edit-cancel]').forEach(btn => btn.addEventListener('click', () => { editingBetId = null; renderAll(); }));
    root.querySelectorAll('[data-edit-save]').forEach(btn => btn.addEventListener('click', () => {
      const wrap = btn.closest('[data-mb-edit]');
      const patch = {};
      let ok = true;
      wrap.querySelectorAll('[data-edit]').forEach(inp => {
        const v = Number(inp.value);
        const f = inp.getAttribute('data-edit');
        if (!Number.isFinite(v) || (f === 'odds' && Math.abs(v) < 100) || (f === 'stake_units' && v < 0)) ok = false;
        patch[f] = v;
      });
      if (!ok) { myBetsMsg = 'Enter valid line, odds, and stake.'; }
      else { MB.update(btn.getAttribute('data-edit-save'), patch); editingBetId = null; myBetsMsg = ''; }
      renderAll();
    }));
  }

  // ---------- Day navigation ----------
  function shiftDate(iso, days) {
    const d = new Date(iso + 'T12:00:00Z');
    d.setUTCDate(d.getUTCDate() + days);
    return d.toISOString().slice(0, 10);
  }
  function renderDayNav() {
    const today = todayEtIso();
    const d = viewDate || today;
    const dates = (picksHistory && picksHistory.dates) || [];
    const minDate = dates.length ? dates[0] : today;
    return '<section class="daynav" aria-label="Choose day">' +
      '<button type="button" id="dayPrev"' + (d <= minDate ? ' disabled' : '') + '>‹ Prev</button>' +
      '<input type="date" id="dayPick" value="' + esc(d) + '" min="' + esc(minDate) + '" max="' + esc(today) + '">' +
      '<button type="button" id="dayNext"' + (d >= today ? ' disabled' : '') + '>Next ›</button>' +
      (d !== today ? '<button type="button" id="dayToday">Today</button>' : '<span class="muted">Today</span>') +
    '</section>';
  }
  function bindDayNav(root) {
    const set = (d) => {
      const today = todayEtIso();
      viewDate = (!d || d >= today) ? null : d;
      renderAll();
    };
    const prev = document.getElementById('dayPrev');
    const next = document.getElementById('dayNext');
    const pick = document.getElementById('dayPick');
    const td = document.getElementById('dayToday');
    if (prev) prev.addEventListener('click', () => set(shiftDate(viewDate || todayEtIso(), -1)));
    if (next) next.addEventListener('click', () => set(shiftDate(viewDate || todayEtIso(), 1)));
    if (pick) pick.addEventListener('change', () => set(pick.value));
    if (td) td.addEventListener('click', () => set(null));
  }

  function renderPastDay(date) {
    const day = picksHistory && picksHistory.days && picksHistory.days[date];
    const nav = renderDayNav();
    if (!day) {
      return nav + '<section class="panel"><h1>📅 ' + esc(date) + '</h1><div class="empty-state">No logged picks for this day.</div>' + renderRetainedPlaced([], date) + '</section>' + renderMyBets();
    }
    const picks = day.picks || [];
    const s = day.summary || {};
    const cards = picks.map((p, i) => {
      const res = p.result || 'pending';
      const cls = res === 'W' ? 'pos' : res === 'L' ? 'neg' : '';
      return '<article class="card past-card">' +
        '<div class="card-head"><div class="card-title-row">' +
          '<span class="sport-badge ' + esc(p.sport) + '">' + esc(p.sport.toUpperCase()) + '</span>' +
          '<span class="matchup">' + esc(p.player) + '</span>' +
          '<span class="time-tag">' + esc(p.matchup) + '</span>' +
          (p.pulled_status ? '<span class="earlier-tag">LATER PULLED/MOVED</span>' : '') +
        '</div></div>' +
        '<div class="past-pick"><strong>' + esc(p.side + ' ' + p.line + ' ' + p.market) + '</strong> · ' + esc(p.book) + ' <strong>' + esc(fmtOdds(p.open_odds)) + '</strong>' +
          '<span class="muted"> · first shown ' + esc(fmtClockEt(p.first_shown_utc)) + '</span></div>' +
        '<div class="past-result">Actual: <strong>' + (p.actual === '' || p.actual == null ? '—' : esc(p.actual)) + '</strong> · Result: <strong class="' + cls + '">' + esc(res === 'pending' ? 'Pending' : res) + '</strong>' +
          (p.net_units !== '' && p.net_units != null ? ' · ' + fmtUnits(Number(p.net_units)) : '') +
          (p.entries > 1 ? ' <span class="muted">· shown ' + p.entries + ' times (lines ' + esc((p.lines_seen || []).join(', ')) + ')</span>' : '') + '</div>' +
        placedControls({ date: p.date, sport: p.sport, player: p.player, norm: p.norm_player || MB.normName(p.player), matchup: p.matchup,
          market: p.market, side: p.side, book: p.book, line: p.line, odds: p.open_odds, stake: p.units || 1, source: 'past day' }) +
      '</article>';
    }).join('');
    return nav + '<section class="panel">' +
      '<h1>📅 Picks from ' + esc(date) + '</h1>' +
      '<p class="meta-line">Every pick that appeared in the Top 5 that day, once per player, market, and side, at the line and odds when first shown. Mark any as Placed with the line and odds you actually got.</p>' +
      '<div class="summary">' +
        '<div class="stat"><div class="lbl">Picks</div><div class="val">' + picks.length + '</div></div>' +
        '<div class="stat"><div class="lbl">Record (W-L-P)</div><div class="val">' + (s.w || 0) + '-' + (s.l || 0) + '-' + (s.p || 0) + '</div><div class="sub">' + (s.pending || 0) + ' pending</div></div>' +
        '<div class="stat"><div class="lbl">Units</div><div class="val ' + signClass(s.net_units) + '">' + fmtUnits(s.net_units || 0) + '</div></div>' +
        '<div class="stat"><div class="lbl">ROI</div><div class="val ' + signClass(s.roi) + '">' + (s.roi == null ? '—' : fmtSignedPct(s.roi)) + '</div></div>' +
      '</div>' +
      '<div class="cards past-cards">' + cards + '</div>' +
      renderRetainedPlaced(picks.map(p => ({
        cand: { game_date_et: p.date, sport: p.sport, player: p.player, norm_player: p.norm_player, market: p.market },
        offer: { side: p.side }
      })), date) +
    '</section>' + renderMyBets();
  }

  async function boot() {
    const brInput = document.getElementById('globalBankroll');
    if (brInput) {
      brInput.value = hasBankroll() ? getBankroll() : '';
      brInput.addEventListener('input', () => {
        setBankroll(brInput.value);
        renderAll();
      });
    }
    const primBtn = document.getElementById('globalBooksPrimaryBtn');
    const allBtn = document.getElementById('globalBooksAllBtn');
    if (primBtn) primBtn.addEventListener('click', () => { setPrimaryOnlyBooks(allBooks); renderAll(); });
    if (allBtn) allBtn.addEventListener('click', () => { setAllBooksEnabled(allBooks); renderAll(); });

    let refreshPromise = null;
    function reloadPublishedData() {
      if (refreshPromise) return refreshPromise;
      refreshPromise = (async function () {
        try {
          await Promise.all([loadData(), loadMyBetsData()]);
          renderAll();
        } finally {
          refreshPromise = null;
        }
      })();
      return refreshPromise;
    }
    await reloadPublishedData();
    const refreshBtn = document.getElementById('refreshPricesBtn');
    if (refreshBtn) refreshBtn.addEventListener('click', reloadPublishedData);
    global.setInterval(() => {
      if (!document.hidden) reloadPublishedData();
    }, 2 * 60 * 1000);
    global.addEventListener('storage', (event) => {
      if (propsData && (event.key === null || event.key === MB.KEY || event.key === LS_PLACED)) renderAll();
    });
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) reloadPublishedData();
    });
    global.addEventListener('pageshow', (event) => {
      if (event.persisted && !document.hidden) reloadPublishedData();
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})(typeof window !== 'undefined' ? window : globalThis);
