'use strict';
let me = null;
let jobsCache = [];
let editingId = null;
let pwUserId = null;
let page = 'dashboard';

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

async function api(method, url, body) {
  const opts = { method, credentials: 'same-origin', headers: { 'X-Requested-With': 'ITVR' } };
  if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  const r = await fetch(url, opts);
  if (r.status === 401) { window.location.href = '/login'; throw new Error('auth'); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `Request failed (${r.status})`);
  return data;
}

function toast(msg) {
  const t = $('toast'); t.textContent = msg; t.style.display = 'block';
  clearTimeout(toast.t); toast.t = setTimeout(() => (t.style.display = 'none'), 3500);
}
function fmtBytes(n) {
  if (!n) return '0 B';
  const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i ? 1 : 0)} ${u[i]}`;
}
const badge = (s) => `<span class="badge ${esc(s || '')}">${esc(s || 'never run')}</span>`;
function scheduleText(j) {
  if (j.schedule_type === 'interval') return `Every ${j.interval_minutes} min`;
  if (j.schedule_type === 'daily') return `Daily ${j.daily_time}`;
  return 'Manual';
}

// ---- navigation
function navigate(p) {
  page = p;
  document.querySelectorAll('.page').forEach((el) => el.classList.toggle('active', el.id === 'page-' + p));
  document.querySelectorAll('.nav-item').forEach((el) => el.classList.toggle('active', el.dataset.page === p));
  refresh();
}
document.querySelectorAll('.nav-item').forEach((b) => b.addEventListener('click', () => navigate(b.dataset.page)));

function refresh() {
  if (page === 'dashboard') loadDashboard();
  if (page === 'jobs') loadJobs();
  if (page === 'history') loadHistory();
  if (page === 'users') loadUsers();
  if (page === 'settings') { settingsLoaded.clear(); showSettingsTab(currentSettingsTab()); }
}

// ---- dashboard
async function loadDashboard() {
  const [s, runs] = await Promise.all([api('GET', '/api/summary'), api('GET', '/api/runs?limit=8')]);
  const card = (v, l, cls = '') => `<div class="card ${cls}"><div class="v">${esc(v)}</div><div class="l">${esc(l)}</div></div>`;
  $('cards').innerHTML =
    card(s.jobs, 'Backup jobs') + card(s.running, 'Running now') +
    card(s.failing, 'Jobs currently failing', s.failing ? 'bad' : 'ok') +
    card(s.success_24h, 'Successful (24h)', 'ok') + card(s.warning_24h, 'Warnings (24h)', s.warning_24h ? 'warn' : '') +
    card(s.failed_24h, 'Failed (24h)', s.failed_24h ? 'bad' : '') + card(fmtBytes(s.bytes_24h), 'Data copied (24h)');
  $('dash-runs').innerHTML = runsTable(runs);
  renderCertBanner(s.certificate);
}

// ---- jobs
async function loadJobs() {
  jobsCache = await api('GET', '/api/jobs');
  if (!jobsCache.length) { $('jobs-table').innerHTML = '<div class="empty">No backup jobs yet.</div>'; return; }
  const admin = me.role === 'admin';
  $('jobs-table').innerHTML = `<table><thead><tr><th>Name</th><th>Source → Destination</th><th>Mode</th><th>Schedule</th><th>Last run</th><th>Status</th><th></th></tr></thead><tbody>` +
    jobsCache.map((j) => `<tr>
      <td><b>${esc(j.name)}</b>${j.enabled ? '' : ' <span class="badge">disabled</span>'}</td>
      <td class="path">${esc(j.source)}<br>→ ${esc(j.destination)}</td>
      <td>${esc(j.mode)}</td><td>${esc(scheduleText(j))}</td>
      <td>${esc(j.last_run_at || '-')}</td>
      <td>${j.running ? badge('running') : badge(j.last_status)}</td>
      <td><div class="actions">
        <button class="btn sm sec" data-act="history" data-id="${j.id}">History</button>
        ${admin ? (j.running
          ? `<button class="btn sm danger" data-act="stop" data-id="${j.id}">Stop</button>`
          : `<button class="btn sm" data-act="run" data-id="${j.id}">Run now</button>`) : ''}
        ${admin ? `<button class="btn sm sec" data-act="restore" data-id="${j.id}">Restore</button>
        <button class="btn sm sec" data-act="edit" data-id="${j.id}">Edit</button>
        <button class="btn sm danger" data-act="delete" data-id="${j.id}">Delete</button>` : ''}
      </div></td></tr>`).join('') + '</tbody></table>';
}

$('jobs-table').addEventListener('click', async (e) => {
  const b = e.target.closest('button[data-act]'); if (!b) return;
  const id = Number(b.dataset.id); const j = jobsCache.find((x) => x.id === id);
  try {
    if (b.dataset.act === 'run') { await api('POST', `/api/jobs/${id}/run`); toast('Backup started'); setTimeout(loadJobs, 800); }
    if (b.dataset.act === 'stop') { await api('POST', `/api/jobs/${id}/stop`); toast('Stop requested'); }
    if (b.dataset.act === 'edit') openJobModal(j);
    if (b.dataset.act === 'restore') openRestore(j);
    if (b.dataset.act === 'history') { $('hist-filter').value = String(id); navigate('history'); }
    if (b.dataset.act === 'delete' && confirm(`Delete job "${j.name}" and its run history? Backed-up files are not touched.`)) {
      await api('DELETE', `/api/jobs/${id}`); toast('Job deleted'); loadJobs();
    }
  } catch (ex) { if (ex.message !== 'auth') toast(ex.message); }
});

function syncSchedUI() {
  const v = $('j-sched').value;
  $('j-int-wrap').style.display = v === 'interval' ? '' : 'none';
  $('j-daily-wrap').style.display = v === 'daily' ? '' : 'none';
  $('j-sched-opts').style.display = v === 'manual' ? 'none' : '';
}
$('j-sched').addEventListener('change', syncSchedUI);

function openJobModal(j) {
  editingId = j ? j.id : null;
  $('job-title').textContent = j ? 'Edit backup job' : 'New backup job';
  $('j-name').value = j?.name || ''; $('j-src').value = j?.source || ''; $('j-dst').value = j?.destination || '';
  $('j-mode').value = j?.mode || 'copy'; $('j-sched').value = j?.schedule_type || 'manual';
  $('j-int').value = j?.interval_minutes || 60; $('j-daily').value = j?.daily_time || '02:00';
  $('j-ex').value = j?.excludes || ''; $('j-verify').checked = !!j?.verify;
  $('j-ver').checked = !!j?.keep_versions; $('j-en').checked = j ? !!j.enabled : true;
  $('j-ret').value = j ? (j.version_retention_days ?? 30) : 30; syncRetUI();
  $('job-err').style.display = 'none'; syncSchedUI(); $('job-modal').classList.add('open');
}
$('new-job').addEventListener('click', () => openJobModal(null));

$('job-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const body = {
    name: $('j-name').value, source: $('j-src').value, destination: $('j-dst').value,
    mode: $('j-mode').value, schedule_type: $('j-sched').value,
    interval_minutes: $('j-int').value, daily_time: $('j-daily').value,
    excludes: $('j-ex').value, verify: $('j-verify').checked,
    keep_versions: $('j-ver').checked, version_retention_days: $('j-ret').value, enabled: $('j-en').checked,
  };
  if (body.mode === 'mirror' && !body.keep_versions &&
      !confirm('Mirror mode without versions permanently deletes files from the backup when they are removed from the source. Continue?')) return;
  try {
    if (editingId) await api('PUT', `/api/jobs/${editingId}`, body); else await api('POST', '/api/jobs', body);
    $('job-modal').classList.remove('open'); toast('Job saved'); loadJobs();
  } catch (ex) { if (ex.message !== 'auth') { $('job-err').textContent = ex.message; $('job-err').style.display = 'block'; } }
});

// ---- history
function runsTable(runs) {
  if (!runs.length) return '<div class="empty">No runs yet.</div>';
  return `<table><thead><tr><th>Job</th><th>Started</th><th>Trigger</th><th>Status</th><th>Copied</th><th>Unchanged</th><th>Deleted</th><th>Data</th><th>Errors</th><th></th></tr></thead><tbody>` +
    runs.map((r) => `<tr><td>${esc(r.job_name)}</td><td>${esc(r.started_at)}</td><td>${esc(r.trigger)}</td>
      <td>${badge(r.status)}</td><td>${r.files_copied}</td><td>${r.files_skipped}</td><td>${r.files_deleted}</td>
      <td>${fmtBytes(r.bytes_copied)}</td><td>${r.errors}</td>
      <td><button class="btn sm sec" data-run="${r.id}">Details</button></td></tr>`).join('') + '</tbody></table>';
}
async function loadHistory() {
  const jobs = await api('GET', '/api/jobs');
  const sel = $('hist-filter'); const cur = sel.value;
  sel.innerHTML = '<option value="">All jobs</option>' + jobs.map((j) => `<option value="${j.id}">${esc(j.name)}</option>`).join('');
  sel.value = cur;
  const runs = await api('GET', '/api/runs?limit=200' + (sel.value ? `&job_id=${encodeURIComponent(sel.value)}` : ''));
  $('hist-table').innerHTML = runsTable(runs);
}
$('hist-filter').addEventListener('change', loadHistory);

document.addEventListener('click', async (e) => {
  const b = e.target.closest('button[data-run]'); if (!b) return;
  try {
    const r = await api('GET', `/api/runs/${b.dataset.run}`);
    $('run-title').textContent = `${r.job_name} - run #${r.id}`;
    $('run-body').innerHTML = `<p>${badge(r.status)} Started ${esc(r.started_at)}${r.finished_at ? ', finished ' + esc(r.finished_at) : ''}</p>
      ${r.message ? `<p>${esc(r.message)}</p>` : ''}<pre class="log">${esc(r.log || '(no log entries)')}</pre>`;
    $('run-modal').classList.add('open');
  } catch (ex) { if (ex.message !== 'auth') toast(ex.message); }
});

