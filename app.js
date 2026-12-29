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

  // A number that opens the list of records behind it.
  function num(tag, cls, value, kind, spec, title) {
    // amounts aren’t counts, so they open a list only where the report says so (TPV lists its accounts)
    if (!spec || !value || (kind === 'sar' && !spec.tpv) || kind === 'hours') return el(tag, cls, fmt(value, kind));
    const b = el('button', 'num' + (cls ? ' ' + cls : ''), fmt(value, kind));
    b.type = 'button';
    b.title = 'Show these records';
    b.addEventListener('click', () => openList(spec, title, kind === 'sar' ? null : value));
    if (tag === 'b') { const w = el('b', cls); w.append(b); b.className = 'num'; return w; }
    return b;
  }

  const params = new URLSearchParams(location.search);
  let section = (location.hash || '').slice(1);
  let jumpTo = null;            // a report to scroll to after the next load (Show more)
  const openFolds = new Set();  // report tables the user has opened stay open when filters change
  let timer = null;

  async function load() {
    const q = new URLSearchParams(params);
    if (section) q.set('_tab', section);   // reports with many tabs build only the one being viewed
    $('summary').classList.add('loading');
    const res = await fetch(`/api/data/${encodeURIComponent(dash)}?${q}`, { credentials: 'same-origin' });
    $('summary').classList.remove('loading');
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
    const ids0 = d.sections.map((s) => s.id);
    const current = ids0.includes(section) ? section : ids0[0];
    box.replaceChildren(...d.filters.filter((f) => (!f.tabs || f.tabs.includes(current)) && !(f.hide_tabs || []).includes(current)).map(filterEl));

    // summary
    const sumParts = (d.summary_by_tab && d.summary_by_tab[current]) || d.summary;
    $('summary').replaceChildren(...sumParts.map((s) => (s.kind === 't' ? document.createTextNode(s.text) : el('b', null, s.kind === 'n' ? fmt(s.text) : s.text))));

    // sync line
    const st = d.status || {};
    const sync = $('sync');
    // Pull status lives in the admin panel; the dashboards stay clean.
    sync.textContent = '';
    sync.hidden = true;

    // sections and sidebar tabs
    const ids = d.sections.map((s) => s.id);
    if (d.active) section = d.active;
    if (!ids.includes(section)) section = ids[0];
    const tabs = $('tabs');
    tabs.hidden = d.sections.length < 2;
    tabs.replaceChildren(el('p', 'navlabel', 'Reports'), ...d.sections.map((s) => {
      const b = el('button', s.id === section ? 'on' : '', s.title);
      b.type = 'button';
      if (s.id === section) b.setAttribute('aria-current', 'page');
      b.addEventListener('click', () => {
        section = s.id;
        history.replaceState(null, '', `${location.pathname}?${params}#${s.id}`);
        if (s.lazy) { $('summary').replaceChildren(el('span', 'skel', `Loading ${s.title}…`)); load(); } else render(d);
      });
      return b;
    }));
    $('sections').replaceChildren(...d.sections.map((s) => {
      const sec = el('section', 'section');
      sec.id = 'sec-' + s.id;
      sec.hidden = s.id !== section;
      renderBlocks(sec, s.blocks);
      return sec;
    }));

    // notes
    const notes = $('notes');
    notes.hidden = !d.notes || !d.notes.length;
    notes.querySelector('ul').replaceChildren(...(d.notes || []).map((n) => el('li', null, n)));

    if (jumpTo) {
      const t = document.getElementById(jumpTo);
      jumpTo = null;
      if (t) {
        const det = t.querySelector('details.fold');
        if (det && !det.open) det.open = true;
        requestAnimationFrame(() => t.scrollIntoView({ behavior: 'smooth', block: 'start' }));
      }
    }
    if (st.busy) { clearTimeout(timer); timer = setTimeout(load, 20000); }
  }

  // One filter control: multi-select, single select, or a date select with a custom range.
  function filterEl(f) {
      if (f.multi) return multiFilter(f);

      const lab = el('label');
      lab.append(el('span', 'sr', f.label));
      const sel = el('select');
      sel.setAttribute('aria-label', f.label);
      for (const [v, t] of f.options) sel.append(new Option(t, v));
      sel.value = f.value || '';
      const allValue = f.date ? (f.options[f.options.length - 1] || [''])[0] : (f.options[0] || [''])[0];
      if (sel.value !== allValue) sel.classList.add('set');
      const go = () => { history.replaceState(null, '', `${location.pathname}?${params}${location.hash}`); load(); };
      lab.append(sel);
      if (!f.date) {
        sel.addEventListener('change', () => { if (sel.value) params.set(f.key, sel.value); else params.delete(f.key); go(); });
        return lab;
      }
      // Date filter: a custom range shows From / To boxes with Apply.
      const range = el('span', 'drange');
      const from = el('input', 'drange-in'); from.type = 'date'; from.value = f.from || ''; from.setAttribute('aria-label', `${f.label} from`);
      const to = el('input', 'drange-in'); to.type = 'date'; to.value = f.to || ''; to.setAttribute('aria-label', `${f.label} to`);
      const ok = el('button', 'drange-go', 'Apply'); ok.type = 'button';
      range.append(from, el('span', 'drange-sep', '–'), to, ok);
      range.hidden = sel.value !== 'custom';
      ok.addEventListener('click', () => {
        if (!from.value && !to.value) { from.focus(); return; }
        params.set(f.key, 'custom');
        if (from.value) params.set(f.key + '_from', from.value); else params.delete(f.key + '_from');
        if (to.value) params.set(f.key + '_to', to.value); else params.delete(f.key + '_to');
        go();
      });
      sel.addEventListener('change', () => {
        if (sel.value === 'custom') { range.hidden = false; from.focus(); return; }
        params.delete(f.key + '_from'); params.delete(f.key + '_to');
        if (sel.value) params.set(f.key, sel.value); else params.delete(f.key);
        go();
      });

      const wrap = el('span', 'dfilter'); wrap.append(lab, range);
      return wrap;
  }

  // A filter where several values can be ticked. Empty means All; values travel joined with |.
  function multiFilter(f) {
    const picked = new Set(Array.isArray(f.value) ? f.value : (f.value ? [f.value] : []));
    const allOpt = f.options.find((o) => o[0] === '') || ['', 'All'];
    const opts = f.options.filter((o) => o[0] !== '');
    const wrap = el('details', 'msel');
    const sum = el('summary', picked.size ? 'set' : null);
    const names = opts.filter((o) => picked.has(o[0])).map((o) => o[1]);
    sum.textContent = !picked.size ? allOpt[1] : (names.length === 1 ? names[0] : `${f.label}: ${names.length} selected`);
    sum.title = names.join(', ') || allOpt[1];
    sum.setAttribute('aria-label', `${f.label}: ${sum.textContent}`);
    const pop = el('div', 'msel-pop');
    pop.setAttribute('role', 'group'); pop.setAttribute('aria-label', f.label);
    const search = el('input', 'msel-search'); search.type = 'search'; search.placeholder = `Search ${f.label.toLowerCase()}`;
    const list = el('div', 'msel-list');
    const boxes = [];
    for (const [v, t] of opts) {
      const row = el('label', 'msel-row');
      const cb = el('input'); cb.type = 'checkbox'; cb.value = v; cb.checked = picked.has(v);
      row.append(cb, document.createTextNode(' ' + t));
      list.append(row); boxes.push([cb, row, t.toLowerCase()]);
    }
    search.addEventListener('input', () => { const q = search.value.toLowerCase(); for (const [, row, t] of boxes) row.hidden = q && !t.includes(q); });
    const bar = el('div', 'msel-bar');
    const clear = el('button', 'linkbtn', allOpt[1]); clear.type = 'button';
    const apply = el('button', 'btn', 'Apply'); apply.type = 'button';
    clear.addEventListener('click', () => { boxes.forEach(([cb]) => { cb.checked = false; }); });
    apply.addEventListener('click', () => {
      const vals = boxes.filter(([cb]) => cb.checked).map(([cb]) => cb.value);
      if (vals.length) params.set(f.key, vals.join('|')); else params.delete(f.key);
      history.replaceState(null, '', `${location.pathname}?${params}${location.hash}`);
      wrap.open = false;
      load();
    });
    bar.append(clear, apply);
    pop.append(search, list, bar);
    wrap.append(sum, pop);
    if (opts.length <= 8) search.hidden = true;
    return wrap;
  }
  document.addEventListener('click', (e) => { document.querySelectorAll('details.msel[open]').forEach((d) => { if (!d.contains(e.target)) d.open = false; }); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') document.querySelectorAll('details.msel[open]').forEach((d) => { d.open = false; d.querySelector('summary').focus(); }); });

  // Draws a list of blocks into a container. A "group" is a card with its own title, summary line and filters
  // (which change only that group), holding its own blocks.
  function renderBlocks(sec, blocks) {
    let grid = null;
    for (const b of blocks) {
      if (b.type === 'group') {
        grid = null;
        const box = el('section', 'card group');
        if (b.id) box.id = b.id;
        const head = el('div', 'grouphead');
        head.append(el('h2', 'grouptitle', b.title));
        if (b.link) {
          // Show more: opens the full report on its own tab, with the same period and people picked.
          const go = el('button', 'btn showmore', (b.link.label || 'Show more') + ' →'); go.type = 'button';
          go.addEventListener('click', () => {
            for (const [k, v] of Object.entries(b.link.params || {})) { if (v) params.set(k, v); else params.delete(k); }
            section = b.link.tab;
            jumpTo = b.link.anchor || null;
            history.replaceState(null, '', `${location.pathname}?${params}#${section}`);
            window.scrollTo(0, 0);
            load();
          });
          head.append(go);
        }
        box.append(head);
        if (b.summary) box.append(el('p', 'groupsum', b.summary));
        if (b.filters && b.filters.length) {
          const fb = el('div', 'groupfilters');
          for (const f of b.filters) fb.append(filterEl(f));
          box.append(fb);
        }
        if (b.fold) {
          // Tiles stay in view; the tables open with a button, so a long tab stays short.
          const inner = b.blocks || [];
          renderBlocks(box, inner.filter((x) => x.type === 'tiles' || x.keep));  // tiles (and blocks marked keep) stay in view
          const det = el('details', 'fold');
          const key = b.id || b.title;
          det.open = openFolds.has(key);
          const sm = el('summary', 'foldbtn');
          const setLabel = () => { sm.textContent = det.open ? (b.fold === 'Show table' ? 'Hide table' : 'Show less') : (b.fold || 'Show table'); };
          setLabel();
          det.addEventListener('toggle', () => { if (det.open) openFolds.add(key); else openFolds.delete(key); setLabel(); });
          det.append(sm);
          renderBlocks(det, inner.filter((x) => x.type !== 'tiles' && !x.keep));
          box.append(det);
        } else renderBlocks(box, b.blocks || []);
        sec.append(box);
        continue;
      }
      if (b.type === 'tiles') { grid = null; if (b.title) sec.append(el('h2', 'blocktitle', b.title)); sec.append(tiles(b.tiles)); continue; }
      if (b.type === 'message') { grid = null; sec.append(el('p', 'msg' + (b.tone ? ' ' + b.tone : ''), b.text)); continue; }
      const card = b.type === 'table' ? table(b) : b.type === 'stack' ? stack(b) : b.type === 'pie' ? pie(b) : b.type === 'lines' ? lines(b) : b.type === 'columns' ? columns(b) : bars(b);
      if (b.fold) {
        // A folded report: its title stays, the table opens with a button.
        grid = null;
        const key = b.fold_key || b.title;
        const det = el('details', 'fold');
        det.open = openFolds.has(key);
        const sm = el('summary', 'foldbtn');
        const setLabel = () => { sm.textContent = det.open ? 'Show less' : (b.fold === true ? 'Show more' : b.fold); };
        setLabel();
        det.addEventListener('toggle', () => { if (det.open) openFolds.add(key); else openFolds.delete(key); setLabel(); });
        det.append(sm, card);
        sec.append(det);
        continue;
      }
      if (b.type === 'table' || b.type === 'lines' || b.type === 'columns') { grid = null; sec.append(card); continue; }
      const kind = b.type === 'pie' ? 'grid pies' : 'grid';
      if (!grid || grid.className !== kind) { grid = el('div', kind); sec.append(grid); }
      grid.append(card);
    }
  }

  function tiles(list) {
    const g = el('div', 'tiles');
    for (const t of list) {
      const c = el('div', 'tile' + (t.tone ? ' ' + t.tone : ''));
      const lab = el('span', t.help ? 'hint' : null, t.label);
      if (t.help) { lab.dataset.tip = t.help; lab.tabIndex = 0; }
      c.append(lab, num('b', null, t.value, t.fmt, t.drill, t.label));
      if (t.note) c.append(el('small', null, t.note));
      g.append(c);
    }
    return g;
  }

  // Every report card: a small title (with its definition on hover), a bold one-line finding, and what the report shows.
  function cardHead(card, b) {
    const h = el('h3', 'kicker');
    h.append(document.createTextNode(b.title || ''));
    const about = b.about || '';
    const cut = about.search(/\.\s/);
    const short = cut > 0 ? about.slice(0, cut + 1) : about;
    if (about) { const q = el('span', 'qmark', '?'); q.dataset.tip = about; q.tabIndex = 0; q.setAttribute('aria-label', 'About this report: ' + about); h.append(q); }
    card.append(h);
    if (b.headline) card.append(el('p', 'headline', b.headline));
    if (short) card.append(el('p', 'about', short));
  }

  function legend(items) {
    const l = el('div', 'legend');
    for (const [, label, tone] of items) { const s = el('span'); s.append(el('i', 'sw ' + toneClass(tone)), document.createTextNode(label)); l.append(s); }
    return l;
  }

  function stack(b) {
    const card = el('div', 'card');
    cardHead(card, b); card.append(legend(b.legend));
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
        if (r.drill && b.part_key) {
          seg.classList.add('seg');
          seg.setAttribute('role', 'button');
          seg.tabIndex = 0;
          const spec = { ...r.drill, [b.part_key]: b.legend[i][0] };
          const go = () => openList(spec, `${r.label} · ${b.legend[i][1]}`, v);
          seg.addEventListener('click', go);
          seg.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); } });
        }
        track.append(seg);
      });
      wrap.append(track);
      row.append(name, wrap, num('b', null, r.total, null, r.drill, r.label));
      list.append(row);
    }
    if (!b.rows.length) list.append(el('p', 'empty-msg', 'Nothing matches these filters.'));
    card.append(list);
    return card;
  }

  function pie(b) {
    const card = el('div', 'card');
    cardHead(card, b);
    if (!b.total) { card.append(el('p', 'empty-msg', 'No accounts match these filters.')); return card; }
    const box = el('div', 'pie');
    const NS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', '-1.1 -1.1 2.2 2.2');
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', `${b.title}: ${b.slices.map((s) => `${s.label} ${s.value} (${s.pct}%)`).join(', ')}`);
    let a0 = -Math.PI / 2;
    for (const s of b.slices) {
      const frac = s.value / b.total;
      const a1 = a0 + frac * 2 * Math.PI;
      let shape;
      if (frac >= 0.9999) {
        shape = document.createElementNS(NS, 'circle'); shape.setAttribute('r', '1');
      } else {
        shape = document.createElementNS(NS, 'path');
        const large = a1 - a0 > Math.PI ? 1 : 0;
        shape.setAttribute('d', `M0 0 L${Math.cos(a0)} ${Math.sin(a0)} A1 1 0 ${large} 1 ${Math.cos(a1)} ${Math.sin(a1)} Z`);
      }
      shape.setAttribute('fill', s.color);
      shape.setAttribute('stroke', '#ffffff'); shape.setAttribute('stroke-width', '0.01');
      const tip = document.createElementNS(NS, 'title'); tip.textContent = `${s.label}: ${fmt(s.value)} (${s.pct}%)`; shape.append(tip);
      if (s.drill) { shape.classList.add('slice'); shape.addEventListener('click', () => openList(s.drill, `${b.title} · ${s.label}`, s.value)); }
      svg.append(shape);
      a0 = a1;
    }
    const hole = document.createElementNS(NS, 'circle'); hole.setAttribute('r', '0.58'); hole.setAttribute('fill', '#ffffff'); svg.append(hole);
    const t1 = document.createElementNS(NS, 'text'); t1.setAttribute('class', 'pie-total'); t1.setAttribute('text-anchor', 'middle'); t1.setAttribute('y', '0.06'); t1.textContent = fmt(b.total);
    const t2 = document.createElementNS(NS, 'text'); t2.setAttribute('class', 'pie-label'); t2.setAttribute('text-anchor', 'middle'); t2.setAttribute('y', '0.26'); t2.textContent = 'accounts';
    svg.append(t1, t2);
    const legend = el('table', 'table pie-legend');
    const tb = el('tbody');
    for (const s of b.slices) {
      const tr = el('tr');
      const name = el('td'); const sw = el('i', 'sw'); sw.style.background = s.color; name.append(sw, document.createTextNode(' ' + s.label));
      const n = el('td', 'n'); n.append(num('span', null, s.value, null, s.drill, `${b.title} · ${s.label}`));
      tr.append(name, n, el('td', 'n muted', s.pct + '%'));
      tb.append(tr);
    }
    const tr = el('tr', 'tot');
    const n = el('td', 'n'); n.append(num('span', null, b.total, null, b.drill, b.title));
    tr.append(el('td', null, 'Total'), n, el('td', 'n muted', '100%'));
    tb.append(tr);
    legend.append(tb);
    box.append(svg, legend);
    card.append(box);
    return card;
  }

  // A line chart: one line per series over the x labels (weeks), with each point’s value on hover.
  function lines(b) {
    const card = el('div', 'card linecard');
    cardHead(card, b);
    const lg = el('div', 'legend');
    for (const sr of b.series) { const it = el('span'); it.append(el('i', 'sw c-' + sr.tone), document.createTextNode(' ' + sr.name)); lg.append(it); }
    card.append(lg);
    const W = 900, H = 280, L = 44, R = 12, T = 12, B = 46;
    const n = b.labels.length;
    const max = Math.max(1, ...b.series.flatMap((sr) => sr.values));
    const step = Math.pow(10, Math.floor(Math.log10(max)));
    const top = b.max || Math.ceil(max / step) * step;  // a fixed top (e.g. 100 for rates) when the block sets one
    const x = (i) => L + (n === 1 ? (W - L - R) / 2 : i * (W - L - R) / (n - 1));
    const y = (v) => T + (H - T - B) * (1 - v / top);
    const NS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', `0 0 ${W} ${H}`); svg.setAttribute('class', 'linesvg'); svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', b.title);
    const mk = (tag, attrs, text) => { const e = document.createElementNS(NS, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); if (text != null) e.textContent = text; return e; };
    for (let k = 0; k <= 4; k++) {
      const v = top * k / 4;
      svg.append(mk('line', { x1: L, x2: W - R, y1: y(v), y2: y(v), class: 'grid' }));
      const short = v >= 1e9 ? (v / 1e9).toFixed(v % 1e9 ? 1 : 0) + 'B' : v >= 1e6 ? (v / 1e6).toFixed(v % 1e6 ? 1 : 0) + 'M' : v >= 1e4 ? Math.round(v / 1e3) + 'K' : fmt(Math.round(v));
      svg.append(mk('text', { x: L - 6, y: y(v) + 4, 'text-anchor': 'end', class: 'axis' }, short));
    }
    const every = Math.max(1, Math.ceil(n / 12));
    b.labels.forEach((lab, i) => { if (i % every === 0 || i === n - 1) svg.append(mk('text', { x: x(i), y: H - B + 18, 'text-anchor': 'middle', class: 'axis' }, lab)); });
    for (const sr of b.series) {
      svg.append(mk('polyline', { points: sr.values.map((v, i) => `${x(i)},${y(v)}`).join(' '), class: 'ln ln-' + sr.tone }));
      sr.values.forEach((v, i) => {
        const c = mk('circle', { cx: x(i), cy: y(v), r: 3.5, class: 'pt ln-' + sr.tone });
        c.append(mk('title', {}, `${sr.name}, ${b.labels[i]}: ${fmt(v)}`));
        svg.append(c);
      });
    }
    const wrap = el('div', 'linewrap'); wrap.append(svg); card.append(wrap);
    return card;
  }

  // Stacked columns: one column per x label (days), split by series (people), with the total on top. A segment opens its records.
  function columns(b) {
    const card = el('div', 'card linecard');
    cardHead(card, b);
    const lg = el('div', 'legend');
    for (const sr of b.series) { const it = el('span'); it.append(el('i', 'sw c-' + sr.tone), document.createTextNode(' ' + sr.name)); lg.append(it); }
    card.append(lg);
    const n = b.labels.length;
    const W = Math.max(n * 34, Math.round(Math.min(1800, Math.max(700, (document.getElementById('sections') || root).clientWidth - 90)))), H = 330,  // drawn at the page’s width, so text stays its normal size
    L = 44, R = 12, T = 22, B = 92;
    const tots = b.labels.map((_, i) => b.series.reduce((a, sr) => a + (sr.values[i] || 0), 0));
    const max = Math.max(1, ...tots);
    const step = Math.pow(10, Math.floor(Math.log10(max)));
    const top = Math.ceil(max / step) * step;
    const slot = (W - L - R) / n, bw = Math.min(46, slot * 0.6);
    const y = (v) => T + (H - T - B) * (1 - v / top);
    const NS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', `0 0 ${W} ${H}`); svg.setAttribute('class', 'linesvg colsvg'); svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', b.title);
    const mk = (tag, attrs, text) => { const e = document.createElementNS(NS, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); if (text != null) e.textContent = text; return e; };
    for (let k = 0; k <= 4; k++) {
      const v = top * k / 4;
      svg.append(mk('line', { x1: L, x2: W - R, y1: y(v), y2: y(v), class: 'grid' }));
      svg.append(mk('text', { x: L - 6, y: y(v) + 4, 'text-anchor': 'end', class: 'axis' }, v >= 1e4 ? Math.round(v / 1e3) + 'K' : fmt(Math.round(v))));
    }
    b.labels.forEach((lab, i) => {
      const cx = L + slot * i + slot / 2;
      let base = 0;
      b.series.forEach((sr) => {
        const v = sr.values[i] || 0;
        if (!v) return;
        const r = mk('rect', { x: cx - bw / 2, y: y(base + v), width: bw, height: Math.max(0.5, y(base) - y(base + v)), class: 'col ln-' + sr.tone });
        r.append(mk('title', {}, `${sr.name}, ${lab}: ${fmt(v)}`));
        const spec = (b.drills || [])[i] && sr.drill ? { ...b.drills[i], ...sr.drill } : null;
        if (spec) { r.classList.add('seg'); r.addEventListener('click', () => openList(spec, `${sr.name} · ${lab}`, v)); }
        svg.append(r);
        base += v;
      });
      if (tots[i]) {
        const t = mk('text', { x: cx, y: y(tots[i]) - 6, 'text-anchor': 'middle', class: 'coltot' + ((b.drills || [])[i] ? ' seg' : '') }, fmt(tots[i]));
        if ((b.drills || [])[i]) t.addEventListener('click', () => openList(b.drills[i], `${b.title} · ${lab}`, tots[i]));
        svg.append(t);
      }
      svg.append(mk('text', { x: cx, y: H - B + 16, 'text-anchor': 'end', class: 'axis', transform: `rotate(-40 ${cx} ${H - B + 16})` }, lab));
    });
    if (b.x_title) svg.append(mk('text', { x: (L + W - R) / 2, y: H - 4, 'text-anchor': 'middle', class: 'axis' }, b.x_title));
    if (b.y_title) svg.append(mk('text', { x: 4, y: 12, class: 'axis' }, b.y_title));
    const wrap = el('div', 'linewrap'); wrap.append(svg); card.append(wrap);
    return card;
  }

  function bars(b) {
    const card = el('div', 'card');
    cardHead(card, b);
    const list = el('div', 'hbars');
    const rows = b.rows.slice(0, 30);
    const max = Math.max(1, ...rows.map((r) => r.value));
    for (const r of rows) {
      const row = el('div', 'hrow');
      const name = el('span', null, r.label); name.title = r.label;
      const wrap = el('span'); const track = el('span', 'track'); const bar = el('i', toneClass(r.tone || b.tone || 'slate'));
      bar.style.width = '100%'; track.style.width = (100 * r.value / max) + '%';
      track.append(bar); wrap.append(track);
      row.append(name, wrap, num('b', null, r.value, b.fmt || null, r.drill, `${b.title} · ${r.label}`));
      list.append(row);
    }
    if (!rows.length) list.append(el('p', 'empty-msg', 'Nothing matches these filters.'));
    card.append(list);
    return card;
  }

  function table(b) {
    const card = el('div', 'card');
    cardHead(card, b);
    if (b.parts_legend) {
      const lg = el('div', 'legend');
      for (const [name, tone] of b.parts_legend) { const it = el('span'); it.append(el('i', 'sw c-' + tone), document.createTextNode(' ' + name)); lg.append(it); }
      card.append(lg);
    }
    const wrap = el('div', 'tablewrap'); const t = el('table', b.compact ? 'table compact' : 'table');
    const hr = el('tr');
    for (const [key, label, kind] of b.columns) {
      const th = el('th', kind ? 'n' : null);
      const tip = (b.help || {})[key];
      if (tip) { const sp = el('span', 'hint', label); sp.dataset.tip = tip; sp.tabIndex = 0; th.append(sp); } else th.textContent = label;
      hr.append(th);
    }
    const thead = el('thead'); thead.append(hr);
    const tbody = el('tbody');
    const maxOf = {};
    for (const [key, , kind] of b.columns) {
      if (kind === 'nbar' || kind === 'pbar' || kind === 'sbar') maxOf[key] = Math.max(0, ...b.rows.filter((r) => !r._total).map((r) => r[key] || 0));
    }
    // Every table ends with a total of its count columns, unless it already has one or adding up would mislead.
    let rows = b.rows;
    const sumKinds = ['n', 'sar', 'nbar', 'sbar'];
    if (!b.no_total && rows.length > 1 && !rows.some((r) => r._total) && b.columns.some((c) => sumKinds.includes(c[2]))) {
      const tot = { _total: true, drill: null };
      tot[b.columns[0][0]] = 'Total';
      for (const [key, , kind] of b.columns) {
        if (!sumKinds.includes(kind)) continue;
        // a column with no values at all (e.g. no history yet) totals to blank, not 0
        tot[key] = rows.some((r) => r[key] !== null && r[key] !== undefined && r[key] !== '') ? rows.reduce((a, r) => a + (Number(r[key]) || 0), 0) : null;
        if (kind === 'sbar') {
          const parts = rows.filter((r) => Array.isArray(r[key + '_parts']));
          if (parts.length) tot[key + '_parts'] = parts[0][key + '_parts'].map((_, i) => parts.reduce((a, r) => a + (r[key + '_parts'][i] || 0), 0));
        }
      }
      rows = [...rows, tot];
    }
    for (const r of rows) {
      const tr = el('tr', r._total ? 'tot' : null);
      for (const [key, label, kind, extra] of b.columns) {
        const td = el('td', kind ? 'n' : null);
        if (kind === 'nbar' || kind === 'pbar' || kind === 'sbar') {
          // A number with a small bar, scaled to the largest value in the column (the total row is left out of the scale).
          const v = r[key] || 0;
          const max = maxOf[key] || 1;
          const cell = el('div', 'cellbar');
          const track = el('span', 'cellbar-track');
          if (kind === 'sbar' && Array.isArray(r[key + '_parts'])) {
            r[key + '_parts'].forEach((p, i) => { if (!p) return; const seg = el('i', 'c-' + ((b.parts_legend || [])[i] || [, 'slate'])[1]); seg.style.width = (100 * p / max) + '%'; seg.title = `${(b.parts_legend || [])[i]?.[0] || ''}: ${fmt(p)}`; track.append(seg); });
          } else {
            const seg = el('i', kind === 'pbar' ? 'c-slate' : 'c-ok'); seg.style.width = (100 * v / max) + '%'; track.append(seg);
          }
          if (r._total) track.style.visibility = 'hidden';
          cell.append(track, el('b', null, fmt(r[key], kind === 'pbar' ? 'pct' : null)));
          td.append(cell);
        } else if (extra && r.drill) td.append(num('span', null, r[key], kind, { ...r.drill, ...extra }, `${r.label} · ${label}`));
        else td.textContent = fmt(r[key], kind);
        tr.append(td);
      }
      tbody.append(tr);
    }
    if (!b.rows.length) { const tr = el('tr'); const td = el('td', 'muted', 'Nothing matches these filters.'); td.colSpan = b.columns.length; tr.append(td); tbody.append(tr); }
    t.append(thead, tbody); wrap.append(t); card.append(wrap);
    return card;
  }

  // ---------- list panel
  const COLS = {
    mkt: [['created', 'Created'], ['owner', 'Owner'], ['kind', 'Type'], ['source', 'Lead source'], ['status', 'Lead status'], ['sms', 'Last SMS campaign'], ['sms_sent', 'Last SMS sent'], ['sms_dlv', 'Delivery status']],
    sdr: [['created', 'Created'], ['owner', 'SDR'], ['stage', 'Stage'], ['status', 'Lead status'], ['acts', 'SDR activity'], ['source', 'Lead source'], ['tier', 'Tier']],
    bdm: [['created', 'Created'], ['owner', 'BDM'], ['stage', 'Stage'], ['pipeline', 'Pipeline'], ['source', 'Lead source'], ['tier', 'Tier'], ['amount', 'Amount', 'sar']],
    csm: [['owner', 'CSM'], ['stage', 'Stage'], ['tier', 'Tier'], ['client_status', 'Client status'], ['first_tx', 'First transaction'], ['last_tx', 'Last transaction'], ['capital', 'CR capital', 'sar'], ['tpv', 'Monthly TPV', 'sar']],
  };
  let panel = null;
  let lastFocus = null;

  function buildPanel() {
    const wrap = el('div', 'drill'); wrap.hidden = true;
    const shade = el('div', 'drill-shade');
    const box = el('aside', 'drill-box');
    box.setAttribute('role', 'dialog'); box.setAttribute('aria-modal', 'true'); box.setAttribute('aria-labelledby', 'drill-title');
    const head = el('div', 'drill-head');
    const h = el('h2', null); h.id = 'drill-title';
    const close = el('button', 'drill-close', '×'); close.type = 'button'; close.setAttribute('aria-label', 'Close');
    head.append(h, close);
    const sub = el('p', 'drill-sub');
    const body = el('div', 'tablewrap');
    const more = el('button', 'btn ghost', 'Show more'); more.type = 'button'; more.hidden = true;
    const exp = el('a', 'btn ghost', 'Export to CSV'); exp.setAttribute('download', '');
    exp.title = 'Download the whole list (every row, not just the ones shown) with HubSpot links, to open in Excel or Google Sheets';
    const hsl = el('button', 'btn ghost', 'Open in HubSpot'); hsl.type = 'button'; hsl.hidden = true;
    hsl.title = 'Create (or refresh) a HubSpot list with these records and open it in HubSpot';
    const hslNote = el('span', 'muted drill-note');
    const actions = el('div', 'drill-actions'); actions.append(more, exp, hsl, hslNote);
    box.append(head, sub, body, actions);
    wrap.append(shade, box);
    document.body.append(wrap);
    const hide = () => { wrap.hidden = true; if (lastFocus) lastFocus.focus(); };
    shade.addEventListener('click', hide); close.addEventListener('click', hide);
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !wrap.hidden) hide(); });
    return { wrap, h, sub, body, more, exp, hsl, hslNote, close };
  }

  async function openList(spec, title, count) {
    panel = panel || buildPanel();
    lastFocus = document.activeElement;
    panel.wrap.hidden = false;
    panel.h.textContent = title;
    panel.sub.textContent = count == null ? 'Loading records…' : `Loading ${fmt(count)} records…`;
    panel.body.replaceChildren();
    panel.more.hidden = true;
    panel.close.focus();
    let cols = COLS[dash] || [['created', 'Date'], ['owner', 'Owner']];
    const t = el('table', 'table');
    const thead = el('thead');
    const tbody = el('tbody');
    const head = (list) => {
      const hr = el('tr'); hr.append(el('th', null, 'Name'));
      for (const [, label, kind] of list) hr.append(el('th', kind ? 'n' : null, label));
      thead.replaceChildren(hr);
    };
    head(cols);
    t.append(thead, tbody);
    panel.body.append(t);
    let page = 0;
    const loadPage = async () => {
      const q = new URLSearchParams(params); q.set('d', JSON.stringify(spec)); q.set('page', page); q.set('_tab', section);
      const res = await fetch(`/api/drill/${encodeURIComponent(dash)}?${q}`, { credentials: 'same-origin' });
      const data = await res.json().catch(() => ({ error: 'The list didn’t load.' }));
      if (!res.ok) { panel.sub.textContent = data.error || 'The list didn’t load.'; return; }
      if (data.columns && page === 0) { cols = data.columns; head(cols); }
      for (const it of data.items) {
        const tr = el('tr');
        const td = el('td');
        if (it.url) { const a = el('a', 'rec', it.name); a.href = it.url; a.target = '_blank'; a.rel = 'noopener noreferrer'; td.append(a); }
        else td.textContent = it.name;
        tr.append(td);
        for (const [key, , kind] of cols) {
          const v = it[key];
          if (v && typeof v === 'object' && v.url) {  // a cell that opens something, e.g. the client’s row in the sheet
            const td2 = el('td', kind ? 'n' : null); const a = el('a', 'rec', v.text); a.href = v.url; a.target = '_blank'; a.rel = 'noopener noreferrer';
            td2.append(a); tr.append(td2);
          } else tr.append(el('td', kind ? 'n' : null, v && typeof v === 'object' ? v.text : fmt(v, kind)));
        }
        tbody.append(tr);
      }
      const shown = Math.min((page + 1) * 50, data.total);
      panel.sub.textContent = `${fmt(data.total)} records${data.sorted ? '' : ', newest first'}. Showing ${fmt(shown)}.` + (data.named && data.note ? '' : ' Click a name to open it in HubSpot.') + (data.note ? ' ' + data.note : '');
      panel.more.hidden = page + 1 >= data.pages;
    };
    panel.exp.hidden = root.dataset.export !== '1';  // only people allowed to export see the button
    panel.hslNote.textContent = '';
    panel.hsl.hidden = !((['hsh', 'csm', 'sdr', 'bdm', 'ai'].includes(dash) || (dash === 'mkt' && section === 'email')) && root.dataset.export === '1' && !spec.adm && !spec.cmtg && !spec.qa);
    panel.hsl.disabled = false;
    panel.hsl.onclick = async () => {
      const win = window.open('', '_blank');  // opened now, so the browser doesn’t block it after the wait
      panel.hsl.disabled = true; panel.hslNote.textContent = 'Creating the list in HubSpot…';
      try {
        const q = new URLSearchParams(params); q.set('d', JSON.stringify(spec)); q.set('_tab', section); q.set('title', title);
        const r = await fetch(`/api/hs-list/${encodeURIComponent(dash)}?${q}`, { method: 'POST', headers: { 'X-CSRF-Token': document.querySelector('meta[name="csrf"]').content } });
        const j = await r.json();
        if (!r.ok || !j.url) throw new Error(j.error || 'HubSpot didn’t create the list.');
        panel.hslNote.textContent = j.kind === 'active'
          ? `Opened the active list “${j.title}”. HubSpot keeps it up to date.`
          : `Opened the list “${j.title}” with ${fmt(j.size)} records. Click again to refresh it.`;
        if (win) win.location = j.url; else window.open(j.url, '_blank');
      } catch (e) {
        if (win) win.close();
        panel.hslNote.textContent = e.message;
      } finally { panel.hsl.disabled = false; }
    };
    if (!panel.exp.hidden) {
      const q = new URLSearchParams(params); q.set('d', JSON.stringify(spec)); q.set('_tab', section); q.set('title', title);
      panel.exp.href = `/api/drill-export/${encodeURIComponent(dash)}?${q}`;
    }
    panel.more.onclick = async () => { page += 1; panel.more.disabled = true; await loadPage(); panel.more.disabled = false; };
    await loadPage();
  }

  function ago(ms) {
    const m = Math.round((Date.now() - ms) / 60000);
    if (m < 1) return 'just now';
    if (m < 60) return `${m} min ago`;
    const h = Math.round(m / 60);
    return h < 48 ? `${h} h ago` : new Date(ms).toLocaleString();
  }

  // ---------- hover definitions
  const tipBox = el('div', 'tip'); tipBox.hidden = true; tipBox.setAttribute('role', 'tooltip'); document.body.append(tipBox);
  const showTip = (t) => {
    tipBox.textContent = t.dataset.tip; tipBox.hidden = false;
    const r = t.getBoundingClientRect(); const w = tipBox.offsetWidth; const h = tipBox.offsetHeight;
    let left = Math.min(Math.max(8, r.left + r.width / 2 - w / 2), window.innerWidth - w - 8);
    let top = r.top - h - 8; if (top < 8) top = r.bottom + 8;
    tipBox.style.left = left + 'px'; tipBox.style.top = top + 'px';
  };
  const hideTip = () => { tipBox.hidden = true; };
  document.addEventListener('mouseover', (e) => { const t = e.target.closest && e.target.closest('[data-tip]'); if (t) showTip(t); });
  document.addEventListener('mouseout', (e) => { const t = e.target.closest && e.target.closest('[data-tip]'); if (t) hideTip(); });
  document.addEventListener('focusin', (e) => { if (e.target.dataset && e.target.dataset.tip) showTip(e.target); });
  document.addEventListener('focusout', hideTip);
  window.addEventListener('scroll', hideTip, true);

  load();
})();
