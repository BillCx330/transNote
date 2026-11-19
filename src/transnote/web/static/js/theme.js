const KEY = 'tn-theme';

export function getTheme() {
  try { return localStorage.getItem(KEY) || 'system'; } catch { return 'system'; }
}

export function resolvedTheme(value = getTheme()) {
  if (value === 'dark' || value === 'light') return value;
  return matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

export function applyTheme(value = getTheme()) {
  document.documentElement.dataset.theme = resolvedTheme(value);
  document.documentElement.dataset.themeSetting = value;
}

export function setTheme(value) {
  try { localStorage.setItem(KEY, value); } catch { /* ignore */ }
  applyTheme(value);
  document.dispatchEvent(new CustomEvent('tn:theme', { detail: { value } }));
}

export function cycleTheme() {
  const cur = getTheme();
  const next = cur === 'light' ? 'dark' : cur === 'dark' ? 'system' : 'light';
  setTheme(next);
  return next;
}

export function themeLabel(value = getTheme()) {
  return value === 'light' ? '亮色' : value === 'dark' ? '暗色' : '跟随系统';
}
