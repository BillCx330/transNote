import { api } from './api.js?v=20261121-rc15';
import { route, startRouter } from './router.js?v=20261121-rc15';
import { cycleTheme, applyTheme, getTheme, cycleAccent, accentLabel, applyAccent, setTheme } from './theme.js?v=20261121-rc15';
import { toast } from './ui.js?v=20261121-rc15';
import overview from './pages/overview.js?v=20261121-rc15';
import newTask from './pages/new-task.js?v=20261121-rc15';
import runs from './pages/runs.js?v=20261121-rc15';
import courses from './pages/courses.js?v=20261121-rc15';
import courseDetail from './pages/course.js?v=20261121-rc15';
import reader from './pages/reader.js?v=20261121-rc15';
import settings from './pages/settings.js?v=20261121-rc15';
import about from './pages/about.js?v=20261121-rc15';

route('/', overview);
route('/new', newTask);
route('/runs', runs);
route('/courses', courses);
route('/courses/:id', courseDetail);
route('/courses/:id/episodes/:idx', reader);
route('/settings', settings);
route('/about', about);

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

let meta = null;
let polling = false;
let tick = 0;
let lastFailed = null;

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
    if (!meta) meta = await api.get('/api/meta');
    const running = await api.get('/api/running');
    const dot = document.getElementById('svc-dot');
    const text = document.getElementById('svc-text');
    const model = document.getElementById('svc-model');
    dot.className = `status-dot ${running.running ? 'busy' : ''}`;
    text.textContent = running.running ? '任务运行中' : '服务正常';
    model.textContent = `${meta.model || '—'} · ${meta.llm_preset || '默认'}`;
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

function boot() {
  setupTheme();
  setupHeaderMenu();
  syncNavBadgeWidth();
  markNav(location.pathname);
  document.addEventListener('tn:route', () => markNav(location.pathname));
  startRouter();
  refreshSidebar();
  setInterval(() => { if (!document.hidden) refreshSidebar(); }, 3000);
  window.addEventListener('online', () => { toast('网络已恢复'); refreshSidebar(); });
}

boot();
