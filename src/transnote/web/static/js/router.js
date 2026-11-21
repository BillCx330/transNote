const routes = [];
let current = null;
let seq = 0;
let enterTimer = null;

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
          ? `<a href="${c.href}" data-link>${c.label}</a>`
          : `<span>${c.label}</span>`)
        .join('<span>/</span>')
      : '<span class="kicker">工作台</span>';
  }
  document.title = title ? `${title} · transNote` : 'transNote';
}

function match(path) {
  for (const r of routes) {
    const m = path.match(r.re);
    if (!m) continue;
    const params = {};
    r.names.forEach((n, i) => { params[n] = decodeURIComponent(m[i + 1] || ''); });
    return { route: r, params };
  }
  return null;
}

export async function render() {
  const page = document.getElementById('page');
  if (!page) return;
  const hit = match(location.pathname);
  if (!hit) {
    page.innerHTML = `<div class="empty-state"><div class="empty-icon">404</div><h3>页面不存在</h3><p>没有找到这个地址。</p><a class="btn primary" href="/" data-link>回到概览</a></div>`;
    setHeader('页面不存在');
    return;
  }
  const my = ++seq;
  if (current?.unmount) {
    try { current.unmount(); } catch { /* ignore */ }
  }
  current = null;
  page.innerHTML = `<div class="card card-pad"><div class="skeleton loading-row" style="width:35%"></div><div class="skeleton loading-row" style="width:70%"></div><div class="skeleton loading-row" style="width:55%"></div></div>`;
  page.setAttribute('aria-busy', 'true');
  try {
    const ctx = { page, params: hit.params, query: new URLSearchParams(location.search), navigate };
    const result = await hit.route.handler(ctx);
    if (my !== seq) return;
    current = result || null;
    if (result?.title) setHeader(result.title, result.crumb || []);
    if (result?.unmount) current = result;
    page.setAttribute('aria-busy', 'false');
    revealPage(page);
    window.scrollTo({ top: 0, behavior: 'instant' });
    document.dispatchEvent(new CustomEvent('tn:route', { detail: { path: location.pathname } }));
  } catch (err) {
    if (my !== seq) return;
    console.error(err);
    page.innerHTML = `<div class="error-banner">页面加载失败：${String(err?.message || err)}</div><div class="row" style="margin-top:12px"><button class="btn" onclick="location.reload()">刷新</button></div>`;
    page.setAttribute('aria-busy', 'false');
  }
}

export function startRouter() {
  document.addEventListener('click', (e) => {
    const a = e.target.closest('a[data-link]');
    if (!a) return;
    if (a.target && a.target !== '_self') return;
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const url = new URL(a.href, location.origin);
    if (url.origin !== location.origin) return;
    e.preventDefault();
    navigate(url.pathname + url.search);
  });
  window.addEventListener('popstate', render);
  render();
}
