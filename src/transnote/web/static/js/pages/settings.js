import { api } from '../api.js?v=20261122-rc58';
import { esc, fmtWhen, toast, confirmDialog, enhanceSelects } from '../ui.js?v=20261122-rc58';
import { getTheme, setTheme, getAccent, setAccent, ACCENTS } from '../theme.js?v=20261122-rc58';

function fmtBytes(n) {
  const value = Number(n || 0);
  if (value < 1024) return `${value} B`;
  if (value < 1024 ** 2) return `${(value / 1024).toFixed(1)} KB`;
  if (value < 1024 ** 3) return `${(value / 1024 ** 2).toFixed(1)} MB`;
  return `${(value / 1024 ** 3).toFixed(2)} GB`;
}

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
  const [metaInitial, settings] = await Promise.all([api.get('/api/meta'), api.get('/api/settings')]);
  let meta = metaInitial;
  if (!page.isConnected) return null;
  const asrInfo = () => meta?.asr || {};
  const asrModelInfo = (name) => (asrInfo().models || []).find((m) => m.name === name) || {};
  const fmtModelMB = (mb) => {
    const n = Number(mb || 0);
    if (!n) return '未知';
    return n >= 1024 ? `${(n / 1024).toFixed(1)} GB` : `${Math.round(n)} MB`;
  };
  const asrOptionLabel = (name, label) => {
    const info = asrModelInfo(name);
    if (!info.name) return label;
    return info.downloaded ? `已缓存 · ${label}` : `需下载 ${fmtModelMB(info.download_mb)} · ${label}`;
  };
  const asrCacheCell = (tier) => {
    const info = asrModelInfo(tier.asr_model);
    if (!info.name) return '—';
    return info.downloaded ? '已缓存' : `需下载 ${fmtModelMB(info.download_mb)}`;
  };
  const cfg = settings || {};
  let activePreset = cfg.llm?.preset || meta.llm_preset || '';
  const events = new AbortController();
  const notifyMetaChanged = () => document.dispatchEvent(new CustomEvent('tn:meta-changed'));
  let qrTimer = null;
  let qrToken = 0;
  function stopQr() {
    if (qrTimer) clearInterval(qrTimer);
    qrTimer = null;
    qrToken += 1;
  }

  function layout(body) {
    return `<div class="page-head"><div><h1>设置</h1><div class="sub">凭据、模型、外观与数据维护。</div></div></div>
      <div class="settings-layout">
        <nav class="settings-nav">${SECTIONS.map(([k, l]) => `<button class="${section === k ? 'active' : ''}" data-section="${k}">${l}</button>`).join('')}</nav>
        <div id="settings-body">${body}</div>
      </div>`;
  }
  function render({ animate = false } = {}) {
    stopQr();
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

  function cookieBadge(cookie = {}) {
    if (cookie.verify?.ok) return { cls: 'success', text: '已验证' };
    if (cookie.verify && cookie.verify.ok === false) {
      const detail = cookie.verify.detail || '';
      const loginIssue = /未登录|失效|-101|SESSDATA/i.test(detail);
      return { cls: 'danger', text: loginIssue ? '登录失效' : '验证失败' };
    }
    return { cls: 'warn', text: cookie.configured ? '已配置 · 未验证' : '未配置' };
  }

  function cookieMeta(cookie = {}) {
    const base = cookie.preview || '未配置：拿不到 AI 字幕，也不能按观看历史定位集数。';
    if (cookie.verify?.ok) return `${base} · 已验证${cookie.verify.uname ? `：${cookie.verify.uname}` : ''}`;
    if (cookie.verify && cookie.verify.ok === false) return `${base} · ${cookie.verify.detail || '验证失败'}`;
    return base;
  }

  function credentialsHtml() {
    const cookie = cfg.cookie || {};
    const badge = cookieBadge(cookie);
    return `<div class="card settings-card"><div class="card-head"><h3>B 站登录</h3><div class="right"><span class="badge brand">推荐扫码</span><span class="badge ${badge.cls}" id="cookie-badge">${badge.text}</span></div></div><div class="card-body stack">
      <div class="mini" id="cookie-meta">${esc(cookieMeta(cookie))}</div>
      <div class="cookie-login-grid">
        <div class="stack">
          <div class="hint">用 B 站手机 App 扫描二维码，确认后自动保存登录 Cookie；不需要复制、粘贴任何内容。</div>
          <div class="row"><button class="btn primary" id="cookie-qr-start">生成登录二维码</button><button class="btn" id="cookie-qr-refresh" hidden>换一张</button></div>
          <div id="cookie-qr-box" class="cookie-qr-box" hidden>
            <div id="cookie-qr-code" class="cookie-qr-code" aria-label="B 站登录二维码"></div>
            <div class="cookie-qr-side"><div id="cookie-qr-status" class="mini" aria-live="polite">等待扫码…</div><div class="hint">二维码约 3 分钟有效；扫码后请在手机上点确认。</div></div>
          </div>
          <div id="cookie-qr-result" class="mini" aria-live="polite"></div>
        </div>
      </div>
      <details class="cookie-help">
        <summary>手动粘贴（备用）</summary>
        <ol class="cookie-steps mini">
          <li>在浏览器登录 <a href="https://www.bilibili.com" target="_blank" rel="noreferrer">bilibili.com</a>。</li>
          <li>按 <kbd>F12</kbd>，打开 <b>Application</b>（中文版：应用 / 存储）→ <b>Cookies</b> → <b>https://www.bilibili.com</b>。</li>
          <li>找到 <code>SESSDATA</code> 并复制它的值；建议同时复制 <code>bili_jct</code> 和 <code>DedeUserID</code>。</li>
          <li>按 <code>SESSDATA=...; bili_jct=...; DedeUserID=...</code> 粘贴到下面；也支持插件导出的 cookies.txt 或 JSON。</li>
        </ol>
        <div class="hint">SESSDATA 等同于登录凭证，不要发给别人。Cookie 只保存在本机 <code>secrets/cookies.txt</code>，不会上传。</div>
      </details>
      <label class="field"><span>粘贴 Cookie（请求头 / cookies.txt / JSON）</span><textarea class="input" id="cookie-input" placeholder="SESSDATA=xxxx; bili_jct=yyyy; DedeUserID=123"></textarea></label>
      <div class="row"><button class="btn" id="cookie-save">保存并验证</button><button class="btn" id="cookie-verify">验证当前</button><button class="btn danger" id="cookie-clear">清除</button></div>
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
    const custom = (meta.tiers || []).find((t) => t.key === 'custom');
    const base = custom || (meta.tiers || []).find((t) => t.key === 'balanced') || {};
    const windowMin = Math.round(Number(base.window_ms || 600_000) / 60_000);
    const tiers = (meta.tiers || []).filter((t) => !t.placeholder);
    const cuda = asrInfo().cuda || { ok: false, detail: '尚未检测' };
    const asrModels = asrInfo().models || [];
    const cached = asrModels.filter((m) => m.downloaded).map((m) => m.name);
    const missing = asrModels.filter((m) => !m.downloaded).map((m) => m.name);
    const compareRows = [
      ['转写模型', (t) => t.asr_model],
      ['本机缓存', (t) => asrCacheCell(t)],
      ['补字幕缺口', (t) => (t.fill_gaps ? '开启' : '关闭')],
      ['章节窗口', (t) => `${Math.round(Number(t.window_ms || 0) / 60_000)} 分钟`],
      ['审校轮数', (t) => t.review_rounds],
      ['自评阈值', (t) => t.review_threshold],
    ];
    return `<div class="card settings-card"><div class="card-head"><h3>当前模型</h3></div><div class="card-body"><div class="stack">
      <div class="summary-row"><span>供应商</span><b>${esc(meta.llm_preset || '—')}</b></div>
      <div class="summary-row"><span>模型</span><b>${esc(meta.model || '—')}</b></div>
      <div class="summary-row"><span>可用供应商</span><b>${esc((meta.llm_presets || []).map((p) => p.label || p.key).join(' / '))}</b></div>
      <div class="summary-row"><span>课程类型预设</span><b>${esc((meta.course_profiles || []).map((p) => p.label).join(' / '))}</b></div>
      <div class="hint">模型和 base_url 在 config.yaml 的 llm.presets 里维护；网页负责选择、测试与本次任务覆盖。</div>
    </div></div></div>
    <div class="card settings-card"><div class="card-head"><h3>自定义质量档位</h3><div class="right"><span class="badge ${custom ? 'success' : 'warn'}">${custom ? `已配置 · ${esc(custom.label)}` : '未配置'}</span></div></div><div class="card-body">
      <div class="hint" style="margin-bottom:12px">GPU：${cuda.ok ? '可用' : '不可用'} · ${esc(cuda.detail || '')}<br>已缓存：${esc(cached.join(' / ') || '无')}${missing.length ? `；未缓存：${esc(missing.join(' / '))}` : ''}${asrInfo().cache_dir ? `<br>缓存目录 <span class="mono">${esc(asrInfo().cache_dir)}</span>` : ''}</div>
      <div class="form-grid">
        <label class="field"><span>档位名称</span><input class="input" id="tier-label" maxlength="8" placeholder="例如 精读" value="${esc(custom?.label || '')}"></label>
        <label class="field"><span>转写模型</span><select class="select" id="tier-asr">${[['tiny', 'tiny（最快）'], ['base', 'base'], ['small', 'small'], ['medium', 'medium'], ['large-v3', 'large-v3（最准）']].map(([k, l]) => `<option value="${k}" ${base.asr_model === k ? 'selected' : ''}>${esc(asrOptionLabel(k, l))}</option>`).join('')}</select></label>
        <label class="field"><span>章节窗口（分钟）</span><input class="input" id="tier-window" type="number" min="2" max="30" value="${esc(windowMin)}"></label>
        <label class="field"><span>审校轮数</span><input class="input" id="tier-rounds" type="number" min="0" max="4" value="${esc(base.review_rounds ?? 2)}"></label>
        <label class="field"><span>自评阈值</span><input class="input" id="tier-threshold" type="number" min="50" max="95" value="${esc(base.review_threshold ?? 80)}"></label>
        <label class="field"><span>字幕缺口</span><label class="check-control"><input type="checkbox" id="tier-gaps" ${base.fill_gaps !== false ? 'checked' : ''}><span>覆盖率低于 90% 时补缺口</span></label></label>
      </div>
      <div class="row wrap" style="margin-top:14px"><button class="btn primary" id="tier-save">保存自定义档位</button><button class="btn danger" id="tier-delete" ${custom ? '' : 'disabled'}>删除自定义</button></div>
      <div class="hint" id="tier-result" style="margin-top:8px">${custom ? '保存后会覆盖当前自定义档位；新任务里可直接选择。' : '保存后会在新建任务的质量档位里出现。'}</div>
    </div></div>
    <div class="card settings-card"><div class="card-head"><h3>档位对比</h3></div><div class="card-body">
      <div class="table-wrap"><table class="data tier-compare"><thead><tr><th>参数</th>${tiers.map((t) => `<th>${esc(t.label)}</th>`).join('')}</tr></thead><tbody>
        ${compareRows.map(([label, fn]) => `<tr><th>${label}</th>${tiers.map((t) => `<td>${esc(fn(t) ?? '—')}</td>`).join('')}</tr>`).join('')}
      </tbody></table></div>
      <div class="hint" style="margin-top:10px">课程预设只在标准档把编程 / 数学的 ASR 从 small 升到 medium，并在标准 / 精读档补充思考强度；手选的 ASR、术语表和思考强度优先。其他档位不覆盖 ASR。</div>
    </div></div>`;
  }

  function appearanceHtml() {
    const cur = getTheme();
    const accent = getAccent();
    return `<div class="card settings-card"><div class="card-head"><h3>主题</h3></div><div class="card-body"><div class="row wrap">
      ${[['light', '亮色'], ['dark', '暗色'], ['system', '跟随系统']].map(([k, l]) => `<button class="chip ${cur === k ? 'active' : ''}" data-theme="${k}" aria-pressed="${cur === k}">${l}</button>`).join('')}
    </div><div class="hint" style="margin-top:10px">暗色主题也会影响笔记阅读页和代码块。</div></div></div>
    <div class="card settings-card"><div class="card-head"><h3>强调色</h3></div><div class="card-body">
      <div class="accent-picker">${ACCENTS.map(([k, l]) => `<button class="accent-choice ${accent === k ? 'active' : ''}" data-accent="${k}" aria-pressed="${accent === k}"><span class="accent-dot"></span>${l}</button>`).join('')}</div>
      <div class="hint" style="margin-top:10px">影响 logo 点、进度条、标题短线和焦点；正文保持中性，不跟随变色。</div>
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
    </div></div></div>
    <div id="data-usage" class="settings-card"><div class="card"><div class="card-head"><h3>磁盘占用</h3></div><div class="card-body"><div class="mini">正在统计…</div></div></div></div>
    <div id="data-trash" class="settings-card"><div class="card"><div class="card-head"><h3>回收站</h3></div><div class="card-body"><div class="mini">正在读取…</div></div></div></div>
    <div class="card settings-card"><div class="card-head"><h3>清理</h3></div><div class="card-body"><div class="stack">
      <div class="row wrap"><button class="btn" id="clean-uploads">清理 30 天前上传</button><button class="btn" id="clean-orphans">清理孤儿产物</button><button class="btn danger" id="clean-trash">清空回收站</button></div>
      <div class="hint">删除操作会先进入回收站，默认保留 30 天。孤儿产物指 data/courses、notes/ 或 exports 下没有数据库记录对应的目录/文件。</div>
    </div></div></div>`;
  }

  let dataSeq = 0;
  async function loadData() {
    const seq = ++dataSeq;
    const usageBox = page.querySelector('#data-usage');
    const trashBox = page.querySelector('#data-trash');
    if (!usageBox || !trashBox) return;
    let usage;
    let trash;
    try {
      [usage, trash] = await Promise.all([
        api.get('/api/data/usage', { timeout: 60_000 }),
        api.get('/api/trash?limit=50'),
      ]);
    } catch (e) {
      usageBox.innerHTML = `<div class="card"><div class="card-head"><h3>磁盘占用</h3></div><div class="card-body"><div class="error-banner">${esc(e.message)}</div></div></div>`;
      return;
    }
    if (seq !== dataSeq) return;
    const parts = usage.parts || {};
    const rows = [
      ['合计', usage.total],
      ['数据库', parts.database],
      ['中间产物', parts.courses],
      ['上传文件', parts.uploads],
      ['导出 docx', parts.exports],
      ['成品笔记', parts.notes],
      ['任务日志', parts.runs],
      ['回收站', parts.trash],
    ];
    usageBox.innerHTML = `<div class="card"><div class="card-head"><h3>磁盘占用</h3><div class="right"><span class="mini">${esc(fmtBytes(usage.total))}</span></div></div><div class="card-body"><div class="stack">
      ${rows.map(([label, value]) => `<div class="summary-row"><span>${label}</span><b class="num">${esc(fmtBytes(value))}</b></div>`).join('')}
      <div class="summary-row"><span>孤儿产物</span><b>${usage.orphans?.count || 0} 个 · ${esc(fmtBytes(usage.orphans?.bytes || 0))}</b></div>
    </div></div></div>`;
    const items = trash.items || [];
    const labels = { course: '合集', episode: '分集', orphans: '孤儿产物', notes: '笔记目录', export: '导出文件' };
    trashBox.innerHTML = `<div class="card"><div class="card-head"><h3>回收站</h3><div class="right"><span class="mini">${items.length} 项 · ${esc(fmtBytes(trash.bytes || 0))}</span></div></div><div class="card-body">${items.length ? `<div class="fail-list">${items.map((x) => `<div class="fail-item"><div class="fail-info"><div class="fail-title">${esc(x.title || x.course_id || '未命名')}${x.episode_idx ? ` · P${x.episode_idx}` : ''}</div><div class="fail-meta"><b class="fail-code">${esc(labels[x.kind] || x.kind)}</b> · ${esc(fmtWhen(x.created_at))} · ${esc(fmtBytes(x.bytes))}</div></div><div class="fail-actions"><button class="btn small" data-restore="${x.id}">恢复</button><button class="btn small danger" data-purge="${x.id}">彻底删除</button></div></div>`).join('')}</div>` : '<div class="mini">回收站为空。</div>'}</div></div>`;
    trashBox.querySelectorAll('[data-restore]').forEach((b) => b.onclick = async () => {
      try {
        const r = await api.post(`/api/trash/${b.dataset.restore}/restore`);
        if (r.partial) {
          toast(r.detail || `部分恢复：${r.skipped?.length || 0} 个文件因原位置已存在被跳过，回收站副本已保留`, 'error');
        } else {
          toast('已恢复');
        }
        await loadData();
      } catch (e) { toast(e.message, 'error'); }
    });
    trashBox.querySelectorAll('[data-purge]').forEach((b) => b.onclick = async () => {
      if (!await confirmDialog({ title: '彻底删除？', body: '<div class="mini">回收站里的文件会被删除，无法再恢复。</div>', confirmText: '彻底删除', danger: true })) return;
      try { await api.delete(`/api/trash/${b.dataset.purge}`); toast('已彻底删除'); await loadData(); }
      catch (e) { toast(e.message, 'error'); }
    });
  }

  async function cleanupData(payload, title, body) {
    if (!await confirmDialog({ title, body, confirmText: '开始清理', danger: payload.trash_days === 0 })) return;
    try {
      const r = await api.post('/api/data/cleanup', payload, { timeout: 120_000 });
      const bits = [];
      if (r.uploads_removed) bits.push(`上传 ${r.uploads_removed} 个 / ${fmtBytes(r.uploads_bytes)}`);
      if (r.orphans_moved) bits.push(`孤儿 ${r.orphans_moved} 个 / ${fmtBytes(r.orphans_bytes)}`);
      if (r.trash_purged) bits.push(`回收站 ${r.trash_purged} 项`);
      toast(bits.length ? `已清理：${bits.join('，')}` : '没有需要清理的内容');
      await loadData();
    } catch (e) { toast(e.message, 'error'); }
  }

  function wireData() {
    page.querySelector('#clean-uploads')?.addEventListener('click', () => cleanupData(
      { uploads_days: 30 }, '清理 30 天前上传？', '<div class="mini">只删除 data/uploads 下超过 30 天的临时字幕文件。</div>',
    ));
    page.querySelector('#clean-orphans')?.addEventListener('click', () => cleanupData(
      { orphans: true }, '清理孤儿产物？', '<div class="mini">data/courses 下没有数据库记录的课程/分集目录会移入回收站。</div>',
    ));
    page.querySelector('#clean-trash')?.addEventListener('click', () => cleanupData(
      { trash_days: 0 }, '清空回收站？', '<div class="mini">回收站里的所有文件和数据库备份都会被删除，无法恢复。</div>',
    ));
    loadData();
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

  function wireModels() {
    const result = (msg, ok) => {
      const el = page.querySelector('#tier-result');
      if (el) {
        el.textContent = msg;
        el.style.color = ok ? 'var(--success)' : 'var(--danger)';
      }
    };
    page.querySelector('#tier-save')?.addEventListener('click', async () => {
      const label = page.querySelector('#tier-label').value.trim() || '自定义';
      const asrModel = page.querySelector('#tier-asr').value;
      const windowMin = Number(page.querySelector('#tier-window').value);
      const rounds = Number(page.querySelector('#tier-rounds').value);
      const threshold = Number(page.querySelector('#tier-threshold').value);
      if (!(windowMin >= 2 && windowMin <= 30)) return result('章节窗口需在 2–30 分钟之间', false);
      if (!(rounds >= 0 && rounds <= 4)) return result('审校轮数需在 0–4 之间', false);
      if (!(threshold >= 50 && threshold <= 95)) return result('自评阈值需在 50–95 之间', false);
      try {
        await api.post('/api/tiers/custom', {
          label,
          asr_model: asrModel,
          fill_gaps: page.querySelector('#tier-gaps').checked,
          window_ms: Math.round(windowMin * 60_000),
          review_rounds: rounds,
          review_threshold: threshold,
        });
        toast('自定义档位已保存');
        meta = await api.get('/api/meta');
        render();
        notifyMetaChanged();
      } catch (e) { result(e.message, false); }
    });
    page.querySelector('#tier-delete')?.addEventListener('click', async () => {
      if (!await confirmDialog({
        title: '删除自定义档位？',
        body: '<div class="mini">删除后，正在使用「自定义」的任务会退回标准档位；已经生成的笔记不受影响。</div>',
        confirmText: '删除',
        danger: true,
      })) return;
      try {
        await api.delete('/api/tiers/custom');
        toast('已删除自定义档位');
        meta = await api.get('/api/meta');
        render();
        notifyMetaChanged();
      } catch (e) { result(e.message, false); }
    });
  }

  function wire() {
    page.querySelectorAll('[data-theme]').forEach((b) => b.onclick = () => setTheme(b.dataset.theme));
    page.querySelectorAll('[data-accent]').forEach((b) => b.onclick = () => setAccent(b.dataset.accent));
    if (section === 'credentials') wireCredentials();
    if (section === 'models') wireModels();
    if (section === 'data') wireData();
  }

  function wireCredentials() {
    const result = (id, ok, msg) => { const el = page.querySelector(id); if (el) { el.textContent = msg; el.style.color = ok ? 'var(--success)' : 'var(--danger)'; } };
    const syncCookieUi = () => {
      const badge = cookieBadge(cfg.cookie || {});
      const el = page.querySelector('#cookie-badge');
      if (el) { el.className = `badge ${badge.cls}`; el.textContent = badge.text; }
      const meta = page.querySelector('#cookie-meta');
      if (meta) meta.textContent = cookieMeta(cfg.cookie || {});
    };
    // 有 Cookie 但没有缓存校验结果时，进设置页自动验一次：过期就立刻显示红色，
    // 而不是让用户点「验证当前」才发现。
    if (cfg.cookie?.configured && !cfg.cookie?.verify) {
      api.post('/api/settings/cookie/verify', undefined, { timeout: 45_000 })
        .then((r) => {
          if (r.status) { cfg.cookie = r.status; syncCookieUi(); }
        })
        .catch(() => {});
    }
    const qrBox = page.querySelector('#cookie-qr-box');
    const qrCode = page.querySelector('#cookie-qr-code');
    const qrStatus = page.querySelector('#cookie-qr-status');
    const qrRefresh = page.querySelector('#cookie-qr-refresh');
    const setQrStatus = (msg, ok = null) => {
      if (!qrStatus) return;
      qrStatus.textContent = msg;
      qrStatus.style.color = ok === true ? 'var(--success)' : ok === false ? 'var(--danger)' : '';
    };

    async function startQr() {
      stopQr();
      const token = qrToken;
      if (!qrBox || !qrCode) return;
      qrBox.hidden = false;
      qrRefresh.hidden = true;
      qrCode.innerHTML = '';
      setQrStatus('正在生成二维码…');
      try {
        const r = await api.post('/api/settings/cookie/qr', undefined, { timeout: 30_000 });
        if (token !== qrToken) return;
        if (!window.qrcode) throw new Error('二维码组件未加载，请刷新页面');
        const qr = window.qrcode(0, 'M');
        qr.addData(r.url);
        qr.make();
        qrCode.innerHTML = qr.createSvgTag(4, 2);
        qrRefresh.hidden = false;
        setQrStatus('等待扫码…');
        let attempts = 0;
        qrTimer = setInterval(async () => {
          if (token !== qrToken) return;
          attempts += 1;
          if (attempts > 100) {
            stopQr();
            qrRefresh.hidden = false;
            setQrStatus('二维码已过期，请换一张', false);
            return;
          }
          try {
            const p = await api.post('/api/settings/cookie/qr/poll', { qrcode_key: r.qrcode_key }, { timeout: 20_000 });
            if (token !== qrToken) return;
            if (p.state === 'waiting') return setQrStatus('等待扫码…');
            if (p.state === 'scanned') return setQrStatus('已扫码，请在手机上确认');
            if (p.state === 'expired') {
              stopQr();
              qrRefresh.hidden = false;
              return setQrStatus('二维码已过期，请换一张', false);
            }
            if (p.state === 'success') {
              stopQr();
              const name = p.verify?.uname;
              setQrStatus(name ? `登录成功：${name}` : '登录成功', true);
              qrBox.hidden = true;
              qrRefresh.hidden = true;
              toast('B 站登录成功');
              const s = await api.get('/api/settings');
              if (!page.isConnected) return;
              Object.assign(cfg, s);
              notifyMetaChanged();
              render();
              return;
            }
            stopQr();
            qrRefresh.hidden = false;
            setQrStatus(p.detail || '登录失败', false);
          } catch (e) {
            if (token === qrToken) setQrStatus(e.message, false);
          }
        }, 2000);
      } catch (e) {
        if (token === qrToken) setQrStatus(e.message, false);
      }
    }

    page.querySelector('#cookie-qr-start')?.addEventListener('click', startQr);
    qrRefresh?.addEventListener('click', startQr);
    page.querySelector('#cookie-save')?.addEventListener('click', async () => {
      const cookie = page.querySelector('#cookie-input').value.trim();
      if (!cookie) return result('#cookie-result', false, '请先粘贴 Cookie');
      try {
        const r = await api.post('/api/settings/cookie', { cookie }, { timeout: 45_000 });
        const ok = !!r.verify?.ok;
        const msg = ok ? `保存成功：${r.verify.uname || '已登录'}` : `已保存，但验证失败：${r.verify?.detail || ''}`;
        toast('Cookie 已保存');
        const s = await api.get('/api/settings'); Object.assign(cfg, s); render();
        notifyMetaChanged();
        result('#cookie-result', ok, msg);
      } catch (e) { result('#cookie-result', false, e.message); }
    });
    page.querySelector('#cookie-verify')?.addEventListener('click', async () => {
      try {
        const r = await api.post('/api/settings/cookie/verify', undefined, { timeout: 45_000 });
        const ok = !!r.verify?.ok;
        const msg = ok
          ? `验证通过${r.verify.uname ? `：${r.verify.uname}` : ''}`
          : `验证失败：${r.verify?.detail || '未知原因'}`;
        if (r.status) cfg.cookie = r.status;
        render();
        notifyMetaChanged();
        result('#cookie-result', ok, msg);
      } catch (e) { result('#cookie-result', false, e.message); }
    });
    page.querySelector('#cookie-clear')?.addEventListener('click', async () => {
      if (!await confirmDialog({ title: '清除 Cookie？', body: '<div class="mini">清除后可能拿不到 AI 字幕，但仍可音频转写。</div>', confirmText: '清除', danger: true })) return;
      try { await api.delete('/api/settings/cookie'); toast('已清除 Cookie'); const s = await api.get('/api/settings'); Object.assign(cfg, s); render(); notifyMetaChanged(); }
      catch (e) { result('#cookie-result', false, e.message); }
    });

    page.querySelector('#cred-preset')?.addEventListener('change', (e) => { activePreset = e.target.value; page.querySelector('#cred-meta').textContent = presetMeta(activePreset); });
    page.querySelector('#key-save')?.addEventListener('click', async () => {
      const key = page.querySelector('#key-input').value.trim();
      if (!key) return result('#key-result', false, '请先填写 API Key');
      try {
        const r = await api.post('/api/settings/llm', { api_key: key, preset: activePreset }, { timeout: 60_000 });
        const ok = !!r.test?.ok;
        const msg = `${ok ? '保存成功，连通正常' : `已保存，但测试失败：${r.test?.detail || ''}`}${r.warning ? `（${r.warning}）` : ''}`;
        toast('API Key 已保存');
        const s = await api.get('/api/settings'); Object.assign(cfg, s); render();
        notifyMetaChanged();
        result('#key-result', ok, msg);
      } catch (e) { result('#key-result', false, e.message); }
    });
    page.querySelector('#key-test')?.addEventListener('click', async () => {
      try {
        const r = await api.post(`/api/settings/llm/test?preset=${encodeURIComponent(activePreset)}`, undefined, { timeout: 60_000 });
        const test = r.test || { ok: !!r.ok, detail: r.detail };
        const ok = !!test.ok;
        result('#key-result', ok, ok ? '连通正常' : (test.detail || '测试失败'));
      } catch (e) { result('#key-result', false, e.message); }
    });
    page.querySelector('#key-clear')?.addEventListener('click', async () => {
      if (!await confirmDialog({ title: '清除这套 Key？', body: '<div class="mini">清除后这个供应商会退回未配置状态。</div>', confirmText: '清除', danger: true })) return;
      try {
        const r = await api.delete(`/api/settings/llm?preset=${encodeURIComponent(activePreset)}`);
        toast('已清除 Key');
        const s = await api.get('/api/settings'); Object.assign(cfg, s); render();
        notifyMetaChanged();
        if (r.warning) result('#key-result', false, r.warning);
      } catch (e) { result('#key-result', false, e.message); }
    });
  }

  render();
  return {
    title: '设置',
    crumb: [],
    unmount: () => { stopQr(); events.abort(); },
  };
}
