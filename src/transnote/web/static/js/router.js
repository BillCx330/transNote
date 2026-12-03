import { esc, safeHref } from './ui.js?v=20261203-concurrency3';

const routes = [];
let current = null;
let seq = 0;
let enterTimer = null;

function mountPage() {
  const old = document.getElementById('page');
  const page = document.createElement('main');
  page.id = 'page';
  page.className = 'page';
  page.tabIndex = -1;
  if (old) old.replaceWith(page);
  else document.getElementById('app').appendChild(page);
  return page;
}

function revealPage(page) {
  page.classList.remove('page-enter');
  // Restart the cascade when a route is replaced quickly.
  void page.offsetWidth;
  page.classList.add('page-enter');
  clearTimeout(enterTimer);
  enterTimer = setTimeout(() => page.classList.remove('page-enter'), 900);
}

function compile(pattern) {
  const names = [];
  const re = new RegExp('^' + pattern.replace(/:([A-Za-z0-9_]+)/g, (_, n) => {
    names.push(n);
    return '([^/]+)';
  }).replace(/\*/g, '.*') + '$');
  return { re, names };
}

export function route(pattern, handler) {
  routes.push({ ...compile(pattern), pattern, handler });
}

export function navigate(path, { replace = false } = {}) {
  if (typeof path !== 'string' || !path.startsWith('/')) return;
  if (path === location.pathname + location.search) return;
  if (replace) history.replaceState({}, '', path);
  else history.pushState({}, '', path);
  render();
}

export function setHeader(title, crumb = []) {
  const crumbEl = document.getElementById('crumb');
  if (crumbEl) {
    crumbEl.innerHTML = crumb.length
      ? crumb
        .map((c) => c.href
          ? `<a href="${esc(safeHref(c.href))}" data-link>${esc(c.label)}</a>`
          : `<span>${esc(c.label)}</span>`)
        .join('<span>/</span>')
      : '<span class="kicker">工作台</span>';
  }
  document.title = title ? `${title} · transNote` : 'transNote';
}

function safeDecode(value) {
  try { return decodeURIComponent(value); } catch { return value; }
}

function match(path) {
  for (const r of routes) {
    const m = path.match(r.re);
    if (!m) continue;
    const params = {};
    r.names.forEach((n, i) => { params[n] = safeDecode(m[i + 1] || ''); });
    return { route: r, params };
  }
  return null;
}

export async function render() {
  const my = ++seq;
  const previous = current;
  current = null;
  if (previous?.unmount) {
    try { previous.unmount(); } catch { /* ignore */ }
  }
  const page = mountPage();
  const hit = match(location.pathname);
  if (!hit) {
    page.innerHTML = `<div class="page-head"><div><h1>页面不存在</h1><div class="sub">没有找到这个地址。</div></div></div>
      <div class="empty-state"><div class="empty-icon">404</div><p>检查一下链接，或回到概览继续。</p><a class="btn primary" href="/" data-link>回到概览</a></div>`;
    page.setAttribute('aria-busy', 'false');
    setHeader('页面不存在');
    revealPage(page);
    return;
  }
  page.innerHTML = `<div class="card card-pad"><div class="skeleton loading-row" style="width:35%"></div><div class="skeleton loading-row" style="width:70%"></div><div class="skeleton loading-row" style="width:55%"></div></div>`;
  page.setAttribute('aria-busy', 'true');
  try {
    const ctx = { page, params: hit.params, query: new URLSearchParams(location.search), navigate };
    const result = await hit.route.handler(ctx);
    if (my !== seq) return;
    current = result || null;
    if (result?.title) setHeader(result.title, result.crumb || []);
    page.setAttribute('aria-busy', 'false');
    revealPage(page);
    window.scrollTo({ top: 0, behavior: 'instant' });
    document.dispatchEvent(new CustomEvent('tn:route', { detail: { path: location.pathname } }));
  } catch (err) {
    if (my !== seq) return;
    console.error(err);
    page.innerHTML = `<div class="page-head"><div><h1>页面加载失败</h1><div class="sub">请确认本地服务仍在运行。</div></div></div>
      <div class="error-banner"></div>
      <div class="row" style="margin-top:12px"><button class="btn" id="page-retry">刷新</button></div>`;
    const banner = page.querySelector('.error-banner');
    if (banner) banner.textContent = `页面加载失败：${String(err?.message || err)}`;
    page.querySelector('#page-retry')?.addEventListener('click', () => location.reload());
    page.setAttribute('aria-busy', 'false');
    setHeader('页面加载失败');
    revealPage(page);
  }
}

export function startRouter() {
  document.addEventListener('click', (e) => {
    const a = e.target.closest('a[data-link]');
    if (!a) return;
    if (a.target && a.target !== '_self') return;
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const url = new URL(a.href, location.origin);
    if (url.protocol !== 'http:' && url.protocol !== 'https:') {
      e.preventDefault();
      return;
    }
    if (url.origin !== location.origin) return;
    e.preventDefault();
    navigate(url.pathname + url.search);
  });
  window.addEventListener('popstate', render);
  render();
}
