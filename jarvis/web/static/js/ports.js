/** Servers: every TCP port listening on this computer, at the bottom of the
 * git card — this project's first (started here, by Jarvis or in the terminal
 * panel), the rest folded under "Other on this computer". Open, copy, stop.
 * Server side: jarvis/web/ports_api.py via GET/POST /api/ports. */
import { $, escapeHtml, showToast, storageGet, storageSet, copyText, BASE } from './utils.js';
import { icon } from './icons.js';
import { api } from './api.js';
import { store, subscribe } from './store.js';
import { isInspectorOpen, onInspectorChange } from './inspector.js';

const OTHERS_KEY = 'jarvis-servers-others';   // '0' = "Other on this computer" folded
const POLL_MS = 4000;
const ARM_MS = 4000;                           // a Stop click waits this long for its confirm
const KIND_ICON = { db: 'database', web: 'globe', app: 'monitor', container: 'cpu' };

let data = null;          // last /api/ports answer
let seq = 0;
let shownFor = null;      // BASE + folder this list is for
let armed = '';           // row id whose Stop waits for a second click
let armTimer = 0;
let forceFor = '';        // row id that ignored SIGTERM: its button now force-quits
let stopping = '';        // row id being stopped
let pollTimer = 0;
let wasBusy = false;
let unsupported = false;  // the server is older than this page (no /api/ports)

const projectKey = () => `${BASE}|${store.session?.cwd || ''}`;
const othersOpen = () => storageGet(OTHERS_KEY, '1') !== '0';

/** The section lives inside the git card, below its rows (CSS `order` keeps it last). */
function box() {
  const card = $('git-card');
  if (!card) return null;
  let el = card.querySelector('.gc-servers');
  if (!el) {
    el = document.createElement('div');
    el.className = 'gc-servers';
    el.setAttribute('role', 'region');
    el.setAttribute('aria-label', 'Servers');
    card.appendChild(el);
  }
  return el;
}

// ─── Data ─────────────────────────────────────────────────────────────────

export async function refreshPorts({ force = false } = {}) {
  if (unsupported) return;
  const mine = ++seq;
  const forKey = projectKey();
  let res;
  try {
    res = await api(`/api/ports${force ? '?refresh=1' : ''}`);
  } catch (err) {
    if (err?.status === 404) {
      unsupported = true;
      data = { ok: false, rows: [], restart: true };
      render();
    }
    return;
  }
  if (mine !== seq) return;
  if (forKey !== projectKey()) {
    refreshPorts();
    return;
  }
  if (shownFor !== forKey) {
    armed = forceFor = '';
  }
  data = res;
  shownFor = forKey;
  // A row that went away takes its pending confirm with it.
  const ids = new Set((res.rows || []).map((r) => r.id));
  if (armed && !ids.has(armed)) armed = '';
  if (forceFor && !ids.has(forceFor)) forceFor = '';
  render();
}

// ─── Render ───────────────────────────────────────────────────────────────

/** Where a browser reaches the port: this computer's page → localhost; a phone
 * on the LAN → this computer's address, when the server listens on the network. */
function hostFor(row) {
  const h = location.hostname;
  const local = !h || h === 'localhost' || h === '127.0.0.1' || h === '[::1]' || h === '::1';
  if (local || row.scope !== 'all') return 'localhost';
  return h.includes(':') ? `[${h}]` : h;
}
const urlFor = (row) => `http://${hostFor(row)}:${row.port}`;

function subLine(row) {
  const bits = [];
  if (row.owner_label) bits.push(`<span class="gcs-owner gcs-owner-${escapeHtml(row.owner || 'x')}">${escapeHtml(row.owner_label)}</span>`);
  else if (row.app) bits.push(`<span class="gcs-owner">${escapeHtml(row.app)}</span>`);
  bits.push(`<span class="gcs-name">${escapeHtml(row.name || 'process')}</span>`);
  return bits.join('<span class="gcs-dot">·</span>');
}

function tooltip(row) {
  return [
    `${row.name} — PID ${row.pid}`,
    `Listening on ${(row.hosts || []).map((h) => (h === '*' ? 'all interfaces' : h)).join(', ')} :${row.port}`,
    row.cwd ? `Folder: ${row.cwd_display || row.cwd}` : '',
    row.command ? `Command: ${row.command}` : '',
  ].filter(Boolean).join('\n');
}

