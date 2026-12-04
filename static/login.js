'use strict';
const $ = (id) => document.getElementById(id);
const HEADERS = { 'Content-Type': 'application/json', 'X-Requested-With': 'ITVR' };

function showError(el, msg) { el.textContent = msg; el.style.display = 'block'; }

async function post(url, body) {
  const r = await fetch(url, { method: 'POST', credentials: 'same-origin', headers: HEADERS, body: JSON.stringify(body) });
  const data = await r.json().catch(() => ({}));
  return { ok: r.ok, data };
}

// Decide which form to show: the very first run has no administrator yet.
(async function init() {
  let needed = false;
  try {
    const r = await fetch('/api/setup/status', { credentials: 'same-origin' });
    needed = (await r.json()).needed === true;
  } catch (e) { /* fall back to the sign-in form */ }
  $(needed ? 'setup-form' : 'form').hidden = false;
  $(needed ? 's-user' : 'u').focus();
})();

$('form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const err = $('err'), btn = $('go');
  err.style.display = 'none'; btn.disabled = true;
  try {
    const res = await post('/api/login', { username: $('u').value, password: $('p').value });
    if (res.ok) { window.location.href = '/'; return; }
    showError(err, res.data.error || 'Sign in failed');
  } catch (ex) { showError(err, 'Cannot reach the server'); }
  btn.disabled = false;
});

$('setup-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const err = $('s-err'), btn = $('s-go');
  err.style.display = 'none';
  if ($('s-pass').value !== $('s-pass2').value) { showError(err, 'The two passwords do not match'); return; }
  btn.disabled = true;
  try {
    const res = await post('/api/setup', { username: $('s-user').value, password: $('s-pass').value });
    if (res.ok) { window.location.href = '/'; return; }
    showError(err, res.data.error || 'Setup failed');
    if (res.data.error && res.data.error.indexOf('already') !== -1) setTimeout(() => window.location.reload(), 1500);
  } catch (ex) { showError(err, 'Cannot reach the server'); }
  btn.disabled = false;
});
