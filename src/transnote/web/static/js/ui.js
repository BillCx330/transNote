export function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

export function fmtDuration(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (s < 60) return `${s} 秒`;
  const m = Math.floor(s / 60);
  const r = s % 60;
  if (m < 60) return r ? `${m} 分 ${r} 秒` : `${m} 分`;
  const h = Math.floor(m / 60);
  const mm = m % 60;
  return mm ? `${h} 小时 ${mm} 分` : `${h} 小时`;
}

export function fmtMs(ms) {
  const s = Math.max(0, Math.round(Number(ms || 0) / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const r = s % 60;
  return r ? `${m}m${String(r).padStart(2, '0')}s` : `${m}m`;
}

export function fmtWhen(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 16).replace('T', ' ');
  const now = Date.now();
  const diff = (now - d.getTime()) / 1000;
  if (diff >= 0 && diff < 60) return '刚刚';
  if (diff >= 0 && diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff >= 0 && diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  const pad = (n) => String(n).padStart(2, '0');
  const sameYear = d.getFullYear() === new Date().getFullYear();
  return sameYear
    ? `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
    : `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

export function statusBadge(state) {
  const map = {
    done: ['success', '已完成'],
    active: ['brand', '进行中'],
    failed: ['danger', '有失败'],
    pending: ['', '未开始'],
    running: ['brand', '运行中'],
    cancelled: ['warn', '已停止'],
  };
  const [cls, label] = map[state] || ['', state || '未知'];
  return `<span class="badge ${cls}">${esc(label)}</span>`;
}

export function emptyState(title, text, actionHtml = '') {
  return `<div class="empty-state"><div class="empty-icon">◌</div><h3>${esc(title)}</h3><p>${esc(text)}</p>${actionHtml}</div>`;
}

export function toast(message, type = 'ok', timeout = 4200) {
  const root = document.getElementById('toasts');
  if (!root) return;
  const el = document.createElement('div');
  el.className = `toast ${type === 'error' ? 'error' : ''}`;
  el.innerHTML = `<span class="dot"></span><div class="msg">${esc(message)}</div><button class="close" aria-label="关闭">×</button>`;
  let leaving = false;
  const remove = () => {
    if (leaving || !el.isConnected) return;
    leaving = true;
    if (matchMedia('(prefers-reduced-motion: reduce)').matches) {
      el.remove();
      return;
    }
    el.classList.add('leaving');
    setTimeout(() => el.remove(), 180);
  };
  el.querySelector('.close').onclick = remove;
  while (root.children.length >= 3) root.firstElementChild.remove();
  root.appendChild(el);
  setTimeout(remove, timeout);
}

export function dismissModal(wrap, delay = 260) {
  if (!wrap || wrap.classList.contains('closing')) return;
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) {
    wrap.remove();
    return;
  }
  wrap.classList.add('closing');
  setTimeout(() => wrap.remove(), delay);
}

export function bindModal(wrap, close) {
  const onKey = (e) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      close();
    }
  };
  const onBackdrop = (e) => { if (e.target === wrap) close(); };
  document.addEventListener('keydown', onKey);
  wrap.addEventListener('click', onBackdrop);
  return () => {
    document.removeEventListener('keydown', onKey);
    wrap.removeEventListener('click', onBackdrop);
  };
}

export function confirmDialog({ title, body = '', confirmText = '确定', cancelText = '取消', danger = false }) {
  return new Promise((resolve) => {
    const root = document.getElementById('modal-root');
    const wrap = document.createElement('div');
    wrap.className = 'modal-backdrop';
    wrap.innerHTML = `
      <div class="modal" role="dialog" aria-modal="true">
        <div class="modal-head"><h3>${esc(title)}</h3><button class="modal-close" aria-label="关闭">×</button></div>
        <div class="modal-body">${body}</div>
        <div class="modal-foot">
          <button class="btn" data-act="cancel">${esc(cancelText)}</button>
          <button class="btn ${danger ? 'danger' : 'primary'}" data-act="ok">${esc(confirmText)}</button>
        </div>
      </div>`;
    const close = (value) => {
      if (wrap.classList.contains('closing')) return;
      unbind();
      dismissModal(wrap);
      resolve(value);
    };
    let unbind = () => {};
    unbind = bindModal(wrap, () => close(false));
    wrap.querySelector('.modal-close').onclick = () => close(false);
    wrap.querySelector('[data-act="cancel"]').onclick = () => close(false);
    wrap.querySelector('[data-act="ok"]').onclick = () => close(true);
    root.appendChild(wrap);
    wrap.querySelector('[data-act="ok"]').focus();
  });
}

export function debounce(fn, ms = 250) {
  let t = null;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), ms);
  };
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast('已复制');
    return true;
  } catch { /* fall through to a legacy copy path */ }
  try {
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.cssText = 'position:fixed;left:-9999px;top:0;';
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand('copy');
    area.remove();
    if (ok) {
      toast('已复制');
      return true;
    }
  } catch { /* ignore */ }
  toast('复制失败，请手动选择文本', 'error');
  return false;
}

export function courseFolderName(title, fallback) {
  const head = String(title || '').split(/[，,、：:；;|｜]/)[0].trim();
  return (head.replace(/[\\/:*?"<>|\r\n\t]+/g, '_').replace(/^[ .]+|[ .]+$/g, '') || fallback || 'course').slice(0, 30);
}

export function noteBasename(ep) {
  const name = String(ep?.title || '').replace(/^\d+[.、]\s*/, '').replace(/[\\/:*?"<>|\r\n\t]+/g, '_').replace(/^[ .]+|[ .]+$/g, '').slice(0, 60);
  return `${String(ep?.idx ?? 0).padStart(3, '0')}-${name || `p${ep?.idx ?? ''}`}.md`;
}

export function thumb(title, coverUrl = '', extraClass = '') {
  const source = String(title || '').trim();
  const initial = Array.from(source).find((c) => /[\p{L}\p{N}]/u.test(c)) || '·';
  let code = 0;
  for (const c of source) code += c.codePointAt(0);
  // B 站图床会按 Referer 拒绝外链（403），所以默认用渐变字母封面；
  // 只有同源或内联图片才叠加。
  const img = coverUrl && /^(\/|data:)/.test(coverUrl)
    ? `<img src="${esc(coverUrl)}" alt="" loading="lazy" onerror="this.remove()">`
    : '';
  return `<span class="thumb tone-${code % 5} ${extraClass}"><span class="thumb-letter" aria-hidden="true">${esc(initial)}</span>${img}</span>`;
}
