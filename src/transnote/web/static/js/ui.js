// Thumbnail images live in many generated fragments. Remove broken ones with a
// delegated capture listener so the markup does not need an inline onerror
// handler (which a strict CSP would block).
document.addEventListener('error', (event) => {
  const img = event.target;
  if (img instanceof HTMLImageElement && img.closest('.thumb')) img.remove();
}, true);

export function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

// esc() prevents breaking out of an attribute, but not a `javascript:` scheme.
// Use this for URLs that ultimately came from user/backend data.
export function safeHref(value, fallback = '#') {
  const url = String(value ?? '').trim();
  if (!url) return fallback;
  if (/^(?:https?:\/\/|mailto:)/i.test(url)) return url;
  if (url.startsWith('//')) return `https:${url}`;
  if (url.startsWith('/') || url.startsWith('#')) return url;
  return fallback;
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
  const raw = String(iso);
  // 数据库时间统一写 UTC，但不带 Z；直接 new Date() 会被当成本地时间，
  // 在 UTC+8 上所有“最近处理/任务历史”都会凭空早 8 小时。
  const normalized = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(raw) ? raw : `${raw}Z`;
  const d = new Date(normalized);
  if (Number.isNaN(d.getTime())) return raw.slice(0, 16).replace('T', ' ');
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
    active: ['brand', '部分完成'],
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

export function openDeleteScope({
  title,
  intro = '默认只移除数据库记录；中间产物和导出成品可选。',
  recordsLabel = '移除数据库记录',
  recordsHint = '课程、单集、任务与产物索引；不会动磁盘文件',
  dataLabel = '删除中间产物',
  dataHint = 'data/ 下对应的字幕、转写、截图与笔记',
  notesLabel = '删除导出成品',
  notesHint = 'notes/ 下对应的 Markdown、assets 与目录；删除会先进入回收站，可在设置 → 数据中恢复',
  confirmText = '删除',
  onConfirm,
}) {
  return new Promise((resolve) => {
    const root = document.getElementById('modal-root');
    const wrap = document.createElement('div');
    wrap.className = 'modal-backdrop';
    wrap.innerHTML = `
      <div class="modal wide" role="dialog" aria-modal="true">
        <div class="modal-head"><h3>${esc(title)}</h3><button class="modal-close" data-act="close" aria-label="关闭">×</button></div>
        <div class="modal-body">
          <div class="mini">${esc(intro)}</div>
          <label class="check-row"><input type="checkbox" id="scope-records" checked><span class="text"><b>${esc(recordsLabel)}</b><span>${esc(recordsHint)}</span></span></label>
          <label class="check-row"><input type="checkbox" id="scope-data"><span class="text"><b>${esc(dataLabel)}</b><span>${esc(dataHint)}</span></span></label>
          <label class="check-row"><input type="checkbox" id="scope-notes"><span class="text"><b>${esc(notesLabel)}</b><span>${esc(notesHint)}</span></span></label>
          <div id="scope-error" class="error-banner hidden"></div>
        </div>
        <div class="modal-foot"><button class="btn" data-act="close">取消</button><button class="btn danger" data-act="ok">${esc(confirmText)}</button></div>
      </div>`;
    let busy = false;
    let settled = false;
    const settle = (value) => {
      if (settled) return;
      settled = true;
      unbind();
      dismissModal(wrap);
      resolve(value);
    };
    const close = () => { if (!busy) settle(null); };
    let unbind = () => {};
    unbind = bindModal(wrap, close);
    wrap.querySelectorAll('[data-act="close"]').forEach((b) => { b.onclick = close; });
    const ok = wrap.querySelector('[data-act="ok"]');
    ok.onclick = async () => {
      if (busy) return;
      const scope = {
        records: wrap.querySelector('#scope-records').checked,
        data: wrap.querySelector('#scope-data').checked,
        notes: wrap.querySelector('#scope-notes').checked,
      };
      const err = wrap.querySelector('#scope-error');
      if (!scope.records && !scope.data && !scope.notes) {
        err.textContent = '至少选择一项删除范围';
        err.classList.remove('hidden');
        return;
      }
      err.classList.add('hidden');
      busy = true;
      ok.disabled = true;
      try {
        await onConfirm(scope);
        settle(scope);
      } catch (e) {
        busy = false;
        ok.disabled = false;
        err.textContent = e.message;
        err.classList.remove('hidden');
      }
    };
    root.appendChild(wrap);
    wrap.querySelector('#scope-records')?.focus();
  });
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

let selectUid = 0;

function fieldLabelFor(select) {
  const label = select.closest('label');
  if (label) {
    const text = [...label.children].find((el) => el.tagName === 'SPAN' && !el.classList.contains('select-wrap'));
    if (text?.textContent.trim()) return text.textContent.trim();
  }
  return (select.getAttribute('aria-label') || '').trim();
}

export function enhanceSelects(root = document) {
  root.querySelectorAll('select.select:not([data-enhanced])').forEach((select) => {
    select.dataset.enhanced = '1';
    const uid = `tn-select-${++selectUid}`;
    const fieldLabel = fieldLabelFor(select);
    const wrap = document.createElement('div');
    wrap.className = 'select-wrap';
    const trigger = document.createElement('button');
    trigger.type = 'button';
    trigger.className = 'select-trigger';
    trigger.setAttribute('aria-haspopup', 'listbox');
    trigger.setAttribute('aria-expanded', 'false');
    trigger.setAttribute('aria-controls', `${uid}-menu`);
    if (fieldLabel) trigger.setAttribute('aria-label', fieldLabel);
    trigger.innerHTML = '<span class="select-value"></span><span class="select-chevron" aria-hidden="true"></span>';
    const menu = document.createElement('div');
    menu.className = 'select-menu';
    menu.id = `${uid}-menu`;
    menu.setAttribute('role', 'listbox');
    if (fieldLabel) menu.setAttribute('aria-label', fieldLabel);
    menu.hidden = true;

    select.classList.add('select-native');
    select.tabIndex = -1;
    select.setAttribute('aria-hidden', 'true');
    select.parentNode.insertBefore(wrap, select);
    wrap.appendChild(select);
    wrap.appendChild(trigger);
    wrap.appendChild(menu);

    const valueEl = trigger.querySelector('.select-value');
    const ownerLabel = select.closest('label');
    let docPointer = null;
    let menuKey = null;
    let labelCloseAt = 0;

    const sync = () => {
      const current = select.options[select.selectedIndex];
      const text = current ? current.textContent : '';
      valueEl.textContent = text;
      trigger.disabled = select.disabled;
      trigger.title = fieldLabel ? `${fieldLabel}：${text}` : text;
      if (fieldLabel) trigger.setAttribute('aria-label', `${fieldLabel}：${text}`);
      wrap.classList.toggle('is-disabled', select.disabled);
    };

    const optionButtons = () => [...menu.querySelectorAll('.select-option:not(:disabled)')];

    function close(focusTrigger = false) {
      if (menu.hidden) return;
      wrap.classList.remove('open', 'drop-up');
      trigger.setAttribute('aria-expanded', 'false');
      menu.hidden = true;
      if (docPointer) document.removeEventListener('pointerdown', docPointer, true);
      if (menuKey) menu.removeEventListener('keydown', menuKey);
      docPointer = null;
      menuKey = null;
      if (focusTrigger) trigger.focus({ preventScroll: true });
    }

    function renderMenu() {
      menu.textContent = '';
      const opts = [...select.options];
      if (!opts.length) {
        const empty = document.createElement('div');
        empty.className = 'select-empty';
        empty.textContent = '没有可选项';
        menu.appendChild(empty);
        return;
      }
      opts.forEach((option, index) => {
        const item = document.createElement('button');
        item.type = 'button';
        item.className = 'select-option';
        item.setAttribute('role', 'option');
        item.setAttribute('aria-selected', String(index === select.selectedIndex));
        item.tabIndex = -1;
        item.disabled = option.disabled;
        if (option.disabled) item.setAttribute('aria-disabled', 'true');
        const label = document.createElement('span');
        label.className = 'select-option-label';
        label.textContent = option.textContent;
        const check = document.createElement('span');
        check.className = 'select-check';
        check.setAttribute('aria-hidden', 'true');
        check.textContent = '✓';
        item.appendChild(label);
        item.appendChild(check);
        item.addEventListener('click', () => choose(index));
        menu.appendChild(item);
      });
    }

    function focusActive(direction = 0) {
      const buttons = optionButtons();
      if (!buttons.length) return;
      let target = buttons.find((b) => b.getAttribute('aria-selected') === 'true') || buttons[0];
      if (direction > 0) target = buttons[Math.min(buttons.length - 1, buttons.indexOf(target) + 1)] || target;
      if (direction < 0) target = buttons[Math.max(0, buttons.indexOf(target) - 1)] || target;
      target.focus();
      target.scrollIntoView({ block: 'nearest' });
    }

    function choose(index) {
      const option = select.options[index];
      if (!option || option.disabled) return;
      select.selectedIndex = index;
      sync();
      close(true);
      select.dispatchEvent(new Event('change', { bubbles: true }));
    }

    function open(direction = 0) {
      if (select.disabled || !menu.hidden) return;
      renderMenu();
      menu.hidden = false;
      wrap.classList.add('open');
      trigger.setAttribute('aria-expanded', 'true');
      const rect = trigger.getBoundingClientRect();
      const below = window.innerHeight - rect.bottom;
      const menuHeight = menu.offsetHeight;
      wrap.classList.toggle('drop-up', below < menuHeight + 12 && rect.top > menuHeight + 12);
      focusActive(direction);
      docPointer = (e) => {
        if (wrap.contains(e.target)) return;
        // A click on the field label above the trigger would otherwise close and immediately reopen.
        if (ownerLabel?.contains(e.target)) labelCloseAt = performance.now();
        close(false);
      };
      menuKey = (e) => {
        const buttons = optionButtons();
        const index = buttons.indexOf(document.activeElement);
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          buttons[Math.min(buttons.length - 1, index + 1)]?.focus();
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          buttons[Math.max(0, index - 1)]?.focus();
        } else if (e.key === 'Home') {
          e.preventDefault();
          buttons[0]?.focus();
        } else if (e.key === 'End') {
          e.preventDefault();
          buttons[buttons.length - 1]?.focus();
        } else if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          document.activeElement?.click();
        } else if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          close(true);
        } else if (e.key === 'Tab') {
          close(true);
        }
      };
      document.addEventListener('pointerdown', docPointer, true);
      menu.addEventListener('keydown', menuKey);
    }

    trigger.addEventListener('click', () => {
      if (menu.hidden) open();
      else close(true);
    });
    trigger.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowDown' || e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        open();
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        open(-1);
      } else if (e.key === 'Escape') {
        close(true);
      }
    });
    if (ownerLabel) {
      ownerLabel.addEventListener('click', (e) => {
        if (e.target.closest('.select-wrap')) return;
        e.preventDefault();
        trigger.focus({ preventScroll: true });
        if (!menu.hidden) {
          close(true);
          return;
        }
        if (performance.now() - labelCloseAt < 400) {
          labelCloseAt = 0;
          return;
        }
        open();
      });
    }
    const observer = new MutationObserver(() => {
      sync();
      if (!menu.hidden) {
        renderMenu();
        focusActive();
      }
    });
    observer.observe(select, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ['disabled', 'selected'],
    });
    select.addEventListener('change', sync);
    sync();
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
    ? `<img src="${esc(coverUrl)}" alt="" loading="lazy">`
    : '';
  return `<span class="thumb tone-${code % 5} ${extraClass}"><span class="thumb-letter" aria-hidden="true">${esc(initial)}</span>${img}</span>`;
}
