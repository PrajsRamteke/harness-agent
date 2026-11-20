/** Application bootstrap */
import { $, escapeHtml, showToast, BASE } from './utils.js';
import { icon, hydrateIcons } from './icons.js';
import { store } from './store.js';
import { connectEvents, fetchState, hasToken, transportMode } from './api.js';
import { handleEvent } from './events.js';
import { initChat, invalidateSnapshot } from './chat.js';
import { initComposer, fillPrompt, submitPrompt, insertQuote, insertSnippet, enhanceMessage } from './composer.js';
import { initMedia, openFilePicker } from './media.js';
import { initStatus, setConnected } from './status.js';
import { initSidebar, toggleSidebar } from './sidebar.js';
import { initUsageCard } from './usage.js';
import { initClaudeUsageCard } from './claude_usage.js';
import { initUsageStats, openUsageStats } from './usage_stats.js';
import { initTitleRename } from './rename.js';
import { initProjects, projectGone, serverLost } from './projects.js';
import { initFolders } from './folders.js';
import { initWorkspace } from './workspace.js';
import { initInspector, toggleInspector } from './inspector.js';
import { initTerminal } from './terminal.js';
import { initGit, filesHost } from './git.js';
import { initPorts } from './ports.js';
import { initFiles, openFiles } from './files.js';
import { initChanges } from './changes.js';
import { initLinkChip } from './linkchip.js';
import { initActivity } from './activity.js';
import { initModals, closeAllModals } from './modal.js';
import { initDialogs } from './dialog.js';
import { initPalette, runItem } from './palette.js';
import { initPickers, openPickerByKind } from './pickers.js';
import { initProviders } from './providers.js';
import { initMcp } from './mcp.js';
import { initSkills } from './skills.js';
import { initCommands } from './commands.js';
import { initPin } from './pin.js';
import { initMemory } from './memory.js';
import { initSessions } from './sessions.js';
import { initSettings } from './settings.js';
import { initLocal } from './local.js';
import { initQueue } from './queue.js';
import { initTabs } from './tabs.js';
import { initPrompts } from './prompts.js';
import { initTheme, toggleTheme, syncAppearance } from './theme.js';
import { initPwa } from './pwa.js';
import { initQuickbar } from './quickbar.js';
import { initShortcuts } from './shortcuts.js';
import { initKeymapEditor } from './keymap_editor.js';
import { initQuote } from './quote.js';
import { initQr } from './qr.js';
import { initFullscreen } from './fullscreen.js';
import { newChat } from './actions.js';
import { initBtw } from './btw.js';

const STARTERS = [
  { icon: 'git-branch', title: 'Review my changes', text: 'Review the uncommitted changes in this repo and point out bugs.' },
  { icon: 'flask-conical', title: 'Run the tests', text: 'Run the test suite and fix anything that fails.' },
  { icon: 'map', title: 'Explain this project', text: 'Give me a short tour of this codebase: what it does and where things live.' },
  { icon: 'history', title: 'Resume a session', picker: 'session' },
];

function renderStarters() {
  const box = $('starters');
  if (!box) return;
  box.innerHTML = STARTERS.map((s, i) => `
    <button type="button" class="starter" data-i="${i}" style="--i:${i}">
      ${icon(s.icon)}
      <span><strong>${escapeHtml(s.title)}</strong><span>${escapeHtml(s.text || 'Pick up where you left off')}</span></span>
    </button>`).join('');
  box.querySelectorAll('.starter').forEach((btn) => {
    btn.addEventListener('click', () => {
      const s = STARTERS[Number(btn.dataset.i)];
      if (s.picker) openPickerByKind(s.picker);
      else fillPrompt(s.text);
    });
  });
}

/** Put `text` in the message box without losing what's already typed there. */
function keepDraftAndFill(text) {
  const now = $('prompt')?.value.trim();
  fillPrompt(now ? `${now}\n\n${text}` : text);
}

function showGate(title, text) {
  const gate = $('gate');
  if (!gate) return;
  if (title) $('gate-title').textContent = title;
  if (text) $('gate-text').innerHTML = text;
  gate.hidden = false;
}

/**
 * Jarvis restarted (new token) — this tab's key is dead. The server hands the
 * current key to a bare "/" visit, so ask for it and reload in place instead
 * of leaving a page that silently receives nothing. One attempt per minute;
 * after that, explain what to do.
 */
