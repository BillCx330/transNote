const KEY = 'tn-theme';
const ACCENT_KEY = 'tn-accent';
let colorTimer = null;

function beginColorTransition() {
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const root = document.documentElement;
  root.classList.add('theme-transition');
  void root.offsetWidth;
  clearTimeout(colorTimer);
  colorTimer = setTimeout(() => root.classList.remove('theme-transition'), 360);
}

export const ACCENTS = [
  ['cobalt', '钴蓝'],
  ['pine', '松绿'],
  ['clay', '陶土'],
  ['plum', '梅紫'],
];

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
  beginColorTransition();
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

export function getAccent() {
  try {
    const value = localStorage.getItem(ACCENT_KEY);
    return ACCENTS.some(([k]) => k === value) ? value : 'cobalt';
  } catch { return 'cobalt'; }
}

export function applyAccent(value = getAccent()) {
  document.documentElement.dataset.accent = ACCENTS.some(([k]) => k === value) ? value : 'cobalt';
}

export function setAccent(value) {
  try { localStorage.setItem(ACCENT_KEY, value); } catch { /* ignore */ }
  beginColorTransition();
  applyAccent(value);
  document.dispatchEvent(new CustomEvent('tn:accent', { detail: { value } }));
}

export function cycleAccent() {
  const cur = getAccent();
  const index = Math.max(0, ACCENTS.findIndex(([k]) => k === cur));
  const next = ACCENTS[(index + 1) % ACCENTS.length][0];
  setAccent(next);
  return next;
}

export function accentLabel(value = getAccent()) {
  return (ACCENTS.find(([k]) => k === value) || ACCENTS[0])[1];
}
