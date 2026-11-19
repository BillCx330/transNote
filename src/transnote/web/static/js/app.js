import { api } from './api.js?v=20261119-nav5';
import { route, startRouter } from './router.js?v=20261119-nav5';
import { cycleTheme, applyTheme, getTheme } from './theme.js?v=20261119-nav5';
import { toast } from './ui.js?v=20261119-nav5';
import overview from './pages/overview.js?v=20261119-nav5';
import newTask from './pages/new-task.js?v=20261119-nav5';
import runs from './pages/runs.js?v=20261119-nav5';
import courses from './pages/courses.js?v=20261119-nav5';
import courseDetail from './pages/course.js?v=20261119-nav5';
import reader from './pages/reader.js?v=20261119-nav5';
import settings from './pages/settings.js?v=20261119-nav5';
import about from './pages/about.js?v=20261119-nav5';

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
    a.classList.toggle('active', a.dataset.route === key);
  });
}

function setupTheme() {
  applyTheme();
  const btn = document.getElementById('theme-btn');
  const paint = () => {
    const cur = getTheme();
    btn.textContent = cur === 'dark' ? '☾' : cur === 'light' ? '☀' : '◐';
    btn.title = cur === 'light' ? '亮色主题' : cur === 'dark' ? '暗色主题' : '跟随系统（点击切换）';
  };
  paint();
  btn.addEventListener('click', () => { cycleTheme(); paint(); });
  const media = matchMedia('(prefers-color-scheme: dark)');
  media.addEventListener?.('change', () => { if (getTheme() === 'system') applyTheme(); });
  document.addEventListener('tn:theme', paint);
}

function setupHeaderMenu() {
  const header = document.getElementById('app-header');
  const nav = document.getElementById('topnav');
  const button = document.getElementById('menu-btn');
  if (!header || !nav || !button) return;
  const toggle = (open) => {
    header.classList.toggle('open', open);
    button.setAttribute('aria-expanded', String(open));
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
  document.addEventListener('tn:route', () => toggle(false));
}

let meta = null;
let polling = false;
let tick = 0;

async function refreshSidebar() {
  if (polling) return;
  polling = true;
  try {
    if (!meta) meta = await api.get('/api/meta');
    const running = await api.get('/api/running');
    const dot = document.getElementById('svc-dot');
    const text = document.getElementById('svc-text');
    const model = document.getElementById('svc-model');
    const runBox = document.getElementById('sidebar-run');
    const runTitle = document.getElementById('sidebar-run-title');
    const runBar = document.getElementById('sidebar-run-bar');
    dot.className = `status-dot ${running.running ? 'busy' : ''}`;
    text.textContent = running.running ? '任务运行中' : '服务正常';
    model.textContent = `${meta.model || '—'} · ${meta.llm_preset || '默认'}`;
    if (running.running) {
      const p = running.progress || {};
      runBox.classList.remove('hidden');
      runTitle.textContent = `${running.episode?.title || running.course_title || '任务'} · ${Number(p.course_percent || 0).toFixed(0)}%`;
      runBar.style.width = `${Math.min(100, Math.max(0, Number(p.course_percent || 0)))}%`;
    } else {
      runBox.classList.add('hidden');
    }
    if (++tick % 4 === 0) {
      const rows = await api.get('/api/status');
      const failed = rows.reduce((n, c) => n + (c.failed?.length || 0), 0);
      const badge = document.getElementById('nav-failed');
      badge.textContent = failed;
      badge.title = failed ? `${failed} 个失败项待处理` : '';
      badge.setAttribute('aria-label', failed ? `${failed} 个失败项待处理` : '');
      badge.classList.toggle('hidden', !failed);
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
  markNav(location.pathname);
  document.addEventListener('tn:route', () => markNav(location.pathname));
  startRouter();
  refreshSidebar();
  setInterval(() => { if (!document.hidden) refreshSidebar(); }, 3000);
  window.addEventListener('online', () => { toast('网络已恢复'); refreshSidebar(); });
}

boot();