// ---- users
async function loadUsers() {
  const users = await api('GET', '/api/users');
  $('users-table').innerHTML = `<table><thead><tr><th>Username</th><th>Role</th><th>Created</th><th></th></tr></thead><tbody>` +
    users.map((u) => `<tr><td>${esc(u.username)}</td><td>${esc(u.role)}</td><td>${esc(u.created_at)}</td>
      <td><div class="actions"><button class="btn sm sec" data-pw="${u.id}" data-name="${esc(u.username)}">Set password</button>
      ${u.id === me.id ? '' : `<button class="btn sm danger" data-deluser="${u.id}" data-name="${esc(u.username)}">Delete</button>`}</div></td></tr>`).join('') + '</tbody></table>';
}
$('users-table').addEventListener('click', async (e) => {
  const pw = e.target.closest('button[data-pw]'); const del = e.target.closest('button[data-deluser]');
  if (pw) { pwUserId = Number(pw.dataset.pw); $('pw-title').textContent = `Set password for ${pw.dataset.name}`; $('pw-new').value = ''; $('pw-err').style.display = 'none'; $('pw-modal').classList.add('open'); }
  if (del && confirm(`Delete user "${del.dataset.name}"?`)) {
    try { await api('DELETE', `/api/users/${del.dataset.deluser}`); toast('User deleted'); loadUsers(); }
    catch (ex) { if (ex.message !== 'auth') toast(ex.message); }
  }
});
$('new-user').addEventListener('click', () => { $('user-form').reset(); $('user-err').style.display = 'none'; $('user-modal').classList.add('open'); });
$('user-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  try {
    await api('POST', '/api/users', { username: $('u-name').value, password: $('u-pass').value, role: $('u-role').value });
    $('user-modal').classList.remove('open'); toast('User created'); loadUsers();
  } catch (ex) { if (ex.message !== 'auth') { $('user-err').textContent = ex.message; $('user-err').style.display = 'block'; } }
});
$('pw-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  try {
    await api('PUT', `/api/users/${pwUserId}/password`, { password: $('pw-new').value });
    $('pw-modal').classList.remove('open'); toast('Password updated');
  } catch (ex) { if (ex.message !== 'auth') { $('pw-err').textContent = ex.message; $('pw-err').style.display = 'block'; } }
});

