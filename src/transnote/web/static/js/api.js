export class ApiError extends Error {
  constructor(message, status = 0, body = null) {
    super(message);
    this.status = status;
    this.body = body;
  }
}

async function request(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (options.body !== undefined && typeof options.body !== 'string') {
    headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(options.body);
  }
  let res;
  try {
    res = await fetch(path, { ...options, headers });
  } catch {
    throw new ApiError('网络请求失败，请检查连接');
  }
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = null; }
  if (!res.ok) {
    const detail = data?.detail || data?.error || text?.slice(0, 200) || `HTTP ${res.status}`;
    throw new ApiError(detail, res.status, data);
  }
  return data;
}

export const api = {
  get: (path) => request(path),
  text: async (path) => {
    let res;
    try {
      res = await fetch(path);
    } catch {
      throw new ApiError('网络请求失败，请检查连接');
    }
    const body = await res.text();
    if (!res.ok) throw new ApiError(body.slice(0, 200) || `HTTP ${res.status}`, res.status);
    return body;
  },
  post: (path, body) => request(path, { method: 'POST', body }),
  put: (path, body) => request(path, { method: 'PUT', body }),
  patch: (path, body) => request(path, { method: 'PATCH', body }),
  delete: (path, body) => request(path, { method: 'DELETE', body }),
};

export function qs(params) {
  const u = new URLSearchParams();
  Object.entries(params || {}).forEach(([k, v]) => {
    if (v !== undefined && v !== null && v !== '') u.set(k, String(v));
  });
  const s = u.toString();
  return s ? `?${s}` : '';
}
