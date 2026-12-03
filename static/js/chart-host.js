/* Chart host: a bull/bear mascot on the price chart that gives a short,
   loud recap of what the pots decided. Lines come from fixed templates
   filled with the pots' own numbers, so it never invents anything.
   It speaks up only when something changed (a signal flipped or a pot
   bought or sold); click it any time for the whole board.
   For fun only: it never trades and never tells you what to do. */
(function () {
  const STORE = { state: 'chartHost.state', hidden: 'chartHost.hidden', voice: 'chartHost.voice' };
  const load = (k) => { try { return JSON.parse(localStorage.getItem(k)); } catch (e) { return null; } };
  const save = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* private mode */ } };
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const usd = (n, d = 2) => '$' + Number(n).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });

  // ---- Line banks (original lines, no borrowed catchphrases)
  const OPEN = {
    buy: ['The bulls are on the floor!', "We've got action, people!", 'Green light on the board!', 'Somebody rang the buy bell!'],
    sell: ['Bears in the building!', 'Batten down the hatches!', 'The sell siren is wailing!', 'Red alert on the trading floor!'],
    mixed: ['Bulls and bears, all in one hour!', 'A tug of war on the board!', 'Everybody has an opinion tonight!'],
    recap: ["Here's the whole board!", 'Full roundup, right now!', "Let's run the table!"],
    hello: ["Hey hey, I'm your chart host!", "Welcome to the floor, I'm your host!"],
  };
  const SIGN = ['Stay disciplined out there!', 'Cash is a position too!', "There's always another candle.", "That's the board. Back when something moves!", "Don't marry a trade!"];

  function hash(s) { let h = 2166136261; for (const c of String(s)) { h ^= c.charCodeAt(0); h = Math.imul(h, 16777619); } return h >>> 0; }
  // Same seed, same line: refreshes don't reshuffle what it said
  const pick = (arr, seed) => arr[hash(seed) % arr.length];

  function joinNames(names) {
    if (names.length <= 1) return names.join('');
    return names.slice(0, -1).join(', ') + ' and ' + names[names.length - 1];
  }

  // ---- Reading the pots
  const strategyPots = (d) => d.pots.filter((p) => p.name !== 'manual');
  const dirOf = (p) => (p.last_signal && p.last_signal.direction) || null;
  function checkKey(d) {
    const t = d.pots.map((p) => p.last_signal && p.last_signal.time).filter(Boolean).sort();
    return t[t.length - 1] || null;
  }
  function snapshot(d) {
    const sig = {}, hold = {};
    d.pots.forEach((p) => { sig[p.name] = dirOf(p); hold[p.name] = !!p.holding; });
    return { check: checkKey(d), price: d.price, sig, hold };
  }
  function standing(p) {
    if (p.holding) return 'holding';
    if (p.paused) return 'paused';
    if (p.cash < 1) return 'empty';
    return 'ready';
  }

  // ---- Building the lines
  function flipLine(p, dir) {
    const n = esc(p.label), s = standing(p);
    if (dir === 'bullish') {
      return {
        holding: `${n} likes what it sees: <b class="up">keep holding</b>!`,
        paused: `${n} flips to <b class="up">BUY</b>! But it's paused, so it's yelling from the sidelines!`,
        empty: `${n} flips to <b class="up">BUY</b>! Shame its wallet is empty.`,
        ready: `${n} flips to <b class="up">BUY</b>, and it has the cash to act!`,
      }[s];
    }
    if (dir === 'bearish') {
      return {
        holding: `${n} wants <b class="down">OUT</b>: a SELL signal while it holds BTC!`,
        paused: `${n} turns to <b class="down">SELL</b>! It's paused and in cash, so it's just a warning shot.`,
        empty: `${n} turns to <b class="down">SELL</b>... from an empty wallet.`,
        ready: `${n} says <b class="down">SELL</b>. Good thing it's already in cash!`,
      }[s];
    }
    return `${n} goes quiet: no buy, no sell.`;
  }

  function tradeLine(p, bought, price) {
    const n = esc(p.label), at = usd(bought && p.entry_price ? p.entry_price : price, 0);
    if (p.name === 'manual') {
      return bought ? `You <b class="up">BOUGHT</b> in the Manual pot at about ${at}. Bold move!`
                    : `You <b class="down">SOLD</b> out of the Manual pot at about ${at}!`;
    }
    return bought ? `${n} <b class="up">BOUGHT</b> at about ${at}! Money's on the table!`
                  : `${n} <b class="down">SOLD</b>! Out the door at about ${at}.`;
  }

  function boardLines(d) {
    const pots = strategyPots(d);
    const by = { bullish: [], bearish: [], neutral: [] };
    pots.forEach((p) => { const k = dirOf(p); if (by[k]) by[k].push(esc(p.label)); });
    const lines = [];
    if (by.bullish.length) lines.push(`${joinNames(by.bullish)} ${by.bullish.length > 1 ? 'want' : 'wants'} to <b class="up">buy / hold</b>.`);
    if (by.bearish.length) lines.push(`${joinNames(by.bearish)} ${by.bearish.length > 1 ? 'say' : 'says'} <b class="down">sell</b>.`);
    if (by.neutral.length) lines.push(`${joinNames(by.neutral)} ${by.neutral.length > 1 ? 'are' : 'is'} waiting.`);
    if (!lines.length) lines.push('No calls yet. The first check comes at the top of the hour.');
    if (pots.length && pots.every((p) => p.paused || (p.cash < 1 && !p.holding))) {
      lines.push(pots.length > 1 ? 'Every strategy is on the bench: advice only.' : "It's on the bench: advice only.");
    }
    return lines;
  }

  function priceLine(d, prev) {
    const now = usd(d.price, 0);
    if (!prev || !prev.price || !prev.check || prev.check === checkKey(d)) return `BTC at <b>${now}</b>.`;
    const pct = (d.price / prev.price - 1) * 100;
    if (Math.abs(pct) < 0.05) return `BTC at <b>${now}</b>, flat since the last check.`;
    return `BTC at <b>${now}</b>, <b class="${pct > 0 ? 'up' : 'down'}">${pct > 0 ? 'up' : 'down'} ${Math.abs(pct).toFixed(1)}%</b> since the last check.`;
  }

  function moneyLine(d) {
    const t = d.total;
    const way = t.pnl >= 0 ? 'up' : 'down';
    const cash = d.pots.every((p) => !p.holding) ? ' Every dollar is in cash.' : '';
    return `All pots: <b>${usd(t.value)}</b>, <b class="${way}">${way} ${usd(Math.abs(t.pnl))} (${Math.abs(t.pnl_pct).toFixed(1)}%)</b> since you funded them.${cash}`;
  }

  // ---- The widget
  let el, bubble, list, voiceBtn, data = null, last = null;

  const MASCOT = `
    <svg viewBox="0 0 64 64" aria-hidden="true">
      <g class="ch-bull">
        <path d="M13 20c-6-2-9-8-8-13 3 4 7 6 12 6" fill="#f2e6c9"/>
        <path d="M51 20c6-2 9-8 8-13-3 4-7 6-12 6" fill="#f2e6c9"/>
        <ellipse cx="12" cy="27" rx="6" ry="3.5" fill="#8a5a33" transform="rotate(-20 12 27)"/>
        <ellipse cx="52" cy="27" rx="6" ry="3.5" fill="#8a5a33" transform="rotate(20 52 27)"/>
        <path d="M16 22c2-6 9-9 16-9s14 3 16 9c2 7 1 15-2 20H18c-3-5-4-13-2-20z" fill="#a8703f"/>
        <ellipse cx="32" cy="42" rx="12" ry="8" fill="#e9b894"/>
        <circle cx="27.5" cy="42" r="1.6" fill="#5b3a22"/><circle cx="36.5" cy="42" r="1.6" fill="#5b3a22"/>
        <path d="M28 47.5a4 3 0 0 0 8 0" fill="none" stroke="#d9d9d9" stroke-width="1.6"/>
      </g>
      <g class="ch-bear">
        <circle cx="17" cy="17" r="6" fill="#5e4030"/><circle cx="47" cy="17" r="6" fill="#5e4030"/>
        <circle cx="17" cy="17" r="3" fill="#8f6a52"/><circle cx="47" cy="17" r="3" fill="#8f6a52"/>
        <path d="M14 30c0-10 8-16 18-16s18 6 18 16c0 7-3 12-6 14H20c-3-2-6-7-6-14z" fill="#6f4b37"/>
        <ellipse cx="32" cy="40" rx="9" ry="6.5" fill="#c9a282"/>
        <ellipse cx="32" cy="37.5" rx="3" ry="2" fill="#2b1d15"/>
      </g>
      <g class="ch-eyes">
        <circle cx="25" cy="29" r="2.6" fill="#fff"/><circle cx="39" cy="29" r="2.6" fill="#fff"/>
        <circle cx="25.5" cy="29.5" r="1.4" fill="#111"/><circle cx="39.5" cy="29.5" r="1.4" fill="#111"/>
      </g>
      <path class="ch-happy" d="M28 44.5q4 3.2 8 0" fill="none" stroke="#3a2418" stroke-width="1.5" stroke-linecap="round"/>
      <path class="ch-sad" d="M28 46.5q4-3 8 0" fill="none" stroke="#3a2418" stroke-width="1.5" stroke-linecap="round"/>
      <path d="M20 52h24l4 12H16z" fill="#1f2a3a"/>
      <path d="M26 52l6 6 6-6z" fill="#f4f4f4"/>
      <path d="M32 55l-2 3 2 6 2-6z" fill="#e5484d"/>
    </svg>`;

  function mount() {
    const wrap = document.querySelector('.chart-canvas-wrap');
    if (!wrap || el) return;
    el = document.createElement('div');
    el.className = 'chart-host';
    el.innerHTML = `
      <button type="button" class="ch-mascot" aria-label="Chart host: show the latest recap" title="Click for the whole board">${MASCOT}</button>
      <div class="ch-bubble" role="status" aria-live="polite" hidden>
        <div class="ch-head">Hourly floor report</div>
        <div class="ch-tools">
          <button type="button" class="ch-voice" aria-pressed="false" title="Read it aloud">🔈</button>
          <button type="button" class="ch-hide" title="Hide the host (bring it back with the small tab)">–</button>
          <button type="button" class="ch-close" title="Close">×</button>
        </div>
        <ul class="ch-lines"></ul>
        <div class="ch-foot">For fun, not advice. Built from the pots' own numbers.</div>
      </div>
      <button type="button" class="ch-show" title="Show the chart host">🐂 Show host</button>`;
    wrap.appendChild(el);
    bubble = el.querySelector('.ch-bubble');
    list = el.querySelector('.ch-lines');
    voiceBtn = el.querySelector('.ch-voice');
    voiceBtn.setAttribute('aria-pressed', String(!!load(STORE.voice)));
    el.classList.toggle('is-hidden', !!load(STORE.hidden));

    el.querySelector('.ch-mascot').addEventListener('click', () => {
      if (!bubble.hidden) { bubble.hidden = true; return; }
      if (data) say(recapLines(data), 'recap', true);
    });
    el.querySelector('.ch-close').addEventListener('click', () => { bubble.hidden = true; stopVoice(); });
    el.querySelector('.ch-hide').addEventListener('click', () => {
      bubble.hidden = true; stopVoice(); el.classList.add('is-hidden'); save(STORE.hidden, true);
    });
    el.querySelector('.ch-show').addEventListener('click', () => {
      el.classList.remove('is-hidden'); save(STORE.hidden, false);
      el.querySelector('.ch-show').textContent = '🐂 Show host';
      if (data) say(recapLines(data), 'recap', true);
    });
    voiceBtn.addEventListener('click', () => {
      const on = voiceBtn.getAttribute('aria-pressed') !== 'true';
      voiceBtn.setAttribute('aria-pressed', String(on)); save(STORE.voice, on);
      voiceBtn.textContent = on ? '🔊' : '🔈';
      if (on) speak(); else stopVoice();
    });
    voiceBtn.textContent = load(STORE.voice) ? '🔊' : '🔈';
  }

  function setLook(d, mood) {
    const pots = strategyPots(d);
    const bulls = pots.filter((p) => dirOf(p) === 'bullish').length;
    const bears = pots.filter((p) => dirOf(p) === 'bearish').length;
    el.classList.toggle('is-bear', mood === 'sell' || (mood !== 'buy' && bears > bulls));
    if (mood === 'keep') return;      // nothing new: keep the face, don't re-animate
    el.classList.remove('mood-buy', 'mood-sell');
    void el.offsetWidth;             // restart the cheer/slump animation
    if (mood === 'buy' || mood === 'sell') el.classList.add('mood-' + mood);
  }

  function say(lines, mood, byYou) {
    if (!el || !lines.length) return;
    setLook(data, mood);
    if (el.classList.contains('is-hidden') && !byYou) {
      el.querySelector('.ch-show').textContent = '🐂 Show host (news!)';
      return;
    }
    list.innerHTML = lines.map((l, i) =>
      `<li class="${i === 0 ? 'ch-open' : i === lines.length - 1 ? 'ch-sign' : ''}">${l}</li>`).join('');
    bubble.hidden = false;
    if (voiceBtn.getAttribute('aria-pressed') === 'true') speak();
  }

  function speak() {
    try {
      if (!window.speechSynthesis || bubble.hidden) return;
      speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(list.textContent.replace(/\s+/g, ' ').trim());
      u.rate = 1.08;
      speechSynthesis.speak(u);
    } catch (e) { /* no voice here */ }
  }
  function stopVoice() { try { if (window.speechSynthesis) speechSynthesis.cancel(); } catch (e) { /* ignore */ } }

  function recapLines(d) {
    const seed = (checkKey(d) || '') + 'recap';
    return [pick(OPEN.recap, seed), priceLine(d, last), ...boardLines(d), moneyLine(d), pick(SIGN, seed + 's')];
  }

  // What changed between two refreshes; null when nothing worth a word
  function changes(d, prev) {
    const trades = [], flips = [];
    d.pots.forEach((p) => {
      if (p.name in prev.hold && prev.hold[p.name] !== !!p.holding) trades.push([p, !!p.holding]);
      const was = prev.sig[p.name], now = dirOf(p);
      if (p.name !== 'manual' && was && now && was !== now) flips.push([p, now]);
    });
    if (!trades.length && !flips.length) return null;
    const ups = trades.filter(([, b]) => b).length + flips.filter(([, k]) => k === 'bullish').length;
    const downs = trades.filter(([, b]) => !b).length + flips.filter(([, k]) => k === 'bearish').length;
    const mood = ups && downs ? 'mixed' : ups ? 'buy' : downs ? 'sell' : 'mixed';
    const seed = (checkKey(d) || '') + trades.length + flips.length + mood;
    const lines = [pick(OPEN[mood], seed), priceLine(d, prev)];
    trades.forEach(([p, b]) => lines.push(tradeLine(p, b, d.price)));
    flips.forEach(([p, k]) => lines.push(flipLine(p, k)));
    lines.push(moneyLine(d), pick(SIGN, seed + 's'));
    return { lines, mood: mood === 'mixed' ? null : mood };
  }

  function onPots() {
    const d = window.__potsData;
    if (!d || !d.pots) return;
    mount();
    if (!el) return;
    data = d;
    const prev = last || load(STORE.state);
    const cur = snapshot(d);
    if (!prev || !prev.sig || !prev.hold) {
      // First visit: say hello with the whole board
      const seed = (cur.check || '') + 'hello';
      say([pick(OPEN.hello, seed), priceLine(d, null), ...boardLines(d), moneyLine(d), pick(SIGN, seed + 's')], null, false);
    } else {
      const c = changes(d, prev);
      if (c) say(c.lines, c.mood, false);
      else setLook(d, el.classList.contains('mood-buy') ? 'buy' : el.classList.contains('mood-sell') ? 'sell' : 'keep');
    }
    // Keep the price from the last hourly check, so "since the last check" means that
    if (prev && prev.check === cur.check && prev.price) cur.price = prev.price;
    last = cur;
    save(STORE.state, cur);
  }

  document.addEventListener('pots:updated', onPots);
  if (window.__potsData) onPots();
})();