// ---- modals + session
document.querySelectorAll('.modal-bg').forEach((bg) => {
  bg.addEventListener('click', (e) => { if (e.target === bg || e.target.hasAttribute('data-close')) bg.classList.remove('open'); });
});
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  const open = [...document.querySelectorAll('.modal-bg.open')];
  if (open.length) open[open.length - 1].classList.remove('open'); // close only the top-most
});

// ---- folder browser
let browseTarget = null;
async function browseTo(path) {
  $('b-err').style.display = 'none';
  try {
    const d = await api('GET', '/api/browse?path=' + encodeURIComponent(path || ''));
    renderBrowse(d);
  } catch (ex) {
    if (ex.message === 'auth') return;
    $('b-err').textContent = ex.message; $('b-err').style.display = 'block';
  }
}
function renderBrowse(d) {
  $('b-path').value = d.path;
  $('b-shortcuts').innerHTML = d.shortcuts.map((s) => `<button type="button" class="btn sec sm" data-bpath="${esc(s.path)}">${esc(s.name)}</button>`).join('');
  let html = d.parent ? `<button type="button" data-bpath="${esc(d.parent)}">⬆ .. (up one level)</button>` : '';
  html += d.dirs.map((x) => `<button type="button" role="option" data-bpath="${esc(x.path)}">📁 ${esc(x.name)}</button>`).join('');
  if (!d.dirs.length) html += '<div class="none">No sub-folders</div>';
  $('b-list').innerHTML = html;
}
document.addEventListener('click', (e) => {
  const open = e.target.closest('button[data-browse]');
  if (open) {
    browseTarget = open.dataset.browse;
    $('browse-modal').classList.add('open');
    browseTo($(browseTarget).value.trim());
    return;
  }
  const nav = e.target.closest('#browse-modal button[data-bpath]');
  if (nav) browseTo(nav.dataset.bpath);
});
$('b-go').addEventListener('click', () => browseTo($('b-path').value.trim()));
$('b-path').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); browseTo($('b-path').value.trim()); } });
$('b-select').addEventListener('click', () => {
  if (browseTarget && $('b-path').value) $(browseTarget).value = $('b-path').value;
  $('browse-modal').classList.remove('open');
});

