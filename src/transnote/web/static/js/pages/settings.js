import { api } from '../api.js?v=20261121-rc11';
import { esc, toast, confirmDialog, enhanceSelects } from '../ui.js?v=20261121-rc11';
import { getTheme, setTheme, getAccent, setAccent, ACCENTS } from '../theme.js?v=20261121-rc11';

const SECTIONS = [
  ['credentials', '凭据'],
  ['models', '模型'],
  ['appearance', '外观'],
  ['data', '数据'],
  ['diagnostics', '诊断'],
];

export default async function settings({ query }) {
  const page = document.getElementById('page');
  let section = query.get('tab') || 'credentials';
  if (!SECTIONS.some(([k]) => k === section)) section = 'credentials';
  const [meta, settings] = await Promise.all([api.get('/api/meta'), api.get('/api/settings')]);
  if (!page.isConnected) return null;
  const cfg = settings || {};
  let activePreset = cfg.llm?.preset || meta.llm_preset || '';
  const events = new AbortController();

  function layout(body) {
    return `<div class="page-head"><div><h1>设置</h1><div class="sub">凭据、模型、外观与数据维护。</div></div></div>
      <div class="settings-layout">
        <nav class="settings-nav">${SECTIONS.map(([k, l]) => `<button class="${section === k ? 'active' : ''}" data-section="${k}">${l}</button>`).join('')}</nav>
        <div id="settings-body">${body}</div>
      </div>`;
  }
  function render({ animate = false } = {}) {
    page.innerHTML = layout(sectionHtml());
    page.querySelectorAll('[data-section]').forEach((b) => b.onclick = () => {
      section = b.dataset.section;
      history.replaceState({}, '', `/settings?tab=${section}`);
      render({ animate: true });
      page.querySelector(`[data-section="${section}"]`)?.focus({ preventScroll: true });
    });
    wire();
    enhanceSelects(page);
    if (animate && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
      page.querySelector('#settings-body')?.animate(
        [{ opacity: 0, transform: 'translateY(4px)' }, { opacity: 1, transform: 'none' }],
        { duration: 220, easing: 'cubic-bezier(.2,.7,.2,1)' },
      );
    }
  }

  function sectionHtml() {
    if (section === 'credentials') return credentialsHtml();
    if (section === 'models') return modelsHtml();
    if (section === 'appearance') return appearanceHtml();
    if (section === 'data') return dataHtml();
    return diagnosticsHtml();
  }

  function credentialsHtml() {
    const cookie = cfg.cookie || {};
    return `<div class="card settings-card"><div class="card-head"><h3>B 站 Cookie</h3><div class="right"><span class="badge ${cookie.configured ? 'success' : 'warn'}">${cookie.configured ? '已配置' : '未配置'}</span></div></div><div class="card-body stack">
      <div class="mini">${esc(cookie.preview || '未配置：拿不到 AI 字幕，也不能按观看历史定位集数。')}${cookie.verified ? ' · 已验证' : ''}</div>
      <label class="field"><span>粘贴 Cookie（请求头 / cookies.txt / JSON）</span><textarea class="input" id="cookie-input" placeholder="SESSDATA=xxxx; bili_jct=yyyy; buvid3=zzzz"></textarea></label>
      <div class="row"><button class="btn primary" id="cookie-save">保存并验证</button><button class="btn" id="cookie-verify">验证当前</button><button class="btn danger" id="cookie-clear">清除</button></div>
      <div id="cookie-result" class="mini"></div>
    </div></div>
    <div class="card settings-card"><div class="card-head"><h3>大模型 API Key</h3><div class="right"><span class="badge ${cfg.llm?.configured ? 'success' : 'warn'}">${cfg.llm?.configured ? '已配置' : '未配置'}</span></div></div><div class="card-body stack">
      <label class="field"><span>要配置的供应商</span><select class="select" id="cred-preset">${(cfg.llm_presets || []).map((p) => `<option value="${esc(p.preset)}" ${p.preset === activePreset ? 'selected' : ''}>${esc(p.label || p.preset)} · ${esc(p.model || '')}</option>`).join('')}</select></label>
      <div class="mini" id="cred-meta">${esc(presetMeta(activePreset))}</div>
      <label class="field"><span>新的 API Key</span><input class="input" id="key-input" type="password" placeholder="粘贴 Key，保存后只显示掩码"></label>
      <div class="row"><button class="btn primary" id="key-save">保存并测试</button><button class="btn" id="key-test">测试当前</button><button class="btn danger" id="key-clear">清除</button></div>
      <div id="key-result" class="mini"></div>
    </div></div>`;
  }

  function presetMeta(key) {
    const p = (cfg.llm_presets || []).find((x) => x.preset === key) || {};
    return `${p.configured ? `已配置 ${p.key_preview || ''}` : '未配置'} · ${p.model || ''} · ${p.base_url || ''}`;
  }

  function modelsHtml() {
    return `<div class="card settings-card"><div class="card-head"><h3>当前模型</h3></div><div class="card-body"><div class="stack">
      <div class="summary-row"><span>供应商</span><b>${esc(meta.llm_preset || '—')}</b></div>
      <div class="summary-row"><span>模型</span><b>${esc(meta.model || '—')}</b></div>
      <div class="summary-row"><span>可用供应商</span><b>${esc((meta.llm_presets || []).map((p) => p.label || p.key).join(' / '))}</b></div>
      <div class="summary-row"><span>课程类型预设</span><b>${esc((meta.course_profiles || []).map((p) => p.label).join(' / '))}</b></div>
      <div class="hint">模型和 base_url 在 config.yaml 的 llm.presets 里维护；网页只负责选择与测试。</div>
      <div><a class="btn" href="/legacy">打开旧版详细设置</a></div>
    </div></div></div>`;
  }

  function appearanceHtml() {
    const cur = getTheme();
    const accent = getAccent();
    return `<div class="card settings-card"><div class="card-head"><h3>主题</h3></div><div class="card-body"><div class="row wrap">
      ${[['light', '亮色'], ['dark', '暗色'], ['system', '跟随系统']].map(([k, l]) => `<button class="chip ${cur === k ? 'active' : ''}" data-theme="${k}" aria-pressed="${cur === k}">${l}</button>`).join('')}
    </div><div class="hint" style="margin-top:10px">暗色主题也会影响笔记阅读页和代码块。</div></div></div>
    <div class="card settings-card"><div class="card-head"><h3>强调色</h3></div><div class="card-body">
      <div class="accent-picker">${ACCENTS.map(([k, l]) => `<button class="accent-choice ${accent === k ? 'active' : ''}" data-accent="${k}" aria-pressed="${accent === k}"><span class="accent-dot"></span>${l}</button>`).join('')}</div>
      <div class="hint" style="margin-top:10px">影响顶部导航下划线、进度条、标题短线和焦点；正文保持中性，不跟随变色。</div>
    </div></div>
    <div class="card settings-card"><div class="card-head"><h3>界面</h3></div><div class="card-body"><div class="stack">
      <div class="summary-row"><span>危险操作二次确认</span><b>固定开启</b></div>
      <div class="summary-row"><span>日志自动跟随</span><b>固定开启</b></div>
      <div class="hint">当前版本不提供关闭入口，避免误删或错过实时日志。</div>
    </div></div></div>`;
  }

  function dataHtml() {
    return `<div class="card settings-card"><div class="card-head"><h3>数据位置</h3></div><div class="card-body"><div class="stack">
      <div class="summary-row"><span>数据目录</span><b class="mono">${esc(cfg.paths?.data_dir || '—')}</b></div>
      <div class="summary-row"><span>导出目录</span><b class="mono">${esc(cfg.paths?.export_dir || '—')}</b></div>
      <div class="summary-row"><span>成品笔记</span><b>打开「课程」页查看</b></div>
      <div class="hint">当前网页端只展示数据位置；清理中间产物和上传文件请使用旧版设置或手动处理。</div>
      <div><a class="btn" href="/legacy">打开旧版数据设置</a></div>
    </div></div></div>`;
  }

  function diagnosticsHtml() {
    return `<div class="card settings-card"><div class="card-head"><h3>运行诊断</h3></div><div class="card-body"><div class="stack">
      <div class="summary-row"><span>API</span><b><span class="badge success">正常</span></b></div>
      <div class="summary-row"><span>健康检查</span><b><a href="/api/health" target="_blank">/api/health</a></b></div>
      <div class="summary-row"><span>模型列表</span><b><a href="/api/models" target="_blank">/api/models</a></b></div>
      <div class="summary-row"><span>版本</span><b>0.1.0</b></div>
      <div class="hint">更多环境自检请运行 <code>transnote doctor</code>。</div>
    </div></div></div>`;
  }

  function syncAppearance() {
    if (section !== 'appearance') return;
    page.querySelectorAll('[data-theme]').forEach((b) => {
      const on = b.dataset.theme === getTheme();
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', String(on));
    });
    page.querySelectorAll('[data-accent]').forEach((b) => {
      const on = b.dataset.accent === getAccent();
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', String(on));
    });
  }
  document.addEventListener('tn:theme', syncAppearance, { signal: events.signal });
  document.addEventListener('tn:accent', syncAppearance, { signal: events.signal });

  function wire() {
    page.querySelectorAll('[data-theme]').forEach((b) => b.onclick = () => setTheme(b.dataset.theme));
    page.querySelectorAll('[data-accent]').forEach((b) => b.onclick = () => setAccent(b.dataset.accent));
    if (section === 'credentials') wireCredentials();
  }

  function wireCredentials() {
    const result = (id, ok, msg) => { const el = page.querySelector(id); if (el) { el.textContent = msg; el.style.color = ok ? 'var(--success)' : 'var(--danger)'; } };
    page.querySelector('#cookie-save')?.addEventListener('click', async () => {
      const cookie = page.querySelector('#cookie-input').value.trim();
      if (!cookie) return result('#cookie-result', false, '请先粘贴 Cookie');
      try {
        const r = await api.post('/api/settings/cookie', { cookie });
        const ok = !!r.verify?.ok;
        const msg = ok ? `保存成功：${r.verify.uname || '已登录'}` : `已保存，但验证失败：${r.verify?.detail || ''}`;
        toast('Cookie 已保存');
        const s = await api.get('/api/settings'); Object.assign(cfg, s); render();
        result('#cookie-result', ok, msg);
      } catch (e) { result('#cookie-result', false, e.message); }
    });
    page.querySelector('#cookie-verify')?.addEventListener('click', async () => {
      try { const r = await api.post('/api/settings/cookie/verify'); result('#cookie-result', r.ok, r.ok ? '验证通过' : (r.detail || '验证失败')); }
      catch (e) { result('#cookie-result', false, e.message); }
    });
    page.querySelector('#cookie-clear')?.addEventListener('click', async () => {
      if (!await confirmDialog({ title: '清除 Cookie？', body: '<div class="mini">清除后可能拿不到 AI 字幕，但仍可音频转写。</div>', confirmText: '清除', danger: true })) return;
      try { await api.delete('/api/settings/cookie'); toast('已清除 Cookie'); const s = await api.get('/api/settings'); Object.assign(cfg, s); render(); }
      catch (e) { result('#cookie-result', false, e.message); }
    });

    page.querySelector('#cred-preset')?.addEventListener('change', (e) => { activePreset = e.target.value; page.querySelector('#cred-meta').textContent = presetMeta(activePreset); });
    page.querySelector('#key-save')?.addEventListener('click', async () => {
      const key = page.querySelector('#key-input').value.trim();
      if (!key) return result('#key-result', false, '请先填写 API Key');
      try {
        const r = await api.post('/api/settings/llm', { api_key: key, preset: activePreset });
        const ok = !!r.test?.ok;
        const msg = ok ? '保存成功，连通正常' : `已保存，但测试失败：${r.test?.detail || ''}`;
        toast('API Key 已保存');
        const s = await api.get('/api/settings'); Object.assign(cfg, s); render();
        result('#key-result', ok, msg);
      } catch (e) { result('#key-result', false, e.message); }
    });
    page.querySelector('#key-test')?.addEventListener('click', async () => {
      try { const r = await api.post(`/api/settings/llm/test?preset=${encodeURIComponent(activePreset)}`); result('#key-result', r.test?.ok, r.test?.ok ? '连通正常' : (r.test?.detail || '测试失败')); }
      catch (e) { result('#key-result', false, e.message); }
    });
    page.querySelector('#key-clear')?.addEventListener('click', async () => {
      if (!await confirmDialog({ title: '清除这套 Key？', body: '<div class="mini">清除后这个供应商会退回未配置状态。</div>', confirmText: '清除', danger: true })) return;
      try { await api.delete(`/api/settings/llm?preset=${encodeURIComponent(activePreset)}`); toast('已清除 Key'); const s = await api.get('/api/settings'); Object.assign(cfg, s); render(); }
      catch (e) { result('#key-result', false, e.message); }
    });
  }

  render();
  return { title: '设置', crumb: [], unmount: () => events.abort() };
}
