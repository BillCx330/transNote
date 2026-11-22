export class ApiError extends Error {
  constructor(message, status = 0, body = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.body = body;
  }
}

const DEFAULT_TIMEOUT_MS = 20_000;

async function fetchText(path, options = {}) {
  const { timeout = DEFAULT_TIMEOUT_MS, ...init } = options;
  const headers = { ...(init.headers || {}) };
  let body = init.body;
  if (body !== undefined && typeof body !== 'string') {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(body);
  }

  const controller = new AbortController();
  const timer = timeout > 0 ? setTimeout(() => controller.abort(), timeout) : null;
  if (init.signal) {
    if (init.signal.aborted) controller.abort();
    else init.signal.addEventListener('abort', () => controller.abort(), { once: true });
  }

  let res;
  let text;
  try {
    res = await fetch(path, { ...init, body, headers, signal: controller.signal });
    text = await res.text();
  } catch (err) {
    if (err?.name === 'AbortError') {
      const seconds = Math.max(1, Math.round(timeout / 1000));
      throw new ApiError(`请求超时（${seconds} 秒），请稍后重试`, 0);
    }
    throw new ApiError('网络请求失败，请检查连接');
  } finally {
    if (timer) clearTimeout(timer);
  }
  return { res, text };
}

async function request(path, options = {}) {
  const { res, text } = await fetchText(path, options);
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = null; }
  if (!res.ok) {
    const detail = data?.detail || data?.error || text?.slice(0, 200) || `HTTP ${res.status}`;
    throw new ApiError(detail, res.status, data);
  }
  return data;
}

export const api = {
  get: (path, options) => request(path, options),
  text: async (path, options) => {
    const { res, text } = await fetchText(path, options);
    if (!res.ok) throw new ApiError(text.slice(0, 200) || `HTTP ${res.status}`, res.status);
    return text;
  },
  post: (path, body, options) => request(path, { ...options, method: 'POST', body }),
  put: (path, body, options) => request(path, { ...options, method: 'PUT', body }),
  patch: (path, body, options) => request(path, { ...options, method: 'PATCH', body }),
  delete: (path, body, options) => request(path, { ...options, method: 'DELETE', body }),
};

export function qs(params) {
  const u = new URLSearchParams();
  Object.entries(params || {}).forEach(([k, v]) => {
    if (v !== undefined && v !== null && v !== '') u.set(k, String(v));
  });
  const s = u.toString();
  return s ? `?${s}` : '';
}