// ---- email settings
function showEmailMsg(kind, msg) {
  $('e-err').style.display = 'none'; $('e-ok').style.display = 'none';
  const el = $(kind === 'err' ? 'e-err' : 'e-ok'); el.textContent = msg; el.style.display = 'block';
}
async function loadEmailSettings() {
  const c = await api('GET', '/api/settings/email');
  $('e-enabled').checked = c.enabled; $('e-host').value = c.smtp_host; $('e-port').value = c.smtp_port;
  $('e-sec').value = c.security; $('e-user').value = c.username; $('e-pass').value = '';
  $('e-pass-hint').textContent = c.has_password ? 'A password is saved. Leave blank to keep it.' : '';
  $('e-from').value = c.from_addr; $('e-to').value = c.to_addrs;
  $('e-failed').checked = c.notify_failed; $('e-warning').checked = c.notify_warning; $('e-success').checked = c.notify_success;
  $('e-cert').checked = c.notify_cert;
}
function emailBody() {
  return {
    enabled: $('e-enabled').checked, smtp_host: $('e-host').value, smtp_port: $('e-port').value,
    security: $('e-sec').value, username: $('e-user').value, password: $('e-pass').value,
    from_addr: $('e-from').value, to_addrs: $('e-to').value,
    notify_failed: $('e-failed').checked, notify_warning: $('e-warning').checked, notify_success: $('e-success').checked,
    notify_cert: $('e-cert').checked,
  };
}
$('e-sec').addEventListener('change', () => {
  $('e-port').value = { starttls: 587, ssl: 465, none: 25 }[$('e-sec').value];
});
$('email-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  try { await api('PUT', '/api/settings/email', emailBody()); showEmailMsg('ok', 'Settings saved'); loadEmailSettings(); }
  catch (ex) { if (ex.message !== 'auth') showEmailMsg('err', ex.message); }
});
$('e-test').addEventListener('click', async () => {
  const btn = $('e-test'); btn.disabled = true; btn.textContent = 'Sending...';
  try { await api('POST', '/api/settings/email/test', emailBody()); showEmailMsg('ok', 'Test email sent. Check the inbox.'); }
  catch (ex) { if (ex.message !== 'auth') showEmailMsg('err', ex.message); }
  btn.disabled = false; btn.textContent = 'Send test email';
});
$('logout').addEventListener('click', async () => { await api('POST', '/api/logout').catch(() => {}); window.location.href = '/login'; });

