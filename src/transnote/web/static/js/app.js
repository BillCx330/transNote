import { api } from './api.js?v=20261203-concurrency2';
import { route, startRouter, navigate } from './router.js?v=20261203-concurrency2';
import { cycleTheme, applyTheme, getTheme, cycleAccent, accentLabel, applyAccent, setTheme } from './theme.js?v=20261203-concurrency2';
import { toast, esc } from './ui.js?v=20261203-concurrency2';
import overview from './pages/overview.js?v=20261203-concurrency2';
import newTask from './pages/new-task.js?v=20261203-concurrency2';
import runs from './pages/runs.js?v=20261203-concurrency2';
import courses from './pages/courses.js?v=20261203-concurrency2';
import courseDetail from './pages/course.js?v=20261203-concurrency2';
import reader from './pages/reader.js?v=20261203-concurrency2';
import settings from './pages/settings.js?v=20261203-concurrency2';
import about from './pages/about.js?v=20261203-concurrency2';
import welcome from './pages/welcome.js?v=20261203-concurrency2';

route('/', overview);
route('/new', newTask);
route('/runs', runs);
route('/courses', courses);
route('/courses/:id', courseDetail);
route('/courses/:id/episodes/:idx', reader);
route('/settings', settings);
route('/about', about);
route('/welcome', welcome);

const nav = {
  overview: '/',
  new: '/new',
  runs: '/runs',
  courses: '/courses',
  settings: '/settings',
  about: '/about',
};

function markNav(path) {
  const key = path === '/' ? 'overview'
    : path.startsWith('/new') ? 'new'
    : path.startsWith('/runs') ? 'runs'
    : path.startsWith('/courses') ? 'courses'
    : path.startsWith('/settings') ? 'settings'
    : path.startsWith('/about') ? 'about' : '';
  document.querySelectorAll('.nav-item[data-route]').forEach((a) => {
    const on = a.dataset.route === key;
    a.classList.toggle('active', on);
    if (on) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  });
}

const reduceMotion = matchMedia('(prefers-reduced-motion: reduce)');

function pop(el, frames, duration = 280) {
  if (!el || reduceMotion.matches || typeof el.animate !== 'function') return;
  el.animate(frames, { duration, easing: 'cubic-bezier(.2,.7,.2,1)' });
}

function setupTheme() {
  applyTheme();
  applyAccent();
  const btn = document.getElementById('theme-btn');
  const paint = () => {
    const cur = getTheme();
    btn.textContent = cur === 'dark' ? '☾' : cur === 'light' ? '☀' : '◐';
    btn.title = cur === 'light' ? '亮色主题' : cur === 'dark' ? '暗色主题' : '跟随系统（点击切换）';
  };
  paint();
  btn.addEventListener('click', () => cycleTheme());
  const accentBtn = document.getElementById('accent-btn');
  const paintAccent = () => {
    if (!accentBtn) return;
    const label = accentLabel();
    accentBtn.title = `强调色：${label}（点击切换）`;
    accentBtn.setAttribute('aria-label', `强调色：${label}，点击切换`);
  };
  accentBtn?.addEventListener('click', () => {
    const next = cycleAccent();
    toast(`强调色：${accentLabel(next)}`);
  });
  paintAccent();
  document.addEventListener('tn:accent', () => {
    paintAccent();
    pop(accentBtn?.querySelector('.accent-swatch'), [
      { transform: 'scale(.7) rotate(0deg)', opacity: .55 },
      { transform: 'scale(1.18) rotate(12deg)', opacity: 1 },
      { transform: 'scale(1) rotate(0deg)', opacity: 1 },
    ]);
  });
  document.addEventListener('tn:theme', () => {
    paint();
    pop(btn, [
      { transform: 'scale(.82) rotate(-18deg)' },
      { transform: 'scale(1.08) rotate(6deg)' },
      { transform: 'scale(1) rotate(0deg)' },
    ]);
  });
  const media = matchMedia('(prefers-color-scheme: dark)');
  media.addEventListener?.('change', () => { if (getTheme() === 'system') setTheme('system'); });
}

