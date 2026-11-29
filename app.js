// Renders one dashboard from /api/data/<dash>. Every value is set with textContent; nothing from the data becomes HTML.
(() => {
  const root = document.getElementById('dash');
  if (!root) return;
  const dash = root.dataset.dash;
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const int = new Intl.NumberFormat('en-US');
  const fmt = (v, kind) => {
    if (v == null) return '—';
    if (kind === 'sar') return 'SAR ' + (Math.abs(v) >= 1e6 ? (v / 1e6).toFixed(2) + 'M' : Math.abs(v) >= 1e4 ? (v / 1e3).toFixed(1) + 'K' : int.format(Math.round(v)));
    if (kind === 'pct') return v + '%';
    if (kind === 'hours') return v < 1 ? Math.round(v * 60) + ' min' : v < 48 ? v.toFixed(1) + ' h' : (v / 24).toFixed(1) + ' days';
    return typeof v === 'number' ? int.format(v) : String(v);
  };
  const toneClass = (t) => 'c-' + (t || 'slate');

  const params = new URLSearchParams(location.search);
  let section = (location.hash || '').slice(1);
  let timer = null;

  async function load() {
    const res = await fetch(`/api/data/${encodeURIComponent(dash)}?${params}`, { credentials: 'same-origin' });
    if (res.status === 401) { location.href = '/login?next=' + encodeURIComponent(location.pathname); return; }
    const data = await res.json().catch(() => ({ error: 'The server sent an answer the page can’t read.' }));
    if (!res.ok) {
      $('summary').replaceChildren(el('span', 'skel', data.error || 'This dashboard didn’t load.'));
      if (res.status === 503) { clearTimeout(timer); timer = setTimeout(load, 15000); }
      return;
    }
    render(data);
  }

  function render(d) {
    // filters
    const box = $('filters');
    box.replaceChildren(...d.filters.map((f) => {
      const lab = el('label');
      lab.append(el('span', 'sr', f.label));
      const sel = el('select');
      sel.setAttribute('aria-label', f.label);
      for (const [v, t] of f.options) sel.append(new Option(t, v));
      sel.value = f.value || '';
      if (sel.value !== (f.options[0] || [''])[0]) sel.classList.add('set');
      sel.addEventListener('change', () => {
        if (sel.value) params.set(f.key, sel.value); else params.delete(f.key);
        history.replaceState(null, '', `${location.pathname}?${params}${location.hash}`);
        load();
      });
      lab.append(sel);
      return lab;
    }));

    // summary
    $('summary').replaceChildren(...d.summary.map((s) => (s.kind === 't' ? document.createTextNode(s.text) : el('b', null, s.kind === 'n' ? fmt(s.text) : s.text))));

    // sync line
    const st = d.status || {};
    const sync = $('sync');
    sync.classList.toggle('err', !!st.error);
    sync.textContent = (st.synced_at ? `Data from HubSpot, pulled ${ago(st.synced_at)}.` : '') + (st.busy ? ' A new pull is running.' : '') + (st.error ? ` The last pull failed: ${st.error}` : '');

    // sections and sidebar tabs
    const ids = d.sections.map((s) => s.id);
    if (!ids.includes(section)) section = ids[0];
    const tabs = $('tabs');
    tabs.hidden = d.sections.length < 2;
    tabs.replaceChildren(el('p', 'navlabel', 'Reports'), ...d.sections.map((s) => {
      const b = el('button', s.id === section ? 'on' : '', s.title);
      b.type = 'button';
      if (s.id === section) b.setAttribute('aria-current', 'page');
      b.addEventListener('click', () => { section = s.id; history.replaceState(null, '', `${location.pathname}?${params}#${s.id}`); render(d); });
      return b;
    }));
    $('sections').replaceChildren(...d.sections.map((s) => {
      const sec = el('section', 'section');
      sec.id = 'sec-' + s.id;
      sec.hidden = s.id !== section;
      let grid = null;
      for (const b of s.blocks) {
        if (b.type === 'tiles') { grid = null; sec.append(el('h2', 'blocktitle', b.title), tiles(b.tiles)); continue; }
        const card = b.type === 'table' ? table(b) : b.type === 'stack' ? stack(b) : bars(b);
        if (b.type === 'table') { grid = null; sec.append(card); continue; }
        if (!grid) { grid = el('div', 'grid'); sec.append(grid); }
        grid.append(card);
      }
      return sec;
    }));

    // notes
    const notes = $('notes');
    notes.hidden = !d.notes || !d.notes.length;
    notes.querySelector('ul').replaceChildren(...(d.notes || []).map((n) => el('li', null, n)));

    if (st.busy) { clearTimeout(timer); timer = setTimeout(load, 20000); }
  }

  function tiles(list) {
    const g = el('div', 'tiles');
    for (const t of list) {
      const c = el('div', 'tile' + (t.tone ? ' ' + t.tone : ''));
      c.append(el('span', null, t.label), el('b', null, fmt(t.value, t.fmt)));
      if (t.note) c.append(el('small', null, t.note));
      g.append(c);
    }
    return g;
  }

  function legend(items) {
    const l = el('div', 'legend');
    for (const [, label, tone] of items) { const s = el('span'); s.append(el('i', 'sw ' + toneClass(tone)), document.createTextNode(label)); l.append(s); }
    return l;
  }

  function stack(b) {
    const card = el('div', 'card');
    card.append(el('h3', null, b.title), legend(b.legend));
    const list = el('div', 'hbars');
    const max = Math.max(1, ...b.rows.map((r) => r.total));
    for (const r of b.rows) {
      const row = el('div', 'hrow');
      const name = el('span', null, r.label); name.title = r.label;
      const wrap = el('span'); const track = el('span', 'track');
      track.style.width = (100 * r.total / max) + '%';
      r.parts.forEach((v, i) => {
        if (!v) return;
        const seg = el('i', toneClass(b.legend[i][2]));
        seg.style.width = (100 * v / r.total) + '%';
        seg.title = `${b.legend[i][1]}: ${fmt(v)}`;
        track.append(seg);
      });
      wrap.append(track);
      row.append(name, wrap, el('b', null, fmt(r.total)));
      list.append(row);
    }
    if (!b.rows.length) list.append(el('p', 'empty-msg', 'Nothing matches these filters.'));
    card.append(list);
    return card;
  }

  function bars(b) {
    const card = el('div', 'card');
    card.append(el('h3', null, b.title));
    const list = el('div', 'hbars');
    const rows = b.rows.slice(0, 20);
    const max = Math.max(1, ...rows.map((r) => r.value));
    for (const r of rows) {
      const row = el('div', 'hrow');
      const name = el('span', null, r.label); name.title = r.label;
      const wrap = el('span'); const track = el('span', 'track'); const bar = el('i', toneClass(b.tone || 'slate'));
      bar.style.width = '100%'; track.style.width = (100 * r.value / max) + '%';
      track.append(bar); wrap.append(track);
      row.append(name, wrap, el('b', null, fmt(r.value)));
      list.append(row);
    }
    if (!rows.length) list.append(el('p', 'empty-msg', 'Nothing matches these filters.'));
    card.append(list);
    return card;
  }

  function table(b) {
    const card = el('div', 'card');
    card.append(el('h3', null, b.title));
    const wrap = el('div', 'tablewrap'); const t = el('table', 'table');
    const hr = el('tr');
    for (const [, label, kind] of b.columns) hr.append(el('th', kind ? 'n' : null, label));
    const thead = el('thead'); thead.append(hr);
    const tbody = el('tbody');
    for (const r of b.rows) {
      const tr = el('tr');
      for (const [key, , kind] of b.columns) tr.append(el('td', kind ? 'n' : null, fmt(r[key], kind)));
      tbody.append(tr);
    }
    if (!b.rows.length) { const tr = el('tr'); const td = el('td', 'muted', 'Nothing matches these filters.'); td.colSpan = b.columns.length; tr.append(td); tbody.append(tr); }
    t.append(thead, tbody); wrap.append(t); card.append(wrap);
    return card;
  }

  function ago(ms) {
    const m = Math.round((Date.now() - ms) / 60000);
    if (m < 1) return 'just now';
    if (m < 60) return `${m} min ago`;
    const h = Math.round(m / 60);
    return h < 48 ? `${h} h ago` : new Date(ms).toLocaleString();
  }

  load();
})();