(async function init() {
  try { me = await api('GET', '/api/me'); } catch (e) { return; }
  $('who').textContent = me.username; $('role').textContent = me.role;
  if (me.role !== 'admin') document.querySelectorAll('.admin-only').forEach((el) => el.remove());
  refresh();
  setInterval(() => { if (page !== 'settings' && !document.querySelector('.modal-bg.open')) refresh(); }, 15000);
})();

// ---- remote access settings
function syncNetUI() {
  const remote = $('n-remote').checked;
  if (remote) $('n-https').checked = true;
  $('n-https').disabled = remote;
}
function renderNet(st) {
  const c = st.config;
  $('n-remote').checked = c.allow_remote; $('n-port').value = c.port; $('n-https').checked = c.https || c.allow_remote;
  syncNetUI();
  const r = st.running;
  $('n-urls').innerHTML = `<div class="hint">Currently running: ${esc(r.https ? 'HTTPS' : 'HTTP')} on port ${esc(r.port)}, ` +
    `${r.host === '0.0.0.0' ? 'reachable from the network' : 'this computer only'}.</div>` +
    st.urls.map((u) => `<code>${esc(u)}</code>`).join('') +
    (r.note ? `<div class="hint">${esc(r.note)}</div>` : '');
  $('n-restart').style.display = st.restart_required ? 'block' : 'none';
  const cert = st.certificate, i = cert.info;
  let txt;
  if (cert.custom && i) {
    txt = `Using your uploaded certificate: ${i.subject} (issued by ${i.issuer}), expires ${i.expires}` +
      (i.expired ? ' - EXPIRED' : '') + (i.names.length ? `. Names: ${i.names.join(', ')}` : '') + '.';
  } else if (i) {
    txt = `Using an auto-generated self-signed certificate (expires ${i.expires}). Browsers will show a warning until you upload your own.`;
  } else {
    txt = 'A self-signed certificate will be generated automatically the first time HTTPS starts.';
  }
  $('n-cert-status').textContent = txt;
  $('n-cert-remove').style.display = cert.custom ? '' : 'none';
}
async function loadNetSettings() { renderNet(await api('GET', '/api/settings/network')); }
$('n-remote').addEventListener('change', syncNetUI);
$('net-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  $('n-err').style.display = 'none';
  if ($('n-remote').checked && !confirm('Allow other computers on the network to reach this app? After restarting, it will listen on all network interfaces over HTTPS.')) return;
  try {
    renderNet(await api('PUT', '/api/settings/network', {
      allow_remote: $('n-remote').checked, port: $('n-port').value, https: $('n-https').checked,
    }));
    toast('Saved. Restart the app to apply.');
  } catch (ex) { if (ex.message !== 'auth') { $('n-err').textContent = ex.message; $('n-err').style.display = 'block'; } }
});