function setupHeaderMenu() {
  const header = document.getElementById('app-header');
  const nav = document.getElementById('topnav');
  const button = document.getElementById('menu-btn');
  if (!header || !nav || !button) return;
  const toggle = (open) => {
    const wasOpen = header.classList.contains('open');
    header.classList.toggle('open', open);
    button.setAttribute('aria-expanded', String(open));
    if (open && !wasOpen) {
      const first = nav.querySelector('.nav-item');
      if (first) {
        void nav.offsetHeight;
        first.focus({ preventScroll: true });
      }
    } else if (!open && wasOpen && nav.contains(document.activeElement)) {
      button.focus({ preventScroll: true });
    }
  };
  button.addEventListener('click', (e) => {
    e.stopPropagation();
    toggle(!header.classList.contains('open'));
  });
  nav.addEventListener('click', (e) => {
    if (e.target.closest('a')) toggle(false);
  });
  document.addEventListener('click', (e) => {
    if (!header.contains(e.target)) toggle(false);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') toggle(false);
  });
  window.addEventListener('resize', () => { if (innerWidth > 860) toggle(false); });
  document.addEventListener('tn:route', () => toggle(false));
}

const META_TTL_MS = 60_000;
let meta = null;
let metaAt = 0;
let metaVersion = 0;
let polling = false;
let tick = 0;
let lastFailed = null;

async function currentMeta() {
  if (meta && Date.now() - metaAt <= META_TTL_MS) return meta;
  const version = metaVersion;
  const info = await api.get('/api/meta');
  if (version === metaVersion) {
    meta = info;
    metaAt = Date.now();
  }
  return info;
}

function syncNavBadgeWidth() {
  const badge = document.getElementById('nav-failed');
  const item = badge?.closest('.nav-item');
  if (!item) return;
  const extra = badge.classList.contains('hidden') ? 0 : badge.offsetWidth + 4;
  item.style.setProperty('--nav-badge-extra', `${extra}px`);
}

async function refreshSidebar() {
  if (polling) return;
  polling = true;
  try {
    const info = await currentMeta();
    const running = await api.get('/api/running');
    const dot = document.getElementById('svc-dot');
    const text = document.getElementById('svc-text');
    const model = document.getElementById('svc-model');
    dot.className = `status-dot ${running.running ? 'busy' : ''}`;
    text.textContent = running.running ? '任务运行中' : '服务正常';
    model.textContent = `${info.model || '—'} · ${info.llm_preset || '默认'}`;
    if (++tick % 4 === 0) {
      const rows = await api.get('/api/status');
      const failed = rows.reduce((n, c) => n + (c.failed?.length || 0), 0);
      const badge = document.getElementById('nav-failed');
      const changed = lastFailed !== null && failed !== lastFailed;
      lastFailed = failed;
      badge.textContent = failed;
      badge.title = failed ? `${failed} 个失败项待处理` : '';
      badge.setAttribute('aria-label', failed ? `${failed} 个失败项待处理` : '');
      badge.classList.toggle('hidden', !failed);
      syncNavBadgeWidth();
      if (changed && failed) {
        pop(badge, [
          { transform: 'scale(.7)', opacity: .5 },
          { transform: 'scale(1.18)', opacity: 1 },
          { transform: 'scale(1)', opacity: 1 },
        ], 320);
      }
    }
  } catch (e) {
    const dot = document.getElementById('svc-dot');
    const text = document.getElementById('svc-text');
    dot.className = 'status-dot bad';
    text.textContent = '服务不可用';
    console.error(e);
  } finally {
    polling = false;
  }
}