function stopButton(row) {
  if (!data?.can_kill) return '';
  if (!row.can_kill) {
    return `<span class="gcs-lock" title="${escapeHtml(row.why || 'Can\'t be stopped from here')}">${icon('lock')}</span>`;
  }
  if (stopping === row.id) {
    return `<button type="button" class="gcs-stop is-working" disabled aria-label="Stopping"><span class="spinner"></span></button>`;
  }
  if (forceFor === row.id) {
    return `<button type="button" class="gcs-stop is-armed is-force" data-sact="kill" data-force="1" data-id="${escapeHtml(row.id)}" title="It ignored the polite stop — end PID ${row.pid} now (SIGKILL)">${icon('zap')}<span>Force quit</span></button>`;
  }
  if (armed === row.id) {
    return `<button type="button" class="gcs-stop is-armed" data-sact="kill" data-id="${escapeHtml(row.id)}" title="Click again to stop PID ${row.pid}">${icon('power')}<span>Stop :${row.port}</span></button>`;
  }
  return `<button type="button" class="gcs-stop" data-sact="arm" data-id="${escapeHtml(row.id)}" aria-label="Stop ${escapeHtml(row.name)} on port ${row.port}" title="Stop ${escapeHtml(row.name)} (PID ${row.pid})">${icon('power')}</button>`;
}

function rowHtml(row) {
  const web = row.kind === 'web';
  const live = armed === row.id || forceFor === row.id || stopping === row.id;
  return `
    <div class="gcs-row${live ? ' is-live' : ''}${row.here ? '' : ' is-other'}" role="listitem" data-id="${escapeHtml(row.id)}">
      <button type="button" class="gcs-main" data-sact="${web ? 'open' : 'copy'}" data-id="${escapeHtml(row.id)}" title="${escapeHtml(tooltip(row))}">
        <span class="gcs-ic gcs-k-${escapeHtml(row.kind)}">${icon(KIND_ICON[row.kind] || 'globe')}</span>
        <span class="gcs-text">
          <span class="gcs-addr"><span class="gcs-host">localhost:</span><b>${row.port}</b>${row.scope === 'all' ? '<em class="gcs-tag" title="Listens on every network interface — other devices on your network can reach it">LAN</em>' : ''}</span>
          <span class="gcs-sub">${subLine(row)}<span class="gcs-dot">·</span><span class="gcs-pid">${row.pid}</span></span>
        </span>
      </button>
      <span class="gcs-acts">
        ${web ? `<button type="button" class="gcs-btn" data-sact="open" data-id="${escapeHtml(row.id)}" aria-label="Open in a new tab" title="Open ${escapeHtml(urlFor(row))}">${icon('external-link')}</button>` : ''}
        <button type="button" class="gcs-btn" data-sact="copy" data-id="${escapeHtml(row.id)}" aria-label="Copy address" title="Copy ${escapeHtml(web ? urlFor(row) : `localhost:${row.port}`)}">${icon('copy')}</button>
        ${stopButton(row)}
      </span>
    </div>`;
}

function render() {
  const el = box();
  if (!el) return;
  if (!data) {
    el.innerHTML = '';
    el.hidden = true;
    return;
  }
  el.hidden = false;
  const rows = data.rows || [];
  const here = rows.filter((r) => r.here);
  const others = rows.filter((r) => !r.here);
  const head = `
    <div class="gcs-head">
      <span class="gcs-title">Servers</span>
      ${rows.length ? `<span class="gcs-count">${rows.length}</span>` : ''}
      <button type="button" class="gcs-btn gcs-refresh" data-sact="refresh" aria-label="Refresh servers" title="Refresh">${icon('refresh-cw')}</button>
    </div>`;
  const parts = [head];
  if (data.restart) {
    parts.push(`<p class="gcs-empty">${icon('triangle-alert')}<span>Restart Jarvis to see running servers</span></p>`);
  } else if (data.available === false) {
    parts.push(`<p class="gcs-empty">${icon('triangle-alert')}<span>${escapeHtml(data.error || 'Can\'t list ports on this computer')}</span></p>`);
  } else {
    parts.push(here.length
      ? `<div class="gcs-list" role="list">${here.map(rowHtml).join('')}</div>`
      : `<p class="gcs-empty">${icon('plug')}<span>No servers running in this project</span></p>`);
    if (others.length) {
      const open = othersOpen();
      parts.push(`
        <button type="button" class="gcs-fold" data-sact="fold" aria-expanded="${open}">
          <span>Other on this computer</span><span class="gcs-count">${others.length}</span>
          <span class="gcs-chev">${icon('chevron-down')}</span>
        </button>
        ${open ? `<div class="gcs-list gcs-others" role="list">${others.map(rowHtml).join('')}</div>` : ''}`);
    }
  }
  // Keep the focused control (keyboard users) across a repaint.
  const focused = document.activeElement && el.contains(document.activeElement)
    ? { act: document.activeElement.dataset.sact, id: document.activeElement.dataset.id } : null;
  el.innerHTML = parts.join('');
  if (focused?.act) {
    const sel = `[data-sact="${focused.act}"]${focused.id ? `[data-id="${CSS.escape(focused.id)}"]` : ''}`;
    (el.querySelector(sel) || el.querySelector(`[data-id="${CSS.escape(focused.id || '')}"] .gcs-stop`))?.focus({ preventScroll: true });
  }
}