// ---- certificate upload
function certErr(msg) {
  const el = $('n-cert-err');
  el.textContent = msg || ''; el.style.display = msg ? 'block' : 'none';
}
$('n-cert-upload').addEventListener('click', async () => {
  certErr('');
  const cert = $('n-cert-file').files[0], key = $('n-key-file').files[0];
  if (!cert) { certErr('Choose a certificate file first'); return; }
  const fd = new FormData();
  fd.append('cert', cert);
  if (key) fd.append('key', key);
  if ($('n-key-pass').value) fd.append('passphrase', $('n-key-pass').value);
  const btn = $('n-cert-upload'); btn.disabled = true;
  try {
    // multipart: do NOT set Content-Type, the browser adds the boundary
    const r = await fetch('/api/settings/network/certificate', {
      method: 'POST', credentials: 'same-origin', headers: { 'X-Requested-With': 'ITVR' }, body: fd,
    });
    if (r.status === 401) { window.location.href = '/login'; return; }
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      if (data.need_passphrase) $('n-key-pass').focus();
      throw new Error(r.status === 413 ? 'File is too large' : (data.error || `Upload failed (${r.status})`));
    }
    $('n-cert-file').value = ''; $('n-key-file').value = ''; $('n-key-pass').value = '';
    renderNet(data); toast('Certificate uploaded. Restart the app to use it.');
  } catch (ex) { certErr(ex.message); }
  btn.disabled = false;
});
$('n-cert-remove').addEventListener('click', async () => {
  if (!confirm('Remove the uploaded certificate and go back to the self-signed one?')) return;
  certErr('');
  try { renderNet(await api('DELETE', '/api/settings/network/certificate')); toast('Reverted. Restart the app to apply.'); }
  catch (ex) { if (ex.message !== 'auth') certErr(ex.message); }
});

// ---- certificate expiry banner (dashboard)
function renderCertBanner(c) {
  const el = $('cert-banner');
  if (!c || c.level === 'ok') { el.style.display = 'none'; return; }
  const when = c.level === 'expired'
    ? `EXPIRED on ${c.expires}. Browsers will block access to this app.`
    : `expires in ${c.days_left} day${c.days_left === 1 ? '' : 's'} (${c.expires}).`;
  const note = c.restart_pending ? ' A newer certificate has been uploaded: restart the app to start using it.' : '';
  el.className = 'banner ' + (c.level === 'warning' ? 'warn' : 'bad');
  el.textContent = `HTTPS certificate "${c.subject}" ${when}${note}`;
  if (me.role === 'admin' && !c.restart_pending) {
    const b = document.createElement('button');
    b.className = 'btn sm sec'; b.textContent = 'Renew in Settings'; b.style.marginLeft = '12px';
    b.addEventListener('click', () => navigate('settings'));
    el.appendChild(b);
  }
  el.style.display = 'block';
}

// ---- version retention field in the job form
function syncRetUI() { $('j-ret-wrap').style.display = $('j-ver').checked ? '' : 'none'; }
$('j-ver').addEventListener('change', syncRetUI);

// ---- retention + application log (Settings)
async function loadRetention() { $('r-days').value = (await api('GET', '/api/settings/retention')).history_days; }
$('ret-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  $('r-err').style.display = 'none'; $('r-ok').style.display = 'none';
  try {
    await api('PUT', '/api/settings/retention', { history_days: $('r-days').value });
    $('r-ok').textContent = 'Retention saved'; $('r-ok').style.display = 'block';
  } catch (ex) { if (ex.message !== 'auth') { $('r-err').textContent = ex.message; $('r-err').style.display = 'block'; } }
});
async function loadLog() {
  const d = await api('GET', '/api/logs?lines=300');
  const el = $('log-view');
  el.textContent = d.lines.length ? d.lines.join('\n') : '(log is empty)';
  el.scrollTop = el.scrollHeight;
}
$('log-refresh').addEventListener('click', () => loadLog().catch(() => {}));
$('log-dl').addEventListener('click', () => { window.location.href = '/api/logs/download'; });

// ---- restore
const rs = { job: null, path: '', version: '', sel: new Set() };

