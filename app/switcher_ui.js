/* Codex Account Switcher — injected floating UI (Shadow DOM, no external assets). */
(function () {
  if (window.__codexSwitcherInstalled) {
    return;
  }
  window.__codexSwitcherInstalled = true;

  var MAX_ACCOUNTS = 100;
  var state = null;
  var mounted = false;
  var panelOpen = false;
  var host, shadow, refs = {};
  var pendingSwitch = null;
  var pendingSwitchTimer = null;
  var pendingAdd = false;
  var pendingAddTimer = null;
  var activeNotice = null;
  var lastNoticeId = null;
  var noticeTimer = null;
  var refreshSpinUntil = 0;
  var dragState = null;
  var dragMoved = false;
  var posCustom = false;
  var STORAGE_KEY = 'codexSwitcher.pos.v1';

  var CSS = `
  * { box-sizing: border-box; }
  :host { all: initial; }
  .wrap {
    position: relative;
    font-family: 'Segoe UI Variable Text', 'Segoe UI', system-ui, -apple-system, BlinkMacSystemFont, Roboto, sans-serif;
    font-size: 13px;
    line-height: 1.35;
    color: #0f172a;
    -webkit-font-smoothing: antialiased;
    text-align: left;
    direction: ltr;
  }
  button { font: inherit; color: inherit; background: none; border: 0; padding: 0; margin: 0; cursor: pointer; }
  button:disabled { cursor: default; opacity: .55; }
  svg { display: block; }

  .pill {
    display: flex; align-items: center; gap: 9px;
    height: 48px; padding: 5px 12px 5px 6px;
    border-radius: 999px;
    background: rgba(255,255,255,.96);
    border: 1px solid rgba(15,23,42,.13);
    box-shadow: 0 8px 24px rgba(15,23,42,.14), 0 1px 3px rgba(15,23,42,.08);
    backdrop-filter: blur(14px) saturate(1.25);
    transition: box-shadow .16s ease, transform .16s ease, border-color .16s ease;
    max-width: 290px;
    touch-action: none;
    user-select: none;
    -webkit-user-select: none;
  }
  .pill:hover { box-shadow: 0 10px 28px rgba(15,23,42,.18), 0 1px 3px rgba(15,23,42,.08); border-color: rgba(15,23,42,.2); transform: translateY(-1px); }
  .pill:active { transform: translateY(0); }
  .pill .avatar { width: 36px; height: 36px; font-size: 14px; }
  .pill-text { display: flex; flex-direction: column; align-items: flex-start; min-width: 0; gap: 1px; }
  .pill-email { font-size: 12.5px; font-weight: 650; color: #0f172a; max-width: 165px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; letter-spacing: -.005em; }
  .pill-sub { font-size: 10.5px; font-weight: 550; color: #64748b; white-space: nowrap; display: flex; align-items: center; gap: 4px; }
  .pill-sub.warn { color: #c2410c; }
  .pill-sub.bad { color: #dc2626; }
  .dot { width: 6px; height: 6px; border-radius: 50%; background: #22c55e; display: inline-block; flex: none; }
  .dot.amber { background: #f59e0b; }
  .dot.red { background: #ef4444; }
  .pill .chev { color: #94a3b8; margin-left: 1px; transition: transform .18s ease; }
  .pill[aria-expanded="true"] .chev { transform: rotate(180deg); }

  .avatar {
    width: 32px; height: 32px; border-radius: 50%; flex: none;
    display: inline-flex; align-items: center; justify-content: center;
    color: #fff; font-weight: 700; font-size: 13px; letter-spacing: -.02em;
    box-shadow: inset 0 0 0 1px rgba(255,255,255,.25);
  }

  .panel {
    position: absolute; right: 0; bottom: calc(100% + 10px);
    width: 388px; max-width: calc(100vw - 24px);
    max-height: min(74vh, 640px);
    display: flex; flex-direction: column;
    background: rgba(255,255,255,.97);
    border: 1px solid rgba(15,23,42,.11);
    border-radius: 18px;
    box-shadow: 0 20px 56px rgba(15,23,42,.22), 0 2px 8px rgba(15,23,42,.08);
    backdrop-filter: blur(18px) saturate(1.3);
    overflow: hidden;
    transform-origin: bottom right;
    opacity: 0; visibility: hidden; pointer-events: none;
    transform: translateY(8px) scale(.98);
    transition: opacity .16s ease, transform .16s ease, visibility 0s linear .16s;
  }
  .panel.open { opacity: 1; visibility: visible; pointer-events: auto; transform: none; transition: opacity .16s ease, transform .16s ease, visibility 0s; }
  .panel.below { top: calc(100% + 10px); bottom: auto; }
  .panel.align-left { right: auto; left: 0; }

  .panel-head {
    display: flex; align-items: center; gap: 8px;
    padding: 14px 16px 10px 16px; flex: none;
  }
  .panel-title { font-size: 14.5px; font-weight: 700; letter-spacing: -.01em; color: #0f172a; }
  .count { font-size: 11px; font-weight: 600; color: #64748b; background: #f1f5f9; border-radius: 999px; padding: 2px 8px; }
  .spacer { flex: 1; }
  .icon-btn { width: 28px; height: 28px; border-radius: 8px; display: inline-flex; align-items: center; justify-content: center; color: #64748b; transition: background .12s ease, color .12s ease; }
  .icon-btn:hover { background: #f1f5f9; color: #0f172a; }
  .icon-btn.spin svg { animation: spin .7s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }

  .controls { padding: 0 16px 10px 16px; flex: none; }
  .auto-row {
    display: flex; align-items: center; gap: 10px;
    padding: 9px 11px; border-radius: 12px;
    background: #f8fafc; border: 1px solid rgba(15,23,42,.06);
  }
  .auto-label { flex: 1; min-width: 0; }
  .auto-title { font-size: 12.5px; font-weight: 650; color: #1e293b; }
  .auto-sub { font-size: 10.5px; color: #64748b; margin-top: 1px; }
  .auto-row + .auto-row { margin-top: 6px; }
  .switch { width: 36px; height: 21px; border-radius: 999px; background: #cbd5e1; position: relative; flex: none; transition: background .16s ease; }
  .switch::after { content: ''; position: absolute; top: 2px; left: 2px; width: 17px; height: 17px; border-radius: 50%; background: #fff; box-shadow: 0 1px 3px rgba(15,23,42,.25); transition: transform .16s ease; }
  .switch.on { background: #2f7df6; }
  .switch.on::after { transform: translateX(15px); }

  .banners { padding: 0 16px; flex: none; }
  .banner { border-radius: 12px; padding: 9px 11px; margin-bottom: 9px; font-size: 12px; line-height: 1.35; display: flex; gap: 8px; align-items: flex-start; }
  .banner.info { background: #eff6ff; border: 1px solid #bfdbfe; color: #1e40af; }
  .banner.good { background: #f0fdf4; border: 1px solid #bbf7d0; color: #166534; }
  .banner.warn { background: #fffbeb; border: 1px solid #fde68a; color: #92400e; }
  .banner.error { background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; }
  .banner-body { flex: 1; min-width: 0; }
  .banner-title { font-weight: 650; }
  .banner-sub { opacity: .82; font-size: 11px; margin-top: 2px; }
  .banner-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 7px; }
  .small-btn { font-size: 11px; font-weight: 650; padding: 4px 9px; border-radius: 8px; background: rgba(255,255,255,.75); border: 1px solid currentColor; color: inherit; transition: background .12s ease; }
  .small-btn:hover { background: #fff; }
  .small-btn.primary { background: #2f7df6; border-color: #2f7df6; color: #fff; }
  .small-btn.primary:hover { background: #2368d8; }
  .spinner { width: 13px; height: 13px; border-radius: 50%; border: 2px solid currentColor; border-right-color: transparent; animation: spin .7s linear infinite; flex: none; margin-top: 2px; opacity: .8; }

  .list { padding: 2px 10px 10px 10px; overflow-y: auto; overflow-x: hidden; flex: 1 1 auto; min-height: 60px; overscroll-behavior: contain; }
  .list::-webkit-scrollbar { width: 8px; }
  .list::-webkit-scrollbar-thumb { background: rgba(100,116,139,.28); border-radius: 999px; border: 2px solid transparent; background-clip: padding-box; }
  .list::-webkit-scrollbar-thumb:hover { background: rgba(100,116,139,.45); border: 2px solid transparent; background-clip: padding-box; }

  .card {
    position: relative; display: block; width: 100%; text-align: left;
    padding: 10px 11px 9px 11px; margin: 4px 0; border-radius: 13px;
    border: 1px solid transparent; background: transparent;
    transition: background .12s ease, border-color .12s ease, box-shadow .12s ease;
  }
  .card.clickable:hover { background: #f8fafc; border-color: rgba(15,23,42,.08); }
  .card.clickable:active { background: #f1f5f9; }
  .card.active { background: #f3f8ff; border-color: rgba(47,125,246,.28); }
  .card.best { border-color: rgba(22,163,74,.38); box-shadow: 0 0 0 1px rgba(22,163,74,.10) inset; }
  .card.active.best { border-color: rgba(47,125,246,.4); box-shadow: 0 0 0 1px rgba(22,163,74,.16) inset; }
  .card.disabled { opacity: .72; }
  .card-top { display: flex; align-items: center; gap: 9px; }
  .who { flex: 1; min-width: 0; }
  .email { font-size: 12.5px; font-weight: 650; color: #0f172a; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; letter-spacing: -.005em; }
  .name { font-size: 11px; color: #64748b; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; margin-top: 1px; }
  .badges { display: flex; flex-direction: column; align-items: flex-end; gap: 3px; flex: none; }
  .badge { font-size: 9.5px; font-weight: 700; letter-spacing: .02em; padding: 2px 6px; border-radius: 999px; white-space: nowrap; line-height: 1.3; }
  .badge.plan { background: #eef2f7; color: #475569; }
  .badge.plan.paid { background: linear-gradient(135deg, #2563eb, #7c3aed); color: #fff; }
  .badge.best { background: #dcfce7; color: #15803d; }
  .badge.active { background: #dbeafe; color: #1d4ed8; }

  .limits { margin-top: 8px; display: flex; flex-direction: column; gap: 6px; }
  .limit-row { display: flex; flex-direction: column; gap: 3px; }
  .limit-top { display: flex; align-items: baseline; gap: 6px; }
  .wlabel { font-size: 10.5px; font-weight: 650; color: #64748b; min-width: 38px; }
  .bar { flex: 1; height: 6px; border-radius: 999px; background: #e8edf4; overflow: hidden; align-self: center; }
  .bar > i { display: block; height: 100%; border-radius: 999px; transition: width .3s ease; }
  .bar > i.good { background: linear-gradient(90deg, #22c55e, #10b981); }
  .bar > i.mid { background: linear-gradient(90deg, #f59e0b, #f97316); }
  .bar > i.low { background: linear-gradient(90deg, #ef4444, #dc2626); }
  .bar > i.blue { background: linear-gradient(90deg, #4f9cf9, #2f7df6); }
  .wpct { font-size: 11px; font-weight: 700; color: #1e293b; min-width: 34px; text-align: right; font-variant-numeric: tabular-nums; }
  .wpct.mid { color: #b45309; }
  .wpct.low { color: #dc2626; }
  .limit-sub { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding-left: 44px; font-size: 10px; color: #94a3b8; }
  .limit-sub .used { color: #94a3b8; }
  .card-foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: 7px; font-size: 10.5px; color: #64748b; }
  .card-hint { color: #2f7df6; font-weight: 650; opacity: 0; transition: opacity .12s ease; }
  .card.clickable:hover .card-hint { opacity: 1; }
  .card.active .card-hint { opacity: 1; color: #64748b; font-weight: 550; }
  .card.best .card-hint { opacity: 1; }
  .link-btn { color: #2f7df6; font-weight: 650; font-size: 11px; padding: 3px 6px; border-radius: 6px; }
  .link-btn:hover { background: #eff6ff; }
  .limit-error { font-size: 10.5px; color: #b45309; padding-left: 44px; }
  .muted-line { font-size: 11px; color: #94a3b8; padding-left: 44px; margin-top: 6px; display: flex; align-items: center; gap: 5px; }

  .empty { text-align: center; padding: 26px 16px 22px 16px; color: #64748b; }
  .empty-title { font-size: 13px; font-weight: 650; color: #334155; }
  .empty-sub { font-size: 11.5px; margin-top: 4px; }

  .panel-foot { flex: none; padding: 10px 14px 12px 14px; border-top: 1px solid rgba(15,23,42,.07); background: rgba(248,250,252,.7); }
  .add-btn {
    width: 100%; height: 36px; border-radius: 11px;
    display: flex; align-items: center; justify-content: center; gap: 7px;
    background: #2f7df6; color: #fff; font-size: 12.5px; font-weight: 650;
    box-shadow: 0 2px 8px rgba(47,125,246,.28), inset 0 1px 0 rgba(255,255,255,.18);
    transition: background .12s ease, transform .1s ease, box-shadow .12s ease;
  }
  .add-btn:hover { background: #2368d8; box-shadow: 0 4px 12px rgba(47,125,246,.32); }
  .add-btn:active { transform: translateY(1px); }
  .add-btn:disabled { background: #94a3b8; box-shadow: none; opacity: .7; }
  .foot-note { margin-top: 7px; font-size: 10.5px; color: #94a3b8; text-align: center; line-height: 1.3; }

  .toast {
    position: absolute; right: 0; bottom: calc(100% + 10px);
    max-width: 320px; padding: 9px 12px; border-radius: 12px;
    background: rgba(15,23,42,.94); color: #fff; font-size: 12px; line-height: 1.35;
    box-shadow: 0 12px 32px rgba(15,23,42,.28);
    opacity: 0; transform: translateY(5px); pointer-events: none;
    transition: opacity .18s ease, transform .18s ease;
  }
  .toast.show { opacity: 1; transform: none; }
  .toast.error { background: #b91c1c; }
  .toast.good { background: #166534; }
  .toast.below { top: calc(100% + 10px); bottom: auto; }
  .toast.align-left { right: auto; left: 0; }
  `;

  var SHELL = `
  <div class="wrap">
    <div class="toast" id="toast" role="status"></div>
    <div class="panel" id="panel" role="dialog" aria-label="Аккаунты Codex" aria-hidden="true">
      <div class="panel-head">
        <span class="panel-title">Аккаунты Codex</span>
        <span class="count" id="count">0 / 100</span>
        <span class="spacer"></span>
        <button class="icon-btn" id="refresh" data-action="refresh" title="Обновить лимиты" aria-label="Обновить лимиты">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/></svg>
        </button>
      </div>
      <div class="controls" id="controls"></div>
      <div class="banners" id="banners"></div>
      <div class="list" id="list"></div>
      <div class="panel-foot" id="foot"></div>
    </div>
    <button class="pill" id="pill" aria-haspopup="dialog" aria-expanded="false" title="Аккаунты Codex"></button>
  </div>`;

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function send(action) {
    try {
      if (typeof window.__codexSwitcherSend === 'function') {
        window.__codexSwitcherSend(JSON.stringify(action));
      }
    } catch (e) { /* binding unavailable during navigation */ }
  }

  function avatarColor(seed) {
    var s = String(seed || '?');
    var h = 0;
    for (var i = 0; i < s.length; i++) h = ((h << 5) - h + s.charCodeAt(i)) | 0;
    var palette = [
      ['#2563eb', '#3b82f6'], ['#7c3aed', '#a855f7'], ['#0d9488', '#14b8a6'],
      ['#ea580c', '#f97316'], ['#db2777', '#ec4899'], ['#4f46e5', '#6366f1'],
      ['#0284c7', '#0ea5e9'], ['#16a34a', '#22c55e'], ['#b45309', '#d97706'],
      ['#be123c', '#e11d48']
    ];
    var p = palette[Math.abs(h) % palette.length];
    return 'linear-gradient(135deg,' + p[0] + ',' + p[1] + ')';
  }

  function initialFor(p) {
    var src = (p.name || p.email || '?').trim();
    var ch = Array.from(src)[0] || '?';
    return ch.toUpperCase();
  }

  function localPart(email) {
    if (!email) return 'Аккаунт';
    var i = String(email).indexOf('@');
    return i > 0 ? email.slice(0, i) : email;
  }

  function plural(n, one, few, many) {
    var m10 = n % 10, m100 = n % 100;
    if (m10 === 1 && m100 !== 11) return one;
    if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) return few;
    return many;
  }

  function formatReset(w) {
    var ts = w.reset_at;
    if (!ts && w.reset_after != null) ts = (state && state.server_now ? state.server_now : Date.now() / 1000) + Number(w.reset_after || 0);
    if (!ts) return '';
    var diff = Math.max(0, Math.round(Number(ts) - Date.now() / 1000));
    if (diff <= 45) return 'сброс скоро';
    if (diff < 3600) {
      var m = Math.round(diff / 60);
      return 'сброс через ' + Math.max(1, m) + ' ' + plural(m, 'мин', 'мин', 'мин');
    }
    if (diff < 86400) {
      var h = Math.floor(diff / 3600), mm = Math.round((diff % 3600) / 60);
      if (mm === 60) { h += 1; mm = 0; }
      return 'сброс через ' + h + ' ч' + (mm ? ' ' + mm + ' мин' : '');
    }
    var d = Math.floor(diff / 86400), hh = Math.floor((diff % 86400) / 3600);
    return 'сброс через ' + d + ' ' + plural(d, 'день', 'дня', 'дней') + (hh ? ' ' + hh + ' ч' : '');
  }

  function planLabel(plan) {
    var p = String(plan || '').toLowerCase();
    if (!p) return '—';
    return p.charAt(0).toUpperCase() + p.slice(1);
  }

  function isPaidPlan(plan) {
    var p = String(plan || '').toLowerCase();
    return p !== '' && p !== 'free';
  }

  function scoreClass(remaining) {
    if (remaining <= 10) return 'low';
    if (remaining <= 30) return 'mid';
    return 'good';
  }

  function showNotice(notice) {
    if (!notice || !notice.text) return;
    activeNotice = { id: notice.id || String(Date.now()), text: notice.text, level: notice.level || 'info' };
    if (noticeTimer) clearTimeout(noticeTimer);
    noticeTimer = setTimeout(function () {
      activeNotice = null;
      renderNotice();
      if (panelOpen) renderPanel();
    }, 6500);
  }

  function renderNotice() {
    if (!refs.toast) return;
    var show = activeNotice && !panelOpen;
    if (show) {
      refs.toast.textContent = activeNotice.text;
      refs.toast.className = 'toast show' + (activeNotice.level === 'error' ? ' error' : activeNotice.level === 'good' ? ' good' : '');
      placeFloating();
    } else {
      refs.toast.className = 'toast';
    }
  }

  function activeProfile() {
    if (!state || !state.profiles) return null;
    for (var i = 0; i < state.profiles.length; i++) {
      if (state.profiles[i].active) return state.profiles[i];
    }
    return state.profiles[0] || null;
  }

  function renderPill() {
    var p = activeProfile();
    if (!p) {
      refs.pill.innerHTML = '<span class="avatar" style="background:linear-gradient(135deg,#64748b,#94a3b8)">+</span>' +
        '<span class="pill-text"><span class="pill-email">Аккаунты Codex</span><span class="pill-sub">Добавить аккаунт</span></span>' +
        '<span class="chev"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 15 12 9 18 15"/></svg></span>';
      return;
    }
    var sub, subClass = '', dot = '';
    if (p.exhausted) {
      sub = 'Лимит исчерпан';
      subClass = ' bad';
      dot = '<span class="dot red"></span>';
    } else if (p.has_usage) {
      var mainWin = p.windows && p.windows.length ? p.windows[0] : null;
      var rem = mainWin ? mainWin.remaining : p.score;
      sub = planLabel(p.plan) + ' · осталось ' + rem + '%';
      if (p.plan && p.plan.toLowerCase() !== 'free') sub = planLabel(p.plan) + ' · ' + rem + '%';
      if (rem <= 10) { subClass = ' bad'; dot = '<span class="dot red"></span>'; }
      else if (rem <= 30) { subClass = ' warn'; dot = '<span class="dot amber"></span>'; }
      else dot = '<span class="dot"></span>';
    } else {
      sub = planLabel(p.plan) + ' · лимиты…';
      dot = '<span class="dot" style="background:#cbd5e1"></span>';
    }
    refs.pill.innerHTML =
      '<span class="avatar" style="background:' + avatarColor(p.email || p.id) + '">' + esc(initialFor(p)) + '</span>' +
      '<span class="pill-text"><span class="pill-email">' + esc(localPart(p.email)) + '</span>' +
      '<span class="pill-sub' + subClass + '">' + dot + esc(sub) + '</span></span>' +
      '<span class="chev"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 15 12 9 18 15"/></svg></span>';
  }

  function renderControls() {
    var on = state && state.auto_switch;
    var cont = state && state.auto_continue;
    refs.controls.innerHTML =
      '<div class="auto-row">' +
        '<div class="auto-label"><div class="auto-title">Авто-переключение при лимите</div>' +
        '<div class="auto-sub">' + (on ? 'При исчерпании лимита активный аккаунт сменится на самый свободный' : 'Выключено — аккаунты переключаются только вручную') + '</div></div>' +
        '<button class="switch' + (on ? ' on' : '') + '" data-action="toggle_auto" role="switch" aria-checked="' + (on ? 'true' : 'false') + '" aria-label="Авто-переключение"></button>' +
      '</div>' +
      '<div class="auto-row">' +
        '<div class="auto-label"><div class="auto-title">Авто-«Продолжай» после переключения</div>' +
        '<div class="auto-sub">' + (cont ? 'После смены аккаунта активные чаты сами получат «Продолжай»' : 'Выключено — после смены аккаунта чаты не продолжаются сами') + '</div></div>' +
        '<button class="switch' + (cont ? ' on' : '') + '" data-action="toggle_auto_continue" role="switch" aria-checked="' + (cont ? 'true' : 'false') + '" aria-label="Авто-Продолжай после переключения"></button>' +
      '</div>';
  }

  function renderBanners() {
    var html = '';
    var busy = state && state.busy;
    if (busy) {
      if (busy.kind === 'login') {
        html += '<div class="banner info"><div class="spinner"></div><div class="banner-body">' +
          '<div class="banner-title">Вход в аккаунт…</div>' +
          '<div class="banner-sub">Данные вводятся автоматически в фоне. Если понадобится браузер — нажмите «Открыть в браузере».</div>' +
          '<div class="banner-actions"><button class="small-btn primary" data-action="login_open_url">Открыть в браузере</button>' +
          '<button class="small-btn" data-action="login_cancel">Отмена</button></div>' +
          '</div></div>';
      } else if (busy.kind === 'switch') {
        html += '<div class="banner info"><div class="spinner"></div><div class="banner-body">' +
          '<div class="banner-title">' + esc(busy.text || 'Переключаю аккаунт…') + '</div>' +
          '<div class="banner-sub">Приложение перезапустится, чат и контекст сохранятся.</div></div></div>';
      } else if (busy.kind === 'refresh') {
        html += '<div class="banner info"><div class="spinner"></div><div class="banner-body">' +
          '<div class="banner-title">' + esc(busy.text || 'Обновляю лимиты…') + '</div></div></div>';
      }
    }
    if (state && state.net_error) {
      html += '<div class="banner warn"><div class="banner-body">' +
        '<div class="banner-title">' + esc(state.net_error) + '</div>' +
        '<div class="banner-sub">Показаны последние известные лимиты. Когда доступ появится, обновление продолжится само.</div></div></div>';
    }
    if (activeNotice && panelOpen) {
      var lvl = activeNotice.level === 'error' ? 'error' : activeNotice.level === 'good' ? 'good' : activeNotice.level === 'warn' ? 'warn' : 'info';
      html += '<div class="banner ' + lvl + '"><div class="banner-body"><div class="banner-title">' + esc(activeNotice.text) + '</div></div></div>';
    }
    refs.banners.innerHTML = html;
    refs.banners.style.display = html ? 'block' : 'none';
  }

  function renderCard(p) {
    var cls = 'card';
    var clickable = !p.active && !(state && state.busy) && !pendingSwitch && !pendingAdd;
    if (p.active) cls += ' active';
    if (p.best) cls += ' best';
    if (clickable) cls += ' clickable';
    var isPending = pendingSwitch === p.id;
    if (!clickable && !p.active) cls += ' disabled';

    var badges = '';
    badges += '<span class="badge plan' + (isPaidPlan(p.plan) ? ' paid' : '') + '">' + esc(p.plan_label || planLabel(p.plan)) + '</span>';
    if (p.best) badges += '<span class="badge best">Лучший</span>';
    if (p.active) badges += '<span class="badge active">Активный</span>';

    var limitsHtml = '';
    if (p.has_usage && p.windows && p.windows.length) {
      for (var i = 0; i < p.windows.length; i++) {
        var w = p.windows[i];
        var rem = Math.max(0, Math.min(100, Number(w.remaining) || 0));
        var cc = scoreClass(rem);
        limitsHtml += '<div class="limit-row">' +
          '<div class="limit-top"><span class="wlabel">' + esc(w.label) + '</span>' +
          '<span class="bar"><i class="' + cc + '" style="width:' + rem + '%"></i></span>' +
          '<span class="wpct ' + (cc === 'low' ? 'low' : cc === 'mid' ? 'mid' : '') + '">' + rem + '%</span></div>' +
          '<div class="limit-sub"><span class="used">использовано ' + (Number(w.used) || 0) + '%</span><span>' + esc(formatReset(w)) + '</span></div>' +
          '</div>';
      }
    } else if (!p.has_usage && !p.usage_error) {
      limitsHtml += '<div class="muted-line"><span class="spinner" style="width:11px;height:11px;margin-top:0"></span> Загружаю лимиты…</div>';
    } else if (!p.has_usage && p.usage_error) {
      var noUsageErr = (state && state.net_error) ? 'нет связи с chatgpt.com — лимиты появятся после подключения' : p.usage_error;
      limitsHtml += '<div class="limit-error">Лимиты недоступны: ' + esc(noUsageErr) + '</div>';
    }
    if (p.has_usage && p.usage_error && !(state && state.net_error)) {
      limitsHtml += '<div class="limit-error">Обновление не удалось: ' + esc(p.usage_error) + '</div>';
    }

    var foot = '';
    if (isPending) foot = '<span>Переключаю…</span>';
    else if (p.active) foot = '<span>' + (p.exhausted ? 'Лимит исчерпан — выберите другой аккаунт' : 'Сейчас используется') + '</span>';
    else if (p.exhausted) foot = '<span>Лимит исчерпан</span>';
    else foot = '<span></span>';
    var hint = '';
    if (!p.active && !isPending && clickable) hint = '<span class="card-hint">Переключиться →</span>';
    if (!p.active && !isPending && !clickable && !p.exhausted) hint = '';

    return '<div class="' + cls + '" data-action="' + (clickable ? 'switch' : '') + '" data-id="' + esc(p.id) + '" role="button" tabindex="' + (clickable ? '0' : '-1') + '"' + (p.active ? ' aria-current="true"' : '') + '>' +
      '<div class="card-top">' +
        '<span class="avatar" style="background:' + avatarColor(p.email || p.id) + '">' + esc(initialFor(p)) + '</span>' +
        '<div class="who"><div class="email">' + esc(p.email || 'Аккаунт') + '</div>' + (p.name ? '<div class="name">' + esc(p.name) + '</div>' : '') + '</div>' +
        '<div class="badges">' + badges + '</div>' +
      '</div>' +
      '<div class="limits">' + limitsHtml + '</div>' +
      '<div class="card-foot">' + foot + hint + '</div>' +
    '</div>';
  }

  function renderPanel() {
    if (!refs.panel) return;
    refs.panel.classList.toggle('open', panelOpen);
    refs.panel.setAttribute('aria-hidden', panelOpen ? 'false' : 'true');
    refs.pill.setAttribute('aria-expanded', panelOpen ? 'true' : 'false');
    if (!panelOpen) return;
    if (!state) {
      refs.list.innerHTML = '<div class="empty"><div class="empty-title">Подключение…</div></div>';
      return;
    }
    refs.count.textContent = (state.profiles ? state.profiles.length : 0) + ' / ' + (state.max_accounts || MAX_ACCOUNTS);
    renderControls();
    renderBanners();
    var scrollTop = refs.list.scrollTop;
    var profiles = state.profiles || [];
    if (!profiles.length) {
      refs.list.innerHTML = '<div class="empty"><div class="empty-title">Пока нет аккаунтов</div><div class="empty-sub">Нажмите «Добавить аккаунт», чтобы войти.</div></div>';
    } else {
      var html = '';
      for (var i = 0; i < profiles.length; i++) html += renderCard(profiles[i]);
      refs.list.innerHTML = html;
      refs.list.scrollTop = scrollTop;
    }
    var busy = state.busy || null;
    var loginBusy = busy && busy.kind === 'login';
    var switchBusy = busy && busy.kind === 'switch';
    var limitReached = profiles.length >= (state.max_accounts || MAX_ACCOUNTS);
    var addDisabled = loginBusy || switchBusy || limitReached || pendingAdd || !!pendingSwitch;
    var addLabel = pendingAdd && !loginBusy ? 'Открываю браузер…' : loginBusy ? 'Идёт вход…' : 'Добавить аккаунт';
    var note = limitReached ? 'Достигнут лимит ' + (state.max_accounts || MAX_ACCOUNTS) + ' аккаунтов' :
      'Вход в аккаунт · токены шифруются DPAPI · до ' + (state.max_accounts || MAX_ACCOUNTS) + ' аккаунтов';
    refs.foot.innerHTML = '<button class="add-btn" data-action="add_account"' + (addDisabled ? ' disabled' : '') + '>' +
      '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>' +
      esc(addLabel) + '</button><div class="foot-note">' + esc(note) + '</div>';

    var nowMs = Date.now();
    refs.refresh.classList.toggle('spin', state.busy && state.busy.kind === 'refresh' || nowMs < refreshSpinUntil);
    placeFloating();
  }

  function render() {
    if (!mounted) return;
    renderPill();
    renderNotice();
    renderPanel();
  }

  function setPanelOpen(v) {
    panelOpen = !!v;
    renderPanel();
    renderNotice();
  }

  function flashLocal(text, level) {
    showNotice({ id: 'local-' + Date.now(), text: text, level: level || 'info' });
    renderNotice();
    if (panelOpen) renderBanners();
  }

  // ---------------------------------------------------------------- pill drag / saved position
  function clampPos(x, y) {
    var rect = host.getBoundingClientRect();
    var w = rect.width || 200, h = rect.height || 48;
    return {
      x: Math.max(0, Math.min(Math.max(0, window.innerWidth - w), x)),
      y: Math.max(0, Math.min(Math.max(0, window.innerHeight - h), y))
    };
  }

  function setPos(x, y) {
    var p = clampPos(x, y);
    posCustom = true;
    host.style.left = p.x + 'px';
    host.style.top = p.y + 'px';
    host.style.right = 'auto';
    host.style.bottom = 'auto';
    return p;
  }

  function loadPos() {
    try {
      var raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return;
      var p = JSON.parse(raw);
      if (p && typeof p.x === 'number' && typeof p.y === 'number') setPos(p.x, p.y);
    } catch (e) { /* storage unavailable */ }
  }

  function savePos(x, y) {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify({ x: Math.round(x), y: Math.round(y) })); } catch (e) {}
  }

  function placeFloating() {
    if (!refs.panel || !refs.pill) return;
    var r = refs.pill.getBoundingClientRect();
    var need = 388;
    var roomLeft = r.right - 8;
    var roomRight = window.innerWidth - r.left - 8;
    var alignLeft = roomLeft < need && roomRight > roomLeft;
    if (panelOpen) {
      refs.panel.classList.remove('below', 'align-left');
      var ph = refs.panel.offsetHeight || 0;
      if (r.top - 12 < ph && (window.innerHeight - r.bottom - 12) > (r.top - 12)) refs.panel.classList.add('below');
      if (alignLeft) refs.panel.classList.add('align-left');
    }
    if (refs.toast) {
      refs.toast.classList.remove('below', 'align-left');
      if (r.top < 90 && (window.innerHeight - r.bottom) > r.top) refs.toast.classList.add('below');
      if (alignLeft) refs.toast.classList.add('align-left');
    }
  }

  function onPillPointerDown(e) {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    var rect = host.getBoundingClientRect();
    dragState = {
      id: e.pointerId,
      startX: e.clientX,
      startY: e.clientY,
      origX: rect.left,
      origY: rect.top,
      moved: false,
      lastX: rect.left,
      lastY: rect.top
    };
    dragMoved = false;
    try { refs.pill.setPointerCapture(e.pointerId); } catch (err) {}
  }

  function onPillPointerMove(e) {
    if (!dragState || e.pointerId !== dragState.id) return;
    var dx = e.clientX - dragState.startX;
    var dy = e.clientY - dragState.startY;
    if (!dragState.moved && Math.abs(dx) + Math.abs(dy) < 5) return;
    dragState.moved = true;
    dragMoved = true;
    var p = setPos(dragState.origX + dx, dragState.origY + dy);
    dragState.lastX = p.x;
    dragState.lastY = p.y;
    placeFloating();
    if (e.cancelable) e.preventDefault();
  }

  function onPillPointerUp(e) {
    if (!dragState || e.pointerId !== dragState.id) return;
    var st = dragState;
    dragState = null;
    try { refs.pill.releasePointerCapture(e.pointerId); } catch (err) {}
    if (st.moved) {
      savePos(st.lastX, st.lastY);
      // The click that follows this pointerup must not toggle the panel.
      setTimeout(function () { dragMoved = false; }, 0);
    } else {
      dragMoved = false;
    }
  }

  function onPanelClick(e) {
    var el = e.target.closest ? e.target.closest('[data-action]') : null;
    if (!el) return;
    var action = el.getAttribute('data-action');
    var id = el.getAttribute('data-id');
    if (action === 'switch' && id) {
      if (pendingSwitch || pendingAdd) return;
      if (state && state.busy) return;
      pendingSwitch = id;
      if (pendingSwitchTimer) clearTimeout(pendingSwitchTimer);
      pendingSwitchTimer = setTimeout(function () { pendingSwitch = null; renderPanel(); }, 3000);
      send({ type: 'switch', id: id });
      renderPanel();
    } else if (action === 'toggle_auto') {
      if (!state) return;
      var val = !state.auto_switch;
      state.auto_switch = val;
      send({ type: 'toggle_auto', value: val });
      renderPanel();
      renderPill();
    } else if (action === 'toggle_auto_continue') {
      if (!state) return;
      var cval = !state.auto_continue;
      state.auto_continue = cval;
      send({ type: 'toggle_auto_continue', value: cval });
      renderPanel();
    } else if (action === 'refresh') {
      refreshSpinUntil = Date.now() + 1500;
      send({ type: 'refresh' });
      renderPanel();
      if (activeNotice) { activeNotice = null; renderNotice(); }
    } else if (action === 'add_account') {
      if (pendingAdd) return;
      pendingAdd = true;
      if (pendingAddTimer) clearTimeout(pendingAddTimer);
      pendingAddTimer = setTimeout(function () {
        pendingAdd = false;
        if (!(state && state.busy && state.busy.kind === 'login')) renderPanel();
      }, 6000);
      send({ type: 'add_account' });
      renderPanel();
    } else if (action === 'login_open_url') {
      send({ type: 'login_open_url' });
      flashLocal('Ссылка для входа открывается в браузере…', 'info');
    } else if (action === 'login_cancel') {
      send({ type: 'login_cancel' });
      flashLocal('Отменяю вход…', 'info');
    }
  }

  function onPanelKey(e) {
    if (e.key === 'Escape') {
      setPanelOpen(false);
      e.preventDefault();
      e.stopPropagation();
      return;
    }
    if ((e.key === 'Enter' || e.key === ' ') && e.target && e.target.getAttribute && e.target.getAttribute('data-action') === 'switch') {
      e.preventDefault();
      e.stopPropagation();
      e.target.click();
      return;
    }
    // Keep keystrokes inside the panel from reaching app-level shortcuts.
    e.stopPropagation();
  }

  function mount() {
    if (mounted) return;
    if (!document.documentElement) return;
    host = document.createElement('div');
    host.id = 'codex-account-switcher-root';
    host.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483647;pointer-events:none;';
    shadow = host.attachShadow({ mode: 'open' });
    shadow.innerHTML = '<style>' + CSS + '</style>' + SHELL;
    var wrap = shadow.querySelector('.wrap');
    wrap.style.pointerEvents = 'auto';
    refs.wrap = wrap;
    refs.panel = shadow.getElementById('panel');
    refs.pill = shadow.getElementById('pill');
    refs.toast = shadow.getElementById('toast');
    refs.count = shadow.getElementById('count');
    refs.controls = shadow.getElementById('controls');
    refs.banners = shadow.getElementById('banners');
    refs.list = shadow.getElementById('list');
    refs.foot = shadow.getElementById('foot');
    refs.refresh = shadow.getElementById('refresh');

    refs.pill.addEventListener('click', function (e) {
      e.stopPropagation();
      if (dragMoved) { dragMoved = false; return; }
      setPanelOpen(!panelOpen);
    });
    refs.pill.addEventListener('pointerdown', onPillPointerDown);
    refs.pill.addEventListener('pointermove', onPillPointerMove);
    refs.pill.addEventListener('pointerup', onPillPointerUp);
    refs.pill.addEventListener('pointercancel', onPillPointerUp);
    window.addEventListener('resize', function () {
      if (posCustom) {
        var x = parseFloat(host.style.left) || 0;
        var y = parseFloat(host.style.top) || 0;
        setPos(x, y);
      }
      placeFloating();
    });
    refs.panel.addEventListener('click', onPanelClick);
    refs.panel.addEventListener('keydown', onPanelKey);
    // Stop app handlers from seeing interactions inside the widget.
    ['pointerdown', 'mousedown', 'mouseup', 'click', 'dblclick', 'contextmenu'].forEach(function (ev) {
      host.addEventListener(ev, function (e) { e.stopPropagation(); }, false);
    });
    host.addEventListener('keydown', function (e) { e.stopPropagation(); if (e.key === 'Escape') setPanelOpen(false); });
    host.addEventListener('keyup', function (e) { e.stopPropagation(); });
    host.addEventListener('wheel', function (e) { e.stopPropagation(); }, { passive: true });
    document.addEventListener('pointerdown', function (e) {
      if (!panelOpen) return;
      var path = e.composedPath ? e.composedPath() : [];
      if (path.indexOf(host) === -1) setPanelOpen(false);
    }, true);
    document.addEventListener('keydown', function (e) {
      if (panelOpen && e.key === 'Escape') setPanelOpen(false);
    }, true);

    (document.body || document.documentElement).appendChild(host);
    mounted = true;
    loadPos();
    render();
  }

  window.__codexSwitcherTogglePanel = function () {
    setPanelOpen(!panelOpen);
  };

  window.__codexSwitcherResetPos = function () {
    posCustom = false;
    try { localStorage.removeItem(STORAGE_KEY); } catch (e) {}
    host.style.left = '';
    host.style.top = '';
    host.style.right = '16px';
    host.style.bottom = '16px';
    placeFloating();
  };

  window.__codexSwitcherDestroy = function () {
    try {
      if (noticeTimer) { clearTimeout(noticeTimer); noticeTimer = null; }
      if (pendingSwitchTimer) { clearTimeout(pendingSwitchTimer); pendingSwitchTimer = null; }
      if (pendingAddTimer) { clearTimeout(pendingAddTimer); pendingAddTimer = null; }
      if (host && host.parentNode) host.parentNode.removeChild(host);
    } catch (e) {}
    host = null; shadow = null; refs = {}; state = null;
    mounted = false; panelOpen = false; pendingSwitch = null; pendingAdd = false;
    activeNotice = null; lastNoticeId = null; dragState = null; dragMoved = false; posCustom = false;
    window.__codexSwitcherInstalled = false;
  };

  window.__codexSwitcherUpdate = function (next) {
    if (!next || typeof next !== 'object') return;
    var prevBusy = state && state.busy ? state.busy.kind : null;
    var prevActive = state ? state.active_id : null;
    state = next;
    if (state.busy && state.busy.kind === 'login') pendingAdd = false;
    if (pendingSwitch && (state.active_id === pendingSwitch || (state.busy && state.busy.kind !== 'switch'))) {
      pendingSwitch = null;
    }
    if (state.notice && state.notice.text && state.notice.id !== lastNoticeId) {
      lastNoticeId = state.notice.id;
      showNotice(state.notice);
    }
    if (prevBusy === 'login' && !(state.busy && state.busy.kind === 'login')) pendingAdd = false;
    if (prevActive && state.active_id && prevActive !== state.active_id) pendingSwitch = null;
    render();
  };

  if (document.readyState === 'loading' || !document.body) {
    document.addEventListener('DOMContentLoaded', mount, { once: true });
  } else {
    mount();
  }
})();
