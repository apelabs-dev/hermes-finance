/* Enable Banking (issue #61): "Bank in Europe" in the Add account chooser, the country and bank sheet, the trip to the
 * bank and back, and a connection's row with Update or Renew and its menu.
 *
 * The bank sends the owner to an address on the computer that runs the app. On that computer the server picks it up and
 * the sheet waits; on any other device the owner pastes it. The page only sends the pasted text on: the server checks
 * it, and nothing here stores it or shows it again. The browser never contacts enablebanking.com. */
(window.HF_EXT = window.HF_EXT || []).push((X) => {
  'use strict';
  const {h, fill, icon, ia, instShort, plural, pad, fmtDate, daysFrom, todayISO, syncLabel, api, post, S, HOOKS, openSheet, closeModal,
    closeBtn, backBtn, toast, hideToast, openAdd, renameConnection} = X;
  const URL_ = '/api/enablebanking';
  const VENDOR = 'ins_hf_enablebanking';
  const RETURN = 'http://127.0.0.1:18765/enablebanking/callback';
  const COUNTRY_KEY = 'hf.eb.country';   // this device's last country
  const TRIP_KEY = 'hf.eb.attempt';      // this tab's attempt id, so a page the phone reloaded finds its sheet again
  const SOON_DAYS = 14;                  // from here on the row's button is Renew
  const LOCAL = ['127.0.0.1', 'localhost'].includes(location.hostname);
  // The app's own codes on a 409 to a pasted address that say the attempt is over (ebconnect.SAYS, and `failed`).
  const OVER = ['expired', 'cancelled', 'restarted', 'busy', 'denied', 'bank_error', 'no_accounts', 'accounts', 'several',
    'second_login', 'gone', 'reconnected', 'invalid', 'failed'];
  const OTHER_FAILED = 'The other sign-in had already failed. Its bank may still show a consent for this app. Check that bank’s website or app.';
  const store = {
    get: (s, k) => { try { return s.getItem(k); } catch (e) { return null; } },
    set: (s, k, v) => { try { if (v == null) s.removeItem(k); else s.setItem(k, v); } catch (e) { /* blocked storage */ } },
  };
  let trip = null;   // the attempt this page started: {id, bank, country, renew, url, until}
  let seq = 0;       // each sheet's number: an answer that comes after its sheet is gone changes nothing

  const head = (title, back) => h('div', {class: 'shd'}, back ? backBtn(back) : null, h('h2', {id: 'sheet-title'}, title), closeBtn());
  const formError = () => h('p', {class: 'formerr', role: 'alert'});
  const clock = (iso) => new Date(iso).toLocaleTimeString(undefined, {hour: 'numeric', minute: '2-digit'});
  const sheet = (kids, opts = {}) => { const mine = ++seq; openSheet(kids, {...opts, release: () => { if (seq === mine) seq += 1; }}); return mine; };

  // ---- the chooser's row -----------------------------------------------------------------------------------------
  X.bankInEurope = () => h('button', {class: 'opt eb-way', type: 'button', onclick: () => openAdd('europe')},
    ia('Enable Banking', 'l', null, VENDOR),
    h('span', {class: 'grow'}, h('b', {}, 'Bank in Europe'),
      h('span', {}, 'Connect with Enable Banking. You sign in on the bank’s own page.')), icon('chevr'));

  HOOKS.addSteps.europe = async () => {
    if (trip) { tripSheet(); return; }             // still at a bank: back to that sheet
    const back = () => openAdd('choose');
    const mine = sheet([head('Choose your bank', back), h('p', {role: 'status'}, 'Checking your setup…')]);
    try {
      const st = await api(URL_);
      if (seq !== mine) return;
      if (st.state === 'ok') pickBank({back}); else setup(st, back);
    } catch (e) {
      if (seq === mine) sheet([head('Choose your bank', back), h('p', {class: 'formerr', role: 'alert'}, e.message),
        h('div', {class: 'row'}, h('button', {class: 'btn ghost', type: 'button', onclick: back}, 'Back'))]);
    }
  };

  // ---- no keys yet -----------------------------------------------------------------------------------------------
  const steps = (rows) => h('ol', {class: 'eb-steps'}, rows.map((kids) => h('li', {}, h('div', {}, kids))));
  const code = (text) => h('code', {}, text);
  const setupSays = (st) => ({
    off: 'Enable Banking is switched off on the computer that runs the app (HERMES_ENABLEBANKING=off).',
    keys: `Not set yet: ${st.missing.join(', ')}`,
    key_file: 'The app can’t use the key file. Check that it exists and that only you can read it.',
    package: 'The signing package is missing. Do the last step, then check again.',
  }[st.state] || '');

  function setup(st, back, checked) {
    const copy = h('button', {class: 'btn sm ghost', type: 'button', onclick: async () => {
      try {
        await navigator.clipboard.writeText(RETURN);
        fill(copy, 'Copied');
      } catch (e) {                                 // no clipboard here (plain http): select it for Cmd/Ctrl+C
        getSelection().selectAllChildren(address);
        fill(copy, 'Select and copy');
      }
    }}, 'Copy');
    const address = h('code', {}, 'http://127.0.0.1:18765', h('wbr'), '/enablebanking/callback');
    const note = h('p', {class: 'formerr', role: 'alert'}, checked || st.state !== 'keys' ? setupSays(st) : '');
    const again = h('button', {class: 'btn w', type: 'button', onclick: async () => {
      again.disabled = true;
      const mine = seq;
      try {
        const now = await api(URL_);
        if (seq !== mine) return;
        if (now.state === 'ok') pickBank({back}); else setup(now, back, true);
      } catch (e) {
        note.textContent = e.message;
        again.disabled = false;
      }
    }}, 'Check again');
    sheet([head('Set up Enable Banking', back),
      h('div', {class: 'eb-lead'}, ia('Enable Banking', 'l', null, VENDOR),
        h('p', {}, 'European banks need your own Enable Banking keys. You do this once.')),
      steps([
        [h('b', {}, 'Register an app at enablebanking.com'),
          h('span', {}, 'Choose account information access. Personal use of your own accounts is enough.')],
        [h('b', {}, 'Add this return address to it'), address, copy],
        st.hermes ? [h('b', {}, 'Save the app ID and the private key in Hermes'),
          code('hermes config set ENABLE_BANKING_APP_ID …'), code('hermes config set ENABLE_BANKING_PRIVATE_KEY …'),
          h('span', {}, 'The key’s value is the text of the key file, not its path.')]
          : [h('b', {}, 'Set the app ID and the key file’s path'), code('ENABLE_BANKING_APP_ID'), code('ENABLE_BANKING_KEY_FILE'),
            h('span', {}, 'Set both where the app starts, then restart it.')],
        ...(st.state === 'package' ? [[h('b', {}, 'Install the signing package'), code('uv sync --extra enablebanking')]] : []),
      ]),
      h('p', {class: 'hint'}, st.hermes ? 'The key stays in Hermes. It never reaches this page.'
        : 'The key stays on the computer that runs the app. It never reaches this page.'),
      note, h('div', {class: 'row'}, again, h('button', {class: 'btn ghost', type: 'button', onclick: back}, 'Back'))],
    {focus: again});
  }

  // ---- country and bank ------------------------------------------------------------------------------------------
  const regions = (() => { try { return new Intl.DisplayNames(['en'], {type: 'region'}); } catch (e) { return null; } })();
  const countryName = (c) => (regions && regions.of(c)) || c;

  // o: {back, renew: {item_id, bank}}. A connection from before 0.9 has no stored country, so its first renewal asks.
  async function pickBank(o) {
    const back = o.back || closeModal;
    let country = '';
    let banks = [];
    let picked = null;
    let ask = 0;
    const select = h('select', {id: 'eb-country', onchange: () => load(select.value)});
    const q = h('input', {type: 'search', class: 'tfq', autocomplete: 'off', spellcheck: 'false', 'aria-label': 'Search banks',
      oninput: () => draw()});
    const list = h('div', {class: 'eb-banks', role: 'radiogroup', 'aria-label': 'Bank'});
    const bankBox = h('div', {class: 'fld', hidden: true}, h('span', {class: 'lbl'}, 'Bank'),
      h('div', {class: 'tfsearch eb-find'}, icon('search'), q), list);
    const error = formError();
    const more = h('div', {class: 'eb-fix'});
    const go = h('button', {class: 'btn w', type: 'button', disabled: true}, 'Pick a bank');
    const mine = sheet([head(o.renew ? `Renew ${o.renew.bank}` : 'Choose your bank', back),
      o.renew ? h('p', {}, 'Pick the country and bank once more. The app remembers them for next time.') : null,
      h('div', {class: 'fld'}, h('label', {for: 'eb-country'}, 'Country'), h('div', {class: 'inp sel'}, select)), bankBox,
      h('p', {}, 'Next, you sign in on the bank’s own page. This app gets read-only access and never sees your password.'),
      h('p', {class: 'hint'}, 'First time with this bank? Link its accounts in the Enable Banking control panel first, or it can come back with none.'),
      error, more, h('div', {class: 'row'}, go, h('button', {class: 'btn ghost', type: 'button', onclick: back}, 'Back'))]);

    // only the rows on screen ask for their logo: a country can have hundreds of banks
    const seen = new IntersectionObserver((rows) => rows.forEach((r) => {
      if (!r.isIntersecting) return;
      seen.unobserve(r.target);
      const b = banks.find((x) => x.id === r.target.dataset.bank);
      if (b && b.logo) r.target.firstChild.replaceWith(ia(b.name, '', null, null, {logo: true, src: `${URL_}/logo?bank=${encodeURIComponent(b.id)}`}));
    }), {root: list});
    const choose = (b, focus) => {
      picked = b;
      for (const r of list.querySelectorAll('[role=radio]')) {
        const on = Boolean(b) && r.dataset.bank === b.id;
        r.setAttribute('aria-checked', String(on));
        r.tabIndex = on ? 0 : -1;
        if (on && focus) { r.focus(); r.scrollIntoView({block: 'nearest'}); }
      }
      const first = list.querySelector('[role=radio]');
      if (first && !list.querySelector('[aria-checked=true]')) first.tabIndex = 0;
      go.disabled = !b;
      go.textContent = b ? `Go to ${b.name}` : 'Pick a bank';
    };
    const fold = (s) => s.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
    function draw() {
      seen.disconnect();
      const want = fold(q.value.trim());
      const rows = banks.filter((b) => fold(b.name).includes(want));
      fill(list, rows.map((b) => h('button', {class: 'eb-bank', type: 'button', role: 'radio', dataset: {bank: b.id},
        onclick: () => choose(b)}, ia(b.name), h('span', {class: 'grow'}, b.name), icon('check'))),
      rows.length ? null : h('p', {class: 'eb-empty', role: 'status'}, banks.length ? 'No bank by that name' : 'No banks listed for this country'));
      list.scrollTop = 0;
      choose(picked && rows.includes(picked) ? picked : null);   // a bank the search hides isn't picked any more
      list.querySelectorAll('[role=radio]').forEach((r) => seen.observe(r));
    }
    list.addEventListener('keydown', (e) => {
      const step = {ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1}[e.key];
      const rows = [...list.querySelectorAll('[role=radio]')];
      if (!step || !rows.length) return;
      e.preventDefault();
      const at = rows[(rows.indexOf(document.activeElement) + step + rows.length) % rows.length];
      choose(banks.find((b) => b.id === at.dataset.bank), true);
    });
    async function load(c) {
      const turn = ++ask;
      country = c;
      banks = [];
      picked = null;
      q.value = '';
      q.placeholder = `Search banks in ${countryName(c)}`;
      bankBox.hidden = false;
      choose(null);
      error.textContent = '';
      fill(more);
      seen.disconnect();
      fill(list, h('p', {class: 'eb-empty', role: 'status'}, 'Loading banks…'));
      try {
        const got = await api(`${URL_}/banks`, {country: c});
        if (seq !== mine || turn !== ask) return;
        banks = got.banks;
        store.set(localStorage, COUNTRY_KEY, c);
        draw();
      } catch (e) {
        if (seq !== mine || turn !== ask) return;
        bankBox.hidden = true;
        error.textContent = e.message;
      }
    }
    go.addEventListener('click', async () => {
      const bank = picked;
      if (!bank) return;
      const stop = (off) => { go.disabled = select.disabled = q.disabled = off; list.inert = off; };
      stop(true);
      go.textContent = 'Opening the bank…';
      error.textContent = '';
      fill(more);
      await start({bank: bank.name, country, renew: o.renew ? o.renew.item_id : null}, (e, retry) => {
        if (seq !== mine) return;
        stop(false);
        go.textContent = `Go to ${bank.name}`;
        problem(e, error, more, retry);
      }, () => seq === mine);
    });

    try {
      fill(select, h('option', {value: ''}, 'Loading countries…'));
      select.disabled = true;
      const {countries} = await api(`${URL_}/countries`);
      if (seq !== mine) return;
      const named = countries.map((c) => [c, countryName(c)]).sort((a, b) => a[1].localeCompare(b[1]));
      const last = store.get(localStorage, COUNTRY_KEY);
      const known = countries.includes(last);
      fill(select, known ? null : h('option', {value: '', disabled: true, selected: true}, 'Pick a country'),
        named.map(([c, name]) => h('option', {value: c}, name)));
      select.disabled = false;
      if (known) { select.value = last; await load(last); }
    } catch (e) {
      if (seq !== mine) return;
      fill(select, h('option', {value: ''}, 'No countries'));
      error.textContent = e.message;
    }
  }

  // An error under a form. When another bank is being connected, the way out is right there.
  function problem(e, error, more, retry) {
    error.textContent = e.message;
    fill(more, e.code !== 'busy' || !e.attempt ? null : h('button', {class: 'btn sm ghost', type: 'button', onclick: async (ev) => {
      ev.currentTarget.disabled = true;
      const tab = openTab();                      // still inside the tap, or the browser blocks it
      let other;
      try {
        other = (await post(`${URL_}/cancel`, {attempt: e.attempt})).attempt;
      } catch (err) {
        if (tab) tab.close();
        problem(err, error, more, retry);
        return;
      }
      if (!other || other.status !== 'failed') { retry(tab); return; }
      // Too late to cancel: it had failed, maybe with a consent left open. It can be another session's, so its own error
      // isn't shown, and nothing starts over this note.
      if (tab) tab.close();
      if (!more.isConnected) { toast(OTHER_FAILED, [{label: 'OK', onclick: hideToast}], {error: true}); return; }
      error.textContent = OTHER_FAILED;
      fill(more, h('button', {class: 'btn sm ghost', type: 'button', onclick: (go) => {
        go.currentTarget.disabled = true;
        retry(openTab());
      }}, 'Continue'));
    }}, 'Cancel the other one'));
  }

  // ---- the trip to the bank --------------------------------------------------------------------------------------
  // The tab is opened in the tap itself, before the server has answered, or the browser takes it for a pop-up. It never
  // gets a handle on this page. null: it was blocked, and the sheet's link opens the bank.
  function openTab() {
    const tab = window.open('', '_blank');
    if (tab) {
      tab.opener = null;
      try { tab.document.body.textContent = 'Opening the bank’s page…'; } catch (e) { /* the browser said no: just blank */ }
    }
    return tab;
  }

  // o: {bank, country, renew}. A renewal without a country uses the stored one. failed(error, retry), wanted(): is the
  // sheet that asked still there?
  async function start(o, failed, wanted = () => true, tab = openTab()) {
    const again = (t) => start(o, failed, wanted, t);
    let got;
    try {
      got = await post(`${URL_}/${o.renew ? 'renew' : 'connect'}`, o.renew
        ? {item_id: o.renew, ...(o.country ? {country: o.country, bank: o.bank} : {})} : {bank: o.bank, country: o.country});
      if (!/^https:\/\//.test(got.url)) throw new Error('Enable Banking sent an address the app can’t open.');
    } catch (e) {
      if (tab) tab.close();
      if (got) post(`${URL_}/cancel`, {attempt: got.attempt.id}).catch(() => {});
      failed(e, again);
      return;
    }
    if (!wanted()) {                              // the owner closed the sheet meanwhile: don't leave it waiting
      if (tab) tab.close();
      post(`${URL_}/cancel`, {attempt: got.attempt.id}).catch(() => {});
      return;
    }
    follow(got.attempt, got.url);
    if (tab) tab.location.replace(got.url);
    tripSheet({blocked: !tab});
  }

  function follow(a, url) {
    trip = {id: a.id, bank: a.bank, country: a.country, renew: a.renew, until: a.expires_at, listening: a.listening, url};
    store.set(sessionStorage, TRIP_KEY, a.id);
    watch(trip);
  }
  function drop() {
    trip = null;
    store.set(sessionStorage, TRIP_KEY, null);
  }

  // Ask the server how it stands until the attempt is over, also while its sheet is closed.
  async function watch(t) {
    while (trip === t) {
      await new Promise((r) => { setTimeout(r, 1500); });
      if (trip !== t) return;
      let a;
      try {
        a = (await api(`${URL_}/attempt`, {id: t.id})).attempt;
      } catch (e) {
        if (e.code !== 'restarted') continue;     // offline, or the app is starting: ask again
        a = {status: 'failed', error: e.message};
      }
      if (trip !== t || t.sending) continue;      // the pasted address is being checked: its own answer says it
      if (a.status === 'done') { connected(a); return; }
      if (['failed', 'expired', 'cancelled'].includes(a.status)) { ended(t, a.error); return; }
      if (t.listening && !a.listening) { t.listening = false; if (t.redraw) t.redraw(); }
    }
  }

  function connected(a) {
    const mine = trip && trip.sheet === seq;
    const renewed = trip && trip.renew;
    drop();
    if (mine) closeModal();
    X.loadCounts();
    X.refresh();
    X.syncNow(false, a.item_id);                  // clears the toast, so it goes first
    toast(`${renewed ? 'Renewed' : 'Connected'} ${a.bank}. Syncing ${plural(a.accounts, 'account')}…`, [], {timeout: 8000});
  }

  // The attempt is over and nothing was connected.
  function ended(t, message) {
    const mine = t.sheet === seq;
    drop();
    if (!mine) { toast(message, [{label: 'OK', onclick: hideToast}], {error: true}); return; }
    if (t.fail) { t.fail(message, true); return; }
    const error = h('p', {class: 'formerr', role: 'alert'}, message);
    const more = h('div', {class: 'eb-fix'});
    sheet([head(`Finish connecting ${t.bank}`), error, more, h('div', {class: 'row'}, startAgain(t, error, more),
      h('button', {class: 'btn ghost', type: 'button', onclick: closeModal}, 'Close'))]);
  }

  function startAgain(t, error, more) {
    const btn = h('button', {class: 'btn w', type: 'button', onclick: async () => {
      btn.disabled = true;
      const mine = seq;
      const tab = openTab();
      const stop = () => { if (tab) tab.close(); btn.disabled = false; };
      if (trip === t) {                            // the last attempt first: how it ended may matter at the bank
        let a;
        t.sending = true;                          // watch() leaves the answer to this
        try {
          a = (await post(`${URL_}/cancel`, {attempt: t.id})).attempt;
        } catch (e) {                              // it may still be running, so it isn't forgotten
          stop();
          const says = e.code === 'finishing' ? e.message : 'The app didn’t confirm that the last sign-in was cancelled. Try again.';
          if (t.sheet === seq && t.fail) t.fail(says, true); else toast(says, [{label: 'OK', onclick: hideToast}], {error: true});
          return;
        } finally {
          t.sending = false;
        }
        if (trip !== t) { stop(); return; }        // Cancel was tapped too, and has shown how it ended
        if (a && a.status === 'done') { stop(); connected(a); return; }
        if (a && a.status === 'failed') { stop(); ended(t, a.error); return; }
        drop();
        if (seq !== mine) { stop(); return; }
      }
      await start(t, (e, retry) => {
        if (seq !== mine) return;
        btn.disabled = false;
        problem(e, error, more, retry);
      }, () => seq === mine, tab);
    }}, 'Start again');
    return btn;
  }

  function cancelBtn(t) {
    return h('button', {class: 'btn ghost', type: 'button', onclick: async (e) => {
      e.currentTarget.disabled = true;
      if (trip !== t) { closeModal(); return; }
      try {
        const {attempt} = await post(`${URL_}/cancel`, {attempt: t.id});
        if (trip !== t) return;
        if (attempt && attempt.status === 'done') { connected(attempt); return; }   // the bank was faster
        if (attempt && attempt.status === 'failed') {           // so was the failure, and it may say what to do at the bank
          e.target.disabled = false;
          ended(t, attempt.error);
          return;
        }
        drop();
        closeModal();
      } catch (err) {
        toast(err.message, [], {error: true, timeout: 5000});    // it is being saved right now: the sheet waits on
        e.target.disabled = false;
      }
    }}, 'Cancel');
  }

  const bankLink = (t, cls, text) => (t.url ? h('a', {class: cls, href: t.url, target: '_blank', rel: 'noopener noreferrer'}, text) : null);

  // The computer that runs the app waits; any other device gets the four steps. Only the words differ: the server
  // takes the address both ways, whichever sheet is open.
  function tripSheet({blocked = false, paste = !LOCAL} = {}) {
    const t = trip;
    t.fail = null;
    t.redraw = null;
    if (paste || !t.listening) { pasteSheet(t, blocked); return; }
    t.redraw = () => { if (t.sheet === seq) pasteSheet(t, blocked); };
    t.sheet = sheet([head(`Waiting for ${t.bank}`),
      h('p', {}, 'Sign in and approve on the bank’s page. When you’re done, this window moves on by itself.'),
      h('div', {class: 'eb-wait', role: 'status'}, icon('clock'), `Waiting until ${clock(t.until)}`),
      h('button', {class: 'lnk eb-other', type: 'button', onclick: () => tripSheet({blocked, paste: true})}, icon('chevr'), 'Signing in on another device?'),
      h('div', {class: 'row'}, bankLink(t, `btn eb-open${blocked ? '' : ' ghost'}`, blocked ? 'Open the bank’s page' : 'Open the bank’s page again'), cancelBtn(t))]);
  }

  function pasteSheet(t, blocked) {
    const input = h('input', {id: 'eb-address', type: 'text', inputmode: 'url', autocomplete: 'off', spellcheck: 'false', autocapitalize: 'off',
      maxlength: '4096', placeholder: 'http://127.0.0.1:18765/…', 'aria-describedby': 'eb-error'});
    const error = h('p', {class: 'eb-err', id: 'eb-error', role: 'alert'});
    const more = h('div', {class: 'eb-fix'});
    const field = h('div', {class: 'fld'}, h('label', {for: 'eb-address'}, 'Address of the page that didn’t load'),
      h('div', {class: 'inp code'}, input), error);
    const finish = h('button', {class: 'btn w', type: 'button', onclick: () => send()}, 'Finish connecting');
    const again = startAgain(t, error, more);
    const until = h('p', {class: 'hint'}, `The address works once, until ${clock(t.until)}. Don’t send it to anyone.`);
    const buttons = (restart) => { finish.hidden = until.hidden = restart; again.hidden = !restart; };
    const fail = (message, restart) => {
      error.textContent = message;
      field.classList.add('bad');
      input.setAttribute('aria-invalid', 'true');
      if (restart) input.value = '';
      buttons(restart);
      finish.disabled = false;
      finish.textContent = 'Finish connecting';
    };
    const send = async () => {
      if (t.sending) return;
      const url = input.value.trim();
      if (!url) { fail('Paste the address of the page that didn’t load.', false); input.focus(); return; }
      error.textContent = '';
      fill(more);
      field.classList.remove('bad');
      finish.disabled = true;
      finish.textContent = 'Connecting…';
      t.sending = true;
      try {
        const {attempt} = await post(`${URL_}/finish`, {attempt: t.id, url});
        t.sending = false;
        if (trip === t) connected(attempt);
      } catch (e) {
        t.sending = false;
        // Only the app's own 409 says the attempt is over. After anything else, a gateway's 409 too, watch() asks on.
        const over = e.status === 409 && OVER.includes(e.code);
        if (over && trip === t) drop();
        if (t.sheet === seq) fail(e.message || 'The app didn’t answer.', over || e.code === 'used');
        else if (over) toast(e.message, [{label: 'OK', onclick: hideToast}], {error: true});
      }
    };
    input.addEventListener('input', () => { if (finish.hidden && trip === t && input.value) buttons(false); });
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !finish.hidden) { e.preventDefault(); send(); } });
    buttons(false);
    t.fail = fail;
    t.sheet = sheet([head(`Finish connecting ${t.bank}`),
      h('p', {}, LOCAL && !t.listening ? 'This computer can’t listen for the bank right now. Paste the address instead.'
        : 'One extra step, because the app runs on another computer.'),
      steps([
        [h('b', {}, 'Sign in at the bank and approve'), bankLink(t, 'lnk', blocked ? 'Open the bank’s page' : 'Open the bank’s page again')],
        [h('b', {}, 'Wait for a page that won’t load'),
          h('span', {}, 'That’s expected, and the approval still worked. Leave that page open.'),
          h('div', {class: 'eb-pic', 'aria-hidden': 'true'}, h('div', {class: 'eb-bar'}, icon('globe'), h('span', {}, '127.0.0.1:18765/enablebanking/…')),
            h('div', {class: 'eb-gone'}, 'This site can’t be reached'))],
        [h('b', {}, 'Copy that page’s whole address'), h('span', {}, 'Tap the address bar, select all, and copy.')],
        [h('b', {}, 'Paste it here')],
      ]), field,
      until, more, h('div', {class: 'row'}, finish, again, cancelBtn(t))], {focus: blocked ? null : input});
  }

  // A phone may drop this page while the owner is at the bank. Its next load picks the attempt up again.
  (async () => {
    const id = store.get(sessionStorage, TRIP_KEY);
    if (!id) return;
    const a = await api(`${URL_}/attempt`, {id}).then((r) => r.attempt, (e) => (e.code === 'restarted' ? {status: 'failed', error: e.message} : null));
    if (!a || trip) return;
    if (a.status === 'waiting' || a.status === 'finishing') {
      follow(a, null);
      await X.ensureAccounts().catch(() => {});   // the page behind the sheet is drawn first
      if (trip && trip.id === a.id && !document.getElementById('modal').classList.contains('on')) tripSheet();
      return;
    }
    store.set(sessionStorage, TRIP_KEY, null);
    if (a.status !== 'done' && a.error) toast(a.error, [{label: 'OK', onclick: hideToast}], {error: true});
  })();

  // ---- the connection's row --------------------------------------------------------------------------------------
  const nameOf = (it) => it.connection_label || it.institution_name;
  const dayOf = (iso) => { const d = new Date(iso); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };

  // Within SOON_DAYS the year says nothing, and in late December it pushed the row onto a third line.
  const soonDay = (iso) => new Date(`${iso}T12:00:00`).toLocaleDateString(document.documentElement.dataset.locale || 'en-US', {month: 'short', day: 'numeric'});

  const isPast = (it) => Boolean(it.consent_until) && new Date(it.consent_until) <= new Date();
  const untilText = (it) => (it.consent_until ? `Consent ${isPast(it) ? 'ended' : 'until'} ${fmtDate(dayOf(it.consent_until))}` : null);

  // One short line, no longer than the other banks': the card is only 227 px wide in a 1200 px window. The dots have the
  // consent's date.
  function stateOf(it) {
    const until = it.consent_until ? dayOf(it.consent_until) : null;
    if (it.status === 'login_required' || isPast(it)) return {tone: 'bad', ended: true, text: 'Consent ended'};
    const left = until ? daysFrom(until, todayISO()) : null;
    if (left != null && left <= SOON_DAYS) return {tone: 'warn', renew: true, text: left < 1 ? 'Consent ends today' : `Renew by ${soonDay(until)}`};
    if (it.error_message) return {tone: 'warn', bad: true, text: it.error_message};
    return {text: `Synced ${it.last_sync_at ? syncLabel(it.last_sync_at) : 'never'}`};
  }

  // The same row as a Plaid or SimpleFIN bank's (app.js, connectionsCard): its icon, a name, one short line, one button.
  // The dots after the name (where an account's row has its details button) hold what those banks don't have: how long the
  // consent lasts, and Disconnect.
  X.enableBankingRow = (it) => {
    const name = nameOf(it);
    const gone = Boolean(it.removed_at);
    const st = gone ? {text: 'Disconnected'} : stateOf(it);
    return h('div', {class: `conn eb-conn${gone ? ' removed' : ''}`}, ia(name, 's', gone ? null : st.ended || st.bad ? 'bad' : 'ok', it.institution_id),
      h('span', {class: 'grow'}, h('b', {class: 'nmrow', title: name}, h('span', {class: 'nm'}, instShort(name)), gone ? null : moreBtn(it)), h('span', {class: st.tone ? `eb-${st.tone}` : null}, st.text)),
      gone ? null : st.ended || st.renew
        ? h('button', {class: st.ended ? 'rc' : 'btn sm ghost upd', type: 'button', 'aria-label': `Renew consent for ${name}`, onclick: () => X.renewBank(it)}, 'Renew')
        : h('button', {class: 'btn sm ghost upd', type: 'button', 'aria-label': `Update ${name}`, onclick: () => X.syncNow(false, it.item_id)}, 'Update'));
  };

  // Renew consent and Disconnect, behind the dots. Placed once under the button, so it closes when the page moves.
  let closeMenu = null;
  function moreBtn(it) {
    const btn = h('button', {class: 'eb-more', type: 'button', 'aria-label': `More for ${nameOf(it)}`, 'aria-haspopup': 'menu', 'aria-expanded': 'false'}, icon('dots'));
    const open = (last) => {
      if (closeMenu) closeMenu(false);
      const item = (text, run, cls = '') => h('button', {class: `eb-item${cls}`, type: 'button', role: 'menuitem', tabindex: '-1',
        onclick: () => { close(true); run(); }}, text);
      const until = untilText(it);
      const menu = h('div', {class: 'eb-menu', role: 'menu', 'aria-label': [nameOf(it), 'Enable Banking', until].filter(Boolean).join(', ')},
        h('div', {class: 'eb-about', 'aria-hidden': 'true'}, 'Enable Banking', until ? h('span', {}, until) : null), item('Rename', () => renameConnection(it)),
        item('Renew consent', () => X.renewBank(it)),
        item('Disconnect', () => askDisconnect(it), ' eb-red'));
      document.body.append(menu);
      const at = btn.getBoundingClientRect();
      const box = menu.getBoundingClientRect();
      const bar = document.querySelector('.tabbar');
      const floor = innerHeight - (bar ? bar.getBoundingClientRect().height : 0) - 8;
      menu.style.left = `${Math.max(8, Math.min(at.left, innerWidth - 8 - box.width))}px`;
      menu.style.top = `${at.bottom + 6 + box.height > floor ? at.top - 6 - box.height : at.bottom + 6}px`;
      btn.setAttribute('aria-expanded', 'true');
      const outside = (e) => { if (!menu.contains(e.target) && !btn.contains(e.target)) close(false); };
      const stop = window.HFPopClose.watch({root: menu, trigger: btn, close: (focus) => close(focus)});
      const close = (focus) => {
        if (closeMenu !== close) return;
        closeMenu = null;
        stop();
        document.removeEventListener('pointerdown', outside, true);
        menu.remove();
        btn.setAttribute('aria-expanded', 'false');
        if (focus) window.HFPopClose.focus(btn);
      };
      closeMenu = close;
      document.addEventListener('pointerdown', outside, true);
      const items = [...menu.querySelectorAll('.eb-item')];
      menu.addEventListener('keydown', (e) => {
        const i = items.indexOf(document.activeElement);
        const to = {ArrowDown: (i + 1) % items.length, ArrowUp: (i - 1 + items.length) % items.length, Home: 0, End: items.length - 1}[e.key];
        if (to != null) { e.preventDefault(); items[to].focus(); }
        else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(true); }
        else if (e.key === 'Tab') close(true);
      });
      items[last ? items.length - 1 : 0].focus();
    };
    btn.addEventListener('click', () => { if (btn.getAttribute('aria-expanded') === 'true') closeMenu(true); else open(false); });
    btn.addEventListener('keydown', (e) => { if (['ArrowDown', 'ArrowUp'].includes(e.key)) { e.preventDefault(); open(e.key === 'ArrowUp'); } });
    return btn;
  }

  X.renewBank = (it) => {
    if (trip) { tripSheet(); return; }
    const pick = () => pickBank({renew: {item_id: it.item_id, bank: nameOf(it)}});
    if (!it.consent_country) { pick(); return; }
    start({bank: nameOf(it), renew: it.item_id}, (e, retry) => {
      if (e.code === 'pick') { pick(); return; }
      const error = formError();
      const more = h('div', {class: 'eb-fix'});
      sheet([head(`Renew ${nameOf(it)}`), error, more, h('div', {class: 'row'}, h('button', {class: 'btn ghost', type: 'button', onclick: closeModal}, 'Close'))], {narrow: true});
      problem(e, error, more, retry);
    });
  };

  function askDisconnect(it) {
    const name = nameOf(it);
    const n = (it.accounts || []).length;
    const error = formError();
    const go = h('button', {class: 'btn danger', type: 'button', onclick: async () => {
      go.disabled = true;
      error.textContent = '';
      try {
        const out = await post(`${URL_}/disconnect`, {item_id: it.item_id});
        closeModal();
        X.loadCounts();
        X.refresh();
        toast(out.message, [{label: 'OK', onclick: hideToast}]);      // it always says what to check at the bank
      } catch (e) {
        error.textContent = e.message;
        go.disabled = false;
      }
    }}, 'Disconnect');
    const cancel = h('button', {class: 'btn ghost', type: 'button', onclick: closeModal}, 'Cancel');
    sheet([head(`Disconnect ${name}?`),
      h('p', {}, n === 1 ? 'Its account stops counting in your totals. Its history stays here.'
        : `Its ${n ? `${n} ` : ''}accounts stop counting in your totals. Their history stays here.`),
      it.closes_at_bank ? h('p', {}, 'The app also asks Enable Banking to close its access at the bank.')
        : h('div', {class: 'eb-warnbox'}, icon('alert'), h('span', {}, 'The app has no stored session ID for this connection, so it can’t close its access at the bank. '
          + 'After you disconnect, end the consent on the bank’s website or app.')),
      error, h('div', {class: 'row'}, go, cancel)], {narrow: true, focus: cancel});
  }
});