async function recoverToken() {
  const KEY = 'jarvis-token-recover';
  let last = 0;
  try { last = Number(sessionStorage.getItem(KEY) || 0); } catch { /* private mode */ }
  if (Date.now() - last > 60_000) {
    try {
      sessionStorage.setItem(KEY, String(Date.now()));
    } catch { /* ignore */ }
    try {
      const res = await fetch(`${BASE}/`, { redirect: 'follow', cache: 'no-store' });
      const fresh = new URL(res.url).searchParams.get('token');
      if (res.ok && fresh && fresh !== new URLSearchParams(location.search).get('token')) {
        location.replace(`${BASE}/?token=${encodeURIComponent(fresh)}`);
        return;
      }
    } catch { /* server down — fall through */ }
  }
  showGate(
    'This link has expired',
    'Jarvis was restarted, so this page’s key no longer works. Open the new link printed in your terminal after <code>jarvis --web</code>.',
  );
}

async function loadInitialState() {
  try {
    const data = await fetchState();
    handleEvent({ type: 'snapshot', data });
  } catch (err) {
    if (err?.status === 401) {
      recoverToken();
      return;
    }
    showToast('Could not load the session yet', true);
  }
}

function boot() {
  try { sessionStorage.removeItem('jarvis-boot-retry'); } catch { /* private mode */ }
  initTheme();
  hydrateIcons(document);
  initPwa(); // service worker, Install app, push notifications
  $('gate-retry')?.addEventListener('click', () => location.reload());

  if (!hasToken()) {
    showGate();
    return;
  }

  initModals();
  initDialogs();
  initChat();
  initQuote({ onQuote: insertQuote });
  initQr();
  initFullscreen();
  initTabs();
  initStatus();
  initComposer({ onCatalogItem: runItem, onOpenPicker: openPickerByKind });
  initMedia({ onOpenPicker: openPickerByKind });
  initSidebar({ onOpenPicker: openPickerByKind });
  initUsageCard();
  initClaudeUsageCard();
  initUsageStats();
  $('usage')?.addEventListener('click', openUsageStats);
  $('cc-details')?.addEventListener('click', (e) => { e.stopPropagation(); openUsageStats(); });
  initTitleRename();
  initProjects({ onEvent: handleEvent });
  initFolders();
  initWorkspace();
  initInspector();
  // The terminal's AI tools talk to the chat that is open here — never a new one.
  initTerminal({
    onAsk: (text) => submitPrompt(text),
    onAddToChat: (text) => {
      closeAllModals();   // docked in Files: the composer is behind it
      requestAnimationFrame(() => insertSnippet(text));
    },
    onOpenFile: (path, line) => openFiles({ path, line }),
  });
  initGit();
  initPorts();
  initFiles(filesHost);
  initChanges();
  initLinkChip();
  initActivity();
  initPalette({ onOpenPicker: openPickerByKind });
  initPickers();
  initProviders({ onOpenPicker: openPickerByKind });
  initMcp();
  initSkills();
  initCommands();
  initPin();
  initMemory();
  initSessions();
  initSettings({ onOpenPicker: openPickerByKind });
  initLocal();
  initQueue({ onFill: keepDraftAndFill });
  initPrompts();
  initQuickbar({ onOpenPicker: openPickerByKind });
  initBtw();
  initKeymapEditor(); // Settings → Keyboard shortcuts, and the key hints in the page
  initShortcuts({ newChat, openPicker: openPickerByKind, toggleTheme, enhance: enhanceMessage, toggleInspector, toggleSidebar, openFiles });
  renderStarters();

  loadInitialState();
  syncAppearance();

  connectEvents({
    onMessage: handleEvent,
    onConnect: () => setConnected(true),
    onDisconnect: () => {
      setConnected(false);
      invalidateSnapshot();
    },
    onResync: invalidateSnapshot,
    onUnauthorized: recoverToken,
    onGone: projectGone,
    onServerLost: serverLost,
  });

  // Focus the composer on desktop so typing just works.
  if (window.matchMedia('(min-width: 961px)').matches) $('prompt')?.focus();

  // Type anywhere to start writing.
  document.addEventListener('keydown', (e) => {
    if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || e.key.length !== 1) return;
    if (document.body.classList.contains('has-modal')) return;
    if (e.target.closest?.('input, textarea, [contenteditable="true"]')) return;
    $('prompt')?.focus();
  });

  window.jarvisRemote = { store, submitPrompt, attach: openFilePicker, transport: transportMode };
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', boot);
} else {
  boot();
}
