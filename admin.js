// Admin panel: refresh buttons, confirmations, and filling the form to edit a person.
(() => {
  const csrf = document.querySelector('meta[name="csrf"]').content;
  document.querySelectorAll('time[data-ms]').forEach((t) => { t.textContent = new Date(Number(t.dataset.ms)).toLocaleString(); });
  document.querySelectorAll('form[data-confirm]').forEach((f) => f.addEventListener('submit', (e) => { if (!window.confirm(f.dataset.confirm)) e.preventDefault(); }));
  document.querySelectorAll('button[data-post]').forEach((b) => b.addEventListener('click', async () => {
    if (b.dataset.confirm && !window.confirm(b.dataset.confirm)) return;
    b.disabled = true;
    const res = await fetch(b.dataset.post, { method: 'POST', headers: { 'X-CSRF-Token': csrf }, credentials: 'same-origin' });
    const data = await res.json().catch(() => ({}));
    const p = document.getElementById('adm-status');
    p.textContent = res.ok ? (data.started ? 'Pull started. Reload this page in a few minutes to see when it finished.' : 'A pull is already running.') : (data.error || 'That didn’t work. See the server log.');
    b.disabled = false;
  }));
  const form = document.querySelector('#user-form form');
  document.querySelectorAll('button[data-edit]').forEach((b) => b.addEventListener('click', () => {
    const u = JSON.parse(b.dataset.edit);
    form.email.value = u.email; form.name.value = u.name || ''; form.role.value = u.role;
    form.querySelectorAll('input[name="dashboards"]').forEach((c) => { c.checked = (u.dashboards || []).includes(c.value); });
    form.active.checked = u.active !== false;
    if (form.export) form.export.checked = !!u.export;
    if (form.password) form.password.value = '';
    form.scrollIntoView({ behavior: 'smooth', block: 'start' });
    form.email.focus();
  }));
})();
