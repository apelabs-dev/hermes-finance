/* Which accounts count in the totals (#47): Settings' "Accounts in totals" card and its sheet, the "2 accounts left out"
 * line under a page's figure, and the line over a hidden account's payments on Transactions.
 *
 * GET /api/accounts/visibility answers {accounts: [{id, name, mask, institution, state, left_out, ...}], counts}; a state
 * is counted, hidden (the owner's choice) or duplicate (the SimpleFIN / Plaid copy that doesn't count, which only the
 * duplicate review changes). left_out: the SECTIONS a counted account is left out of. */
(window.HF_EXT = window.HF_EXT || []).push((X) => {
  'use strict';
  const {h, fill, icon, card, api, post, toast, plural, RGB, ia, S, KIND, SUBTYPE, HOOKS, msgBox, openSheet, closeModal, closeBtn} = X;
  let LAST = null;     // the newest answer: a page redrawn has its line at once
  let ASKED = null;    // the request on its way, shared by everything on the page
  let SHOW = false;    // "Change in Settings" was pressed: Settings opens on the card

  function load() {
    if (!ASKED) {
      ASKED = api('/api/accounts/visibility').then((d) => { LAST = d; return d; }).finally(() => { ASKED = null; });
    }
    return ASKED;
  }
  const find = (id) => ((LAST && LAST.accounts) || []).find((a) => a.id === id);
  // visibility.SECTIONS, in its order
  const SECTIONS = [['networth_custom', 'Net worth (Custom)'], ['spending', 'Spending', 'Reports and the forecast follow it'],
    ['budgets', 'Budgets'], ['bills', 'Bills'], ['goals', 'Goals'], ['investments', 'Investments & debt'], ['transactions', 'Transactions list']];
  // the name a page's line gives itself -> its section. Net worth's line is about both views, so only what's hidden
  // everywhere; Custom says its own count over the figure.
  const SECTION_OF = {Budgets: 'budgets', Spending: 'spending', Bills: 'bills', Goals: 'goals', 'Investments & debt': 'investments',
    Transactions: 'transactions'};
  // "Spending", "Spending or Budgets", "Spending, Budgets or Bills"
  const listed = (keys, word) => {
    const names = SECTIONS.filter(([k]) => keys.includes(k)).map(([, name]) => name);
    return names.length < 2 ? names.join('') : `${names.slice(0, -1).join(', ')} ${word} ${names[names.length - 1]}`;
  };
  // which group of the card, and which choice in the sheet
  const placeOf = (a) => (a.state === 'counted' && a.left_out.length ? 'some' : a.state);
  // what the figure on a page leaves out: the accounts of that section first, then the hidden ones
  const leftOf = (section) => {
    const all = (LAST && LAST.accounts) || [];
    return [...all.filter((a) => a.state === 'counted' && a.left_out.includes(SECTION_OF[section])), ...all.filter((a) => a.state === 'hidden')];
  };
  const cap = (s) => (s ? s[0].toUpperCase() + s.slice(1) : '');
  const kindOf = (a) => SUBTYPE[a.subtype] || cap(a.subtype) || (KIND[a.kind] && KIND[a.kind].label) || cap(a.kind).replace(/_/g, ' ');
  const about = (a) => [kindOf(a), a.institution].filter(Boolean).join(' · ');
  // a bank's tile; an account added by hand with no bank (a car, a house) has its kind's icon, as on Accounts
  const logo = (a) => (a.institution || !KIND[a.kind] ? ia(a.institution || a.name, 's', null, a.institution_id)
    : X.ibadge(KIND[a.kind].i, KIND[a.kind].c, 's'));
  const nameLine = (a) => h('b', {class: 'nmrow'}, h('span', {class: 'nm', title: a.name}, a.name),
    a.mask ? h('span', {class: 'mk dim'}, `••${a.mask}`) : null);

  function toSettings() {
    SHOW = true;
    closeModal();
    location.hash = '#/settings';
  }

  // ---- Settings: the card -------------------------------------------------------------------------------------------
  function accountRow(a) {
    return h('button', {class: `li actrow${a.state === 'hidden' ? ' actoff' : ''}`, type: 'button', dataset: {account: a.id}, onclick: () => accountSheet(a)},
      logo(a), h('span', {class: 'grow'}, nameLine(a), h('span', {class: 'actsub'},
        placeOf(a) === 'some' ? `Not in ${listed(a.left_out, 'or')}` : about(a))), icon('chevr'));
  }

  function duplicateRow(a) {
    const mine = a.pair && a.pair.plaid === a.id ? 'Plaid' : 'SimpleFIN';
    const other = mine === 'Plaid' ? 'SimpleFIN' : 'Plaid';
    const of = a.duplicate_of;
    const why = !of ? 'Another copy of it already counts.'
      : of.hidden ? `${mine} copy. The ${other} one is hidden, so neither counts.` : `${mine} copy. The ${other} one already counts.`;
    return h('div', {class: 'li actrow', dataset: {account: a.id}}, logo(a),
      h('span', {class: 'grow'}, nameLine(a), h('span', {class: 'actsub'}, why)),
      a.pair ? h('button', {class: 'btn sm ghost', type: 'button', 'aria-label': `Review ${a.name}`,
        onclick: () => X.simplefin.openDuplicates([a.pair])}, 'Review') : null);
  }

  const GROUPS = [['hidden', 'Hidden everywhere', 'eye-off', accountRow], ['some', 'Left out of some sections', 'layers', accountRow],
    ['duplicate', 'Duplicate', 'copy', duplicateRow], ['counted', 'Counted everywhere', 'check', accountRow]];

  function draw(el, d) {
    const groups = d ? GROUPS.map(([state, title, ic, row]) => {
      const list = d.accounts.filter((a) => placeOf(a) === state);
      return list.length ? h('div', {class: 'actgroup', dataset: {state}},
        h('div', {class: 'gh'}, icon(ic), `${title} · ${list.length}`, h('span', {class: 'ln'})), list.map(row)) : null;
    }).filter(Boolean) : null;
    fill(el, h('p', {class: 'sub actlead'}, 'Every account counts in your totals unless you change it here.'),
      !d ? h('p', {class: 'nc bad'}, 'Could not load your accounts. Reload the page to try again.')
        : groups.length ? groups : msgBox('No accounts yet', 'Connect a bank or add an account, and it shows up here.'));
  }

  X.accountTotalsCard = (d) => {
    const body = h('div', {class: 'actbody'});
    const el = card({cls: 'sc actcard', title: 'Accounts in totals', icon: 'wallet', rgb: RGB.ok}, body);
    draw(body, d);
    if (SHOW) {
      SHOW = false;
      el.tabIndex = -1;
      requestAnimationFrame(() => { el.scrollIntoView({block: 'start'}); el.focus({preventScroll: true}); });
    }
    return el;
  };

  // ---- one account's sheet ------------------------------------------------------------------------------------------
  function accountSheet(a) {
    let want = placeOf(a);
    const out = new Set(a.left_out);   // the switches that are off
    const box = h('div', {class: 'choices sm', role: 'radiogroup', 'aria-label': `${a.name} in your totals`});
    const err = h('p', {class: 'ferr', role: 'alert'});
    const OPTIONS = [['counted', 'Count everywhere', 'In every total and report.'],
      ['some', 'Leave out of some sections', 'It still counts everywhere else.'],
      ['hidden', 'Hide everywhere', 'Not in any total, report or agent answer. It keeps syncing. Find its payments with the account filter on Transactions.']];
    // on = it counts there. Net worth never counts an account of another kind, so that one has no switch for Custom.
    const rows = SECTIONS.filter(([key]) => key !== 'networth_custom' || a.group !== 'other').map(([key, name, sub]) => {
      const b = h('button', {class: 'tgl', type: 'button', role: 'switch', 'aria-checked': String(!out.has(key)), 'aria-label': name,
        dataset: {section: key}, onclick: () => {
          if (out.has(key)) out.delete(key); else out.add(key);
          b.setAttribute('aria-checked', String(!out.has(key)));
        }}, h('i'));
      return h('div', {class: 'srow tight'}, h('span', {class: 'grow'}, h('b', {}, name), sub ? h('span', {}, sub) : null), b);
    });
    const sections = h('div', {class: 'actsecs', role: 'group', 'aria-label': 'Counts in'},
      h('div', {class: 'gh'}, 'Counts in', h('span', {class: 'ln'})), rows);
    const paint = () => {
      box.querySelectorAll('[role=radio]').forEach((b) => {
        const on = b.dataset.want === want;
        b.classList.toggle('on', on);
        b.setAttribute('aria-checked', String(on));
        b.tabIndex = on ? 0 : -1;
      });
      sections.hidden = want !== 'some';
    };
    const pick = (value) => { want = value; paint(); };
    fill(box, OPTIONS.map(([value, title, text]) => [h('button', {class: 'choice', type: 'button', role: 'radio', dataset: {want: value},
      onclick: () => pick(value)}, h('span', {class: 'rad'}), h('span', {class: 'grow'}, h('b', {}, title), h('span', {}, text))),
    value === 'some' ? sections : null]));
    box.addEventListener('keydown', (e) => {
      const step = {ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1}[e.key];
      if (!step || e.target.getAttribute('role') !== 'radio') return;   // not from a section's switch
      e.preventDefault();
      const at = OPTIONS.findIndex(([value]) => value === want);
      pick(OPTIONS[(at + step + OPTIONS.length) % OPTIONS.length][0]);
      box.querySelector('[role=radio][aria-checked=true]').focus();
    });
    paint();
    const save = h('button', {class: 'btn w', type: 'button', onclick: async () => {
      const left = want === 'some' ? SECTIONS.map(([key]) => key).filter((key) => out.has(key)) : [];   // every switch on = Count everywhere
      if (want === 'hidden' ? a.state === 'hidden' : a.state === 'counted' && String(left) === String(a.left_out)) { closeModal(); return; }
      save.disabled = true;
      err.textContent = '';
      try {
        LAST = await post('/api/accounts/visibility', want === 'hidden' ? {id: a.id, state: 'hidden'} : {id: a.id, state: 'counted', left_out: left});
      } catch (e) {
        save.disabled = false;
        err.textContent = `Not saved: ${e.message}`;
        return;
      }
      closeModal();
      // the card in place, with the account in view in its new group; then the sidebar's figures and badges
      const body = document.querySelector('#page .actbody');
      if (body) {
        draw(body, LAST);
        const row = [...body.querySelectorAll('button.actrow')].find((el) => el.dataset.account === a.id);
        if (row) row.focus();
      }
      S.debt = null;
      X.loadAccounts().catch(() => {});
      X.loadCounts();
      toast([h('b', {}, a.name), want === 'hidden' ? ' is hidden from every total.'
        : left.length ? ` is left out of ${listed(left, 'and')}.` : ' counts in your totals again.'], [], {timeout: 3500});
    }}, 'Save');
    openSheet([h('div', {class: 'shd'}, logo(a), h('h2', {id: 'sheet-title'}, a.name), closeBtn()),
      h('p', {}, `${about(a)}${a.mask ? ` ••${a.mask}` : ''}`), box, err,
      h('div', {class: 'row'}, save, h('button', {class: 'btn ghost', type: 'button', onclick: closeModal}, 'Cancel'))],
    {narrow: true, focus: box.querySelector('[role=radio][aria-checked=true]')});
  }

  // ---- "2 accounts left out", the last line under a page's figure -----------------------------------------------------
  function leftSheet(section) {
    const left = leftOf(section);
    const where = section === 'Transactions' ? 'list' : 'number';
    openSheet([h('div', {class: 'shd'}, h('h2', {id: 'sheet-title'}, `Left out of ${section}`), closeBtn()),
      h('p', {}, left.length === 1 ? `This account isn’t in this ${where}.` : `These ${left.length} accounts aren’t in this ${where}.`),
      h('div', {class: 'actleft'}, left.map((a) => h('div', {class: 'li actrow'}, logo(a),
        h('span', {class: 'grow'}, nameLine(a), h('span', {class: 'actsub'},
          a.state === 'hidden' ? 'Hidden everywhere' : `Left out of ${section}`))))),
      h('div', {class: 'row'}, h('button', {class: 'btn w', type: 'button', onclick: toSettings}, 'Change in Settings'),
        h('button', {class: 'btn ghost', type: 'button', onclick: closeModal}, 'Close'))], {narrow: true});
  }

  HOOKS.leftNote = (section) => {
    const el = h('div', {class: 'actout', hidden: true});
    let shown = 0;
    const paint = () => {
      const n = leftOf(section).length;
      if (n === shown) return;   // the same line: nothing moves
      shown = n;
      el.hidden = !n;
      fill(el, n ? h('button', {class: 'lnk', type: 'button', 'aria-haspopup': 'dialog', onclick: () => leftSheet(section)},
        icon('eye-off'), `${plural(n, 'account')} left out`) : null);
    };
    if (LAST) paint();
    load().then(paint).catch(() => {});   // no answer: no line, the page's own figures are unaffected
    return el;
  };

  // ---- Transactions: an account that isn't in the list, picked in the filter -------------------------------------------
  const loaded = HOOKS.txLoaded;
  HOOKS.txLoaded = (d) => {
    loaded(d);
    const at = document.querySelector('#page .rgnote');
    if (!at) return;
    const old = document.querySelector('#page .acthid');
    if (old) old.remove();
    const n = (d.hidden_accounts || []).length;
    const off = d.left_out_accounts || [];
    const out = document.querySelector('#page .txleft');
    if (out) out.classList.toggle('actgone', n + off.length > 0);   // "left out" isn't so for the account on screen
    if (!n && !off.length) return;
    const only = n === X.TX.filters.account.length;
    const text = !n ? `${off.map((a) => a.name).join(' and ')} ${off.length === 1 ? 'is left out of this list, so its payments show only when you pick it. '
      : 'are left out of this list, so their payments show only when you pick them. '}`
      : n === 1 && only ? 'This account is hidden, so these payments aren’t in any total. '
      : only ? 'These accounts are hidden, so these payments aren’t in any total. '
        : `${d.hidden_accounts.map((a) => a.name).join(' and ')} ${n === 1 ? 'is hidden, so its' : 'are hidden, so their'} payments aren’t in any other total. `;
    at.before(h('div', {class: 'acthid', role: 'status'}, icon('eye-off'),
      h('span', {}, text, h('button', {class: 'lnk', type: 'button', onclick: toSettings}, 'Change'))));
  };

  X.accountTotals = {load, find, open: toSettings, name: (id) => (find(id) || {}).name || 'an account', logo};
});