function setupSearch() {
  const button = document.getElementById('search-btn');
  const root = document.getElementById('modal-root');
  if (!button || !root) return;
  const wrap = document.createElement('div');
  wrap.className = 'command-backdrop';
  wrap.hidden = true;
  wrap.innerHTML = `<div class="command-panel" role="dialog" aria-modal="true" aria-label="搜索">
    <input class="command-input" id="command-input" placeholder="搜索课程、分集或笔记内容…" autocomplete="off" spellcheck="false">
    <div class="command-results" id="command-results"></div>
  </div>`;
  root.appendChild(wrap);
  const input = wrap.querySelector('#command-input');
  const box = wrap.querySelector('#command-results');
  let items = [];
  let active = -1;
  let timer = null;
  let seq = 0;

  function close() {
    wrap.hidden = true;
    input.value = '';
    items = [];
    active = -1;
    box.innerHTML = '';
  }

  function open() {
    wrap.hidden = false;
    input.value = '';
    items = [];
    active = -1;
    box.innerHTML = '<div class="command-empty">输入关键词开始搜索</div>';
    input.focus();
  }

  function render() {
    if (!items.length) {
      box.innerHTML = '<div class="command-empty">没有匹配结果</div>';
      return;
    }
    box.innerHTML = items.map((x, i) => `<button class="command-item ${i === active ? 'active' : ''}" data-index="${i}">
      <span class="title">${esc(x.title)}</span>
      <span class="meta">${esc([x.type === 'course' ? '课程' : '分集', x.subtitle, x.type === 'episode' && x.has_note === false ? '尚未生成笔记' : x.snippet].filter(Boolean).join(' · '))}</span>
    </button>`).join('');
    box.querySelectorAll('.command-item').forEach((el) => {
      el.onclick = () => {
        const item = items[Number(el.dataset.index)];
        if (item) navigate(item.href);
        close();
      };
    });
  }

  async function query() {
    const q = input.value.trim();
    const current = ++seq;
    if (!q) {
      items = [];
      active = -1;
      box.innerHTML = '<div class="command-empty">输入关键词开始搜索</div>';
      return;
    }
    try {
      const data = await api.get(`/api/search?q=${encodeURIComponent(q)}&limit=20`, { timeout: 30_000 });
      if (current !== seq) return;
      items = data.items || [];
      active = items.length ? 0 : -1;
      render();
    } catch (e) {
      if (current !== seq) return;
      box.innerHTML = `<div class="command-empty">${esc(e.message)}</div>`;
    }
  }

  input.addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(query, 180);
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      close();
    } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (!items.length) return;
      const delta = e.key === 'ArrowDown' ? 1 : -1;
      active = (active + delta + items.length) % items.length;
      render();
      box.querySelector('.command-item.active')?.scrollIntoView({ block: 'nearest' });
    } else if (e.key === 'Enter' && items[active]) {
      e.preventDefault();
      navigate(items[active].href);
      close();
    }
  });
  wrap.addEventListener('mousedown', (e) => { if (e.target === wrap) close(); });
  button.addEventListener('click', open);
  document.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      if (wrap.hidden) open(); else close();
    } else if (e.key === 'Escape' && !wrap.hidden) {
      close();
    }
  });
  document.addEventListener('tn:route', close);
}

async function boot() {
  setupTheme();
  setupHeaderMenu();
  setupSearch();
  syncNavBadgeWidth();
  markNav(location.pathname);
  document.addEventListener('tn:route', () => markNav(location.pathname));
  document.addEventListener('tn:meta-changed', () => {
    meta = null;
    metaAt = 0;
    metaVersion += 1;
    refreshSidebar();
  });
  try {
    const info = await currentMeta();
    if (!info.onboarding_done && ['/', '/new'].includes(location.pathname)) {
      history.replaceState({}, '', '/welcome');
    }
  } catch { /* 配置读取失败时仍然允许打开页面 */ }
  startRouter();
  refreshSidebar();
  setInterval(() => { if (!document.hidden) refreshSidebar(); }, 3000);
  window.addEventListener('online', () => { toast('网络已恢复'); refreshSidebar(); });
}

boot();