function rsJoin(dir, name) { return dir ? dir + '/' + name : name; }
function rsUpdateCount() {
  const everything = rs.sel.has('');
  $('rs-count').textContent = everything ? 'Entire backup selected' : `${rs.sel.size} item${rs.sel.size === 1 ? '' : 's'} selected`;
}
async function openRestore(job) {
  rs.job = job; rs.path = ''; rs.version = ''; rs.sel = new Set();
  $('rs-title').textContent = `Restore: ${job.name}`;
  $('rs-orig').textContent = job.source;
  $('rs-err').style.display = 'none'; $('rs-start-err').style.display = 'none';
  $('rs-custom').value = ''; $('rs-policy').value = 'skip'; $('rs-verify').checked = true;
  document.querySelector('input[name="rs-target"][value="original"]').checked = true;
  syncRsTarget();
  $('rs-version').innerHTML = '<option value="">Current backup</option>';
  $('restore-modal').classList.add('open');
  try {
    const versions = await api('GET', `/api/jobs/${job.id}/versions`);
    $('rs-version').innerHTML = '<option value="">Current backup</option>' +
      versions.map((v) => `<option value="${esc(v.id)}">Previous version: ${esc(v.label)}</option>`).join('');
  } catch (ex) { if (ex.message !== 'auth') showRsError(ex.message); }
  rsLoad('');
}
function showRsError(msg) { $('rs-err').textContent = msg; $('rs-err').style.display = 'block'; }
function syncRsTarget() {
  const custom = document.querySelector('input[name="rs-target"]:checked').value === 'custom';
  $('rs-custom-wrap').style.display = custom ? '' : 'none';
}
document.querySelectorAll('input[name="rs-target"]').forEach((r) => r.addEventListener('change', syncRsTarget));

async function rsLoad(path) {
  $('rs-err').style.display = 'none';
  rs.version = $('rs-version').value;
  $('rs-vhint').textContent = rs.version
    ? 'A previous version only holds the files that were changed or deleted at that time, not the whole backup.' : '';
  try {
    const d = await api('GET', `/api/jobs/${rs.job.id}/backup?path=${encodeURIComponent(path)}&version=${encodeURIComponent(rs.version)}`);
    rs.path = d.path;
    $('rs-path').textContent = '/' + d.path;
    $('rs-up').disabled = !d.path;
    const rows = d.entries.map((e) => {
      const rel = rsJoin(d.path, e.name);
      const name = e.is_dir
        ? `<button type="button" class="linkbtn" data-enter="${esc(rel)}">&#128193; ${esc(e.name)}</button>`
        : `&#128196; ${esc(e.name)}`;
      return `<div class="frow"><input type="checkbox" data-sel="${esc(rel)}" aria-label="Select ${esc(e.name)}" ${rs.sel.has(rel) ? 'checked' : ''}>
        <span class="fname">${name}</span><span class="fsize">${e.is_dir ? '' : fmtBytes(e.size)}</span><span class="fdate">${esc(e.mtime)}</span></div>`;
    });
    $('rs-list').innerHTML = rows.length ? rows.join('') : '<div class="empty">Nothing here</div>';
    if (d.truncated) $('rs-list').insertAdjacentHTML('beforeend', '<div class="empty">Showing the first 2000 items. Select the parent folder to restore everything in it.</div>');
  } catch (ex) { if (ex.message !== 'auth') { $('rs-list').innerHTML = ''; showRsError(ex.message); } }
  rsUpdateCount();
}
$('rs-version').addEventListener('change', () => { rs.sel = new Set(); rsLoad(''); });
$('rs-up').addEventListener('click', () => rsLoad(rs.path.split('/').slice(0, -1).join('/')));
$('rs-list').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-enter]'); if (b) rsLoad(b.dataset.enter);
});
$('rs-list').addEventListener('change', (e) => {
  const c = e.target.closest('input[data-sel]'); if (!c) return;
  rs.sel.delete('');
  if (c.checked) rs.sel.add(c.dataset.sel); else rs.sel.delete(c.dataset.sel);
  rsUpdateCount();
});
$('rs-all').addEventListener('click', () => {
  rs.sel.delete('');
  $('rs-list').querySelectorAll('input[data-sel]').forEach((c) => { c.checked = true; rs.sel.add(c.dataset.sel); });
  rsUpdateCount();
});
$('rs-everything').addEventListener('click', () => {
  rs.sel = new Set(['']);
  $('rs-list').querySelectorAll('input[data-sel]').forEach((c) => { c.checked = false; });
  rsUpdateCount();
});
$('rs-clear').addEventListener('click', () => {
  rs.sel = new Set();
  $('rs-list').querySelectorAll('input[data-sel]').forEach((c) => { c.checked = false; });
  rsUpdateCount();
});
$('rs-start').addEventListener('click', async () => {
  const err = $('rs-start-err'); err.style.display = 'none';
  if (!rs.sel.size) { err.textContent = 'Select at least one file or folder to restore'; err.style.display = 'block'; return; }
  const target = document.querySelector('input[name="rs-target"]:checked').value;
  const policy = $('rs-policy').value;
  if (target === 'custom' && !$('rs-custom').value.trim()) { err.textContent = 'Choose the folder to restore into'; err.style.display = 'block'; return; }
  if (target === 'original' && policy === 'overwrite' &&
      !confirm('This will overwrite files in the original location with the backed-up copies, replacing any newer changes. Continue?')) return;
  const btn = $('rs-start'); btn.disabled = true;
  try {
    await api('POST', `/api/jobs/${rs.job.id}/restore`, {
      items: [...rs.sel], version: rs.version, target, target_path: $('rs-custom').value.trim(), policy, verify: $('rs-verify').checked,
    });
    $('restore-modal').classList.remove('open'); toast('Restore started. Progress is shown in History.'); navigate('history');
  } catch (ex) { if (ex.message !== 'auth') { err.textContent = ex.message; err.style.display = 'block'; } }
  btn.disabled = false;
});