// ─── Actions ──────────────────────────────────────────────────────────────

const rowById = (id) => (data?.rows || []).find((r) => r.id === id);

function disarm() {
  clearTimeout(armTimer);
  armed = '';
}

async function kill(row, force) {
  disarm();
  stopping = row.id;
  render();
  let res;
  try {
    res = await api('/api/ports', 'POST', { op: 'kill', pid: row.pid, port: row.port, force });
  } catch (err) {
    res = { ok: false, error: err?.message || 'Could not stop it' };
  }
  stopping = '';
  if (res.ok) {
    forceFor = '';
    if (res.restarted_by) {
      showToast(`Stopped ${row.name}, but :${row.port} came back (PID ${res.restarted_by}) — something restarted it`, true);
    } else {
      showToast(res.gone ? `:${row.port} was already free` : `Stopped ${row.name} · :${row.port} is free`);
    }
  } else if (res.code === 'still_running') {
    forceFor = row.id;
    showToast(`${row.name} is still running — Force quit ends it at once`, true);
  } else {
    forceFor = '';
    showToast(res.error || 'Could not stop it', true);
  }
  await refreshPorts({ force: true });
}

async function act(name, btn) {
  const row = rowById(btn.dataset.id || '');
  switch (name) {
    case 'refresh':
      btn.classList.add('is-spinning');
      await refreshPorts({ force: true });
      break;
    case 'fold':
      storageSet(OTHERS_KEY, othersOpen() ? '0' : '1');
      render();
      break;
    case 'open':
      if (row) window.open(urlFor(row), '_blank', 'noopener');
      break;
    case 'copy': {
      if (!row) break;
      const text = row.kind === 'web' ? urlFor(row) : `localhost:${row.port}`;
      const ok = await copyText(text);
      showToast(ok === false ? 'Could not copy' : `Copied ${text}`, ok === false);
      break;
    }
    case 'arm':
      if (!row) break;
      clearTimeout(armTimer);
      armed = row.id;
      forceFor = '';
      render();
      armTimer = setTimeout(() => { armed = ''; render(); }, ARM_MS);
      box()?.querySelector(`[data-id="${CSS.escape(row.id)}"] .gcs-stop`)?.focus({ preventScroll: true });
      break;
    case 'kill':
      if (row) await kill(row, btn.dataset.force === '1');
      break;
    default:
  }
}

// ─── Init ─────────────────────────────────────────────────────────────────

const collapsed = () => $('git-card')?.classList.contains('is-collapsed');

function schedulePoll() {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(() => {
    if (isInspectorOpen() && !document.hidden && !collapsed() && !stopping) refreshPorts();
    schedulePoll();
  }, POLL_MS);
}

export function initPorts() {
  const card = $('git-card');
  if (!card) return;
  card.addEventListener('click', (e) => {
    const b = e.target.closest('.gc-servers [data-sact]');
    if (b && !b.disabled) {
      e.stopPropagation();
      act(b.dataset.sact, b);
    }
  });
  card.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && (armed || forceFor) && e.target.closest?.('.gc-servers')) {
      e.preventDefault();
      e.stopPropagation();
      disarm();
      forceFor = '';
      render();
    }
  });
  // The git card rebuilds its rows, never this section; but it may be created
  // after us (hidden until git answers) — box() makes it on first paint.
  onInspectorChange(({ open }) => { if (open) refreshPorts(); });
  subscribe((s) => {
    if (shownFor !== null && projectKey() !== shownFor) {
      data = null;
      disarm();
      forceFor = '';
      render();
      refreshPorts();
    } else if (wasBusy && !s.busy) {
      refreshPorts(); // a turn ended: Jarvis may have started or stopped a server
    }
    wasBusy = !!s.busy;
  });
  window.addEventListener('focus', () => { if (isInspectorOpen()) refreshPorts(); });
  refreshPorts();
  schedulePoll();
}
