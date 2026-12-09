(window.HF_EXT = window.HF_EXT || []).push((X) => {
  'use strict';
  X.enableBankingRow = (item) => {
    const name = item.connection_label || item.institution_name;
    const expired = item.status === 'login_required';
    const detail = expired ? 'Renew consent with finance enablebanking connect'
      : item.error_message || (item.last_sync_at ? 'Synced ' + X.syncLabel(item.last_sync_at) : 'Ready to sync');
    return X.h('div', {class: 'conn'}, X.ia(name, 's', (expired || item.error_message) ? 'bad' : 'ok'),
      X.h('span', {class: 'grow'}, X.h('b', {}, name, X.tag('Enable Banking', 'sf', 'Read-only account access')),
        X.h('span', {}, detail)),
      expired ? null : X.h('button', {class: 'btn sm ghost', type: 'button',
        onclick: () => X.syncNow(false, item.item_id)}, 'Update'));
  };
});