// ---- settings tabs
const SETTINGS_TABS = {
  email: { panel: 'email-form', load: () => loadEmailSettings() },
  net: { panel: 'net-form', load: () => loadNetSettings() },
  ret: { panel: 'ret-form', load: () => loadRetention() },
  log: { panel: 'log-card', load: () => loadLog(), always: true }, // read-only: always fetch fresh lines
};
const settingsLoaded = new Set(); // forms load once per visit so unsaved edits survive tab switches

function currentSettingsTab() {
  let t = null;
  try { t = sessionStorage.getItem('itvr-settings-tab'); } catch (e) { /* storage blocked */ }
  return SETTINGS_TABS[t] ? t : 'email';
}
function showSettingsTab(name, focus) {
  Object.entries(SETTINGS_TABS).forEach(([key, t]) => {
    const active = key === name;
    const tab = $('tab-' + key);
    tab.classList.toggle('active', active);
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;   // roving tabindex: only the active tab is in the Tab order
    $(t.panel).hidden = !active;
  });
  if (focus) $('tab-' + name).focus();
  try { sessionStorage.setItem('itvr-settings-tab', name); } catch (e) { /* ignore */ }
  const t = SETTINGS_TABS[name];
  if (t.always || !settingsLoaded.has(name)) {
    settingsLoaded.add(name);
    Promise.resolve(t.load()).catch((ex) => { settingsLoaded.delete(name); if (ex.message !== 'auth') toast(ex.message); });
  }
}
$('settings-tabs').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-tab]'); if (b) showSettingsTab(b.dataset.tab);
});
$('settings-tabs').addEventListener('keydown', (e) => {
  const keys = Object.keys(SETTINGS_TABS);
  const i = keys.indexOf(currentSettingsTab());
  let next = null;
  if (e.key === 'ArrowRight') next = keys[(i + 1) % keys.length];
  else if (e.key === 'ArrowLeft') next = keys[(i - 1 + keys.length) % keys.length];
  else if (e.key === 'Home') next = keys[0];
  else if (e.key === 'End') next = keys[keys.length - 1];
  if (next) { e.preventDefault(); showSettingsTab(next, true); }
});
