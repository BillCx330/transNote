import { api } from '../api.js?v=20261121-rc27';
import { esc, toast, enhanceSelects } from '../ui.js?v=20261121-rc27';
import { navigate } from '../router.js?v=20261121-rc27';

const state = {
  step: 1,
  url: '',
  peek: null,
  peeking: false,
  scope: 'link',
  p: '',
  limit: 3,
  quality: 'balanced',
  profile: 'auto',
  preset: '',
  model: '',
  glossaryMode: 'title+subtitle',
  frames: false,
  timestamps: false,
  emoji: false,
  force: false,
  initialized: false,
};

const modelsCache = new Map();

function stepBar() {
  return `<div class="stepbar">
    ${[[1,'链接'],[2,'范围'],[3,'选项']].map(([n, label], i) => `
      ${i ? '<span class="step-arrow">›</span>' : ''}
      <div class="step ${state.step === n ? 'active' : state.step > n ? 'done' : ''}"><span class="n">${state.step > n ? '✓' : n}</span>${label}</div>`).join('')}
  </div>`;
}

function peekCard() {
  if (state.peeking) return `<div class="hint peek-loading"><span class="live-dot"></span>正在解析链接…</div>`;
  if (!state.peek) return `<div class="hint">粘贴链接后会自动解析合集信息。</div>`;
  const p = state.peek;
  if (!p.ok) return `<div class="error-banner">${esc(p.error || '无法解析链接')}</div>`;
  return `<div class="peek-card"><div class="info" style="flex:1">
    <div class="name">${esc(p.title)}</div>
    <div class="meta">${esc(p.up || '')} · ${p.total} 集 · ${esc(p.scope || '')}</div>
    ${p.episode_index ? `<div class="peek-target"><span>本次处理</span><b>第 ${p.episode_index} 集${p.episode_title ? ` · ${esc(p.episode_title)}` : ''}</b></div>` : ''}
    ${p.profile ? `<div class="row" style="margin-top:6px"><span class="badge brand">识别为 ${esc(p.profile_label || p.profile)}</span><span class="mini">课程类型预设</span></div>` : ''}
  </div></div>`;
}

function tierFor(meta) {
  return (meta?.tiers || []).find((t) => t.key === state.quality) || {};
}

function tierParams(meta) {
  const t = tierFor(meta);
  const review = Number(t.review_rounds || 0);
  return {
    asr: t.asr_model || '—',
    fill: t.fill_gaps ? '开启' : '关闭',
    review: review ? `${review} 轮 / 门槛 ${t.review_threshold ?? '—'}` : '不审校',
    window: t.window_ms ? `${Math.round(t.window_ms / 60000)} 分钟` : '—',
  };
}

function profileInfo(meta) {
  const key = state.profile === 'auto'
    ? (state.peek?.profile || '')
    : state.profile === 'none' ? '' : state.profile;
  const entry = (meta?.course_profiles || []).find((x) => x.key === key);
  const label = state.profile === 'auto'
    ? `自动识别${state.peek?.profile_label ? `（${state.peek.profile_label}）` : ''}`
    : state.profile === 'none' ? '不套预设' : (entry?.label || state.profile);
  return { entry, label };
}

function scopeLabel() {
  const p = state.peek;
  if (state.scope === 'all') return `全部 ${p?.total || '?'} 集`;
  if (state.scope === 'limit') return `前 ${state.limit} 集`;
  if (state.scope === 'single') return `第 ${state.p || '—'} 集`;
  if (p?.episode_index) return `第 ${p.episode_index} 集${p.episode_title ? ` · ${p.episode_title}` : ''}`;
  if ((p?.count || 0) > 1) return `链接默认 · 全部 ${p.count} 集（未定位到单集）`;
  return '链接默认';
}

function modelLabel(meta, models) {
  const preset = (meta?.llm_presets || []).find((x) => x.key === state.preset) || {};
  const chosen = state.model ? models.find((m) => m.id === state.model) : null;
  return `${preset.label || state.preset || '默认供应商'} · ${chosen?.name || chosen?.id || preset.model || '供应商默认'}`;
}

function summary(meta, models) {
  const count = state.scope === 'all' ? (state.peek?.total || '?') : state.scope === 'limit' ? state.limit : state.scope === 'single' ? 1 : (state.peek?.count || 1);
  const t = tierFor(meta);
  const p = tierParams(meta);
  const profile = profileInfo(meta);
  const effectiveAsr = state.quality === 'balanced' && profile.entry?.asr_model ? profile.entry.asr_model : p.asr;
  const reasoning = (state.quality === 'balanced' || state.quality === 'thorough') && profile.entry?.reasoning_effort
    ? ({ high: '高', medium: '中', low: '低' }[profile.entry.reasoning_effort] || profile.entry.reasoning_effort)
    : '';
  const glossary = { 'title+subtitle': '标题 + 字幕', title: '只用标题', subtitle: '只用字幕', off: '不用' }[state.glossaryMode] || state.glossaryMode;
  return `<div class="card summary-card"><div class="card-head"><h3>任务摘要</h3></div><div class="card-body">
    <div class="summary-row"><span>课程</span><b>${esc(state.peek?.title || '尚未解析')}</b></div>
    <div class="summary-row"><span>范围</span><b>${esc(scopeLabel())}</b></div>
    <div class="summary-row"><span>预计处理</span><b>${count} 集</b></div>
    <div class="summary-row"><span>质量档位</span><b>${esc(t.label || state.quality)}</b></div>
    <div class="tier-detail compact">
      <div class="tier-params">
        <div><span>转写</span><b>${esc(effectiveAsr)}</b></div>
        <div><span>补全遗漏</span><b>${esc(p.fill)}</b></div>
        <div><span>审校</span><b>${esc(p.review)}</b></div>
        <div><span>分段窗口</span><b>${esc(p.window)}</b></div>
      </div>
    </div>
    <div class="summary-row"><span>模型</span><b>${esc(modelLabel(meta, models))}</b></div>
    ${reasoning ? `<div class="summary-row"><span>推理</span><b>${esc(reasoning)}</b></div>` : ''}
    <div class="summary-row"><span>课程类型</span><b>${esc(profile.label)}</b></div>
    <div class="summary-row"><span>术语表</span><b>${esc(glossary)}</b></div>
    <div class="summary-row"><span>按需截图</span><b>${state.frames ? '开启' : '关闭'}</b></div>
    <div class="summary-row"><span>笔记时间戳</span><b>${state.timestamps ? '开启' : '关闭'}</b></div>
    <div class="summary-row"><span>标题表情</span><b>${state.emoji ? '开启' : '关闭'}</b></div>
    <div class="summary-row"><span>缓存</span><b>${state.force ? '忽略重跑' : '复用已有'}</b></div>
    <button class="btn primary" id="start-task" style="width:100%;margin-top:14px" ${state.peek?.ok ? '' : 'disabled'}>开始处理</button>
    <div class="hint" style="margin-top:8px">任务开始后可在「任务」页查看日志与进度。</div>
  </div></div>`;
}

export default async function newTask() {
  const page = document.getElementById('page');
  const meta = await api.get('/api/meta');
  if (!page.isConnected) return null;

  function applyDefaults() {
    state.quality = meta.defaults?.quality || 'balanced';
    state.profile = meta.defaults?.course_profile || 'auto';
    state.preset = meta.defaults?.llm_preset || '';
    state.glossaryMode = meta.defaults?.glossary_mode || 'title+subtitle';
    state.frames = !!meta.defaults?.frames;
    state.timestamps = false;
    state.emoji = false;
    state.force = false;
  }
  if (!state.initialized) {
    applyDefaults();
    state.initialized = true;
  }
  state.peeking = false;
  let models = [];
  let modelsSeq = 0;
  let peekSeq = 0;
  let peekTimer = null;

  async function loadModels() {
    const presetKey = state.preset || '';
    if (modelsCache.has(presetKey)) {
      models = modelsCache.get(presetKey);
      return;
    }
    const seq = ++modelsSeq;
    try {
      const r = await api.get('/api/models' + (state.preset ? `?preset=${encodeURIComponent(state.preset)}` : ''));
      if (seq !== modelsSeq || presetKey !== (state.preset || '')) return;
      models = r.models || [];
      modelsCache.set(presetKey, models);
    } catch {
      if (seq === modelsSeq && presetKey === (state.preset || '')) models = [];
    }
  }
  async function peek() {
    if (!page.isConnected) return;
    const url = state.url.trim();
    const seq = ++peekSeq;
    if (!url) {
      state.peek = null;
      state.peeking = false;
      refreshPeekUI();
      return;
    }
    state.peeking = true;
    state.peek = null;
    refreshPeekUI();
    let result;
    try { result = await api.get(`/api/peek?url=${encodeURIComponent(url)}`); }
    catch (e) { result = { ok: false, error: e.message }; }
    if (seq !== peekSeq || !page.isConnected) return;
    state.peek = result;
    state.peeking = false;
    refreshPeekUI();
  }

  function refreshPeekUI() {
    const box = page.querySelector('#nt-peek');
    if (box) box.innerHTML = peekCard();
    const next = page.querySelector('#nt-next');
    if (next) next.disabled = !state.peek?.ok;
    updateSummary();
  }

  function updateSummary() {
    const root = page.querySelector('#nt-summary');
    if (!root) return;
    root.innerHTML = summary(meta, models);
    root.querySelector('#start-task')?.addEventListener('click', start);
  }

  function paint() {
    const step = state.step;
    page.innerHTML = `<div class="page-head"><div><h1>新建任务</h1><div class="sub">粘贴链接，确认范围，然后交给流水线。</div></div></div>
      ${stepBar()}
      <div class="newtask-layout">
        <div class="card card-pad">
          <div class="step-panel ${step===1?'active':''}">
            <label class="field"><span>视频或合集链接</span><input class="input" id="nt-url" placeholder="https://www.bilibili.com/video/BV...?p=1" value="${esc(state.url)}"><span class="hint">支持多 P 稿件、UGC 合集和 b23.tv 短链；不带 ?p= 时优先定位当前单集，不会默认整课。</span></label>
            <div id="nt-peek">${peekCard()}</div>
            <div class="row end" style="margin-top:18px"><button class="btn primary" id="nt-next" ${state.peek?.ok?'':'disabled'}>下一步</button></div>
          </div>
          <div class="step-panel ${step===2?'active':''}">
            <div class="section-title">处理范围</div>
            ${[['link','链接默认（有 ?p= 只跑该集，否则优先定位当前单集）'],['all','整个合集'],['limit','只处理前 N 集'],['single','只处理指定单集']].map(([k,l]) => `<label class="check-row radio-row"><input type="radio" name="scope" value="${k}" ${state.scope===k?'checked':''}><span class="text"><b>${l}</b></span></label>`).join('')}
            <div id="scope-extra" style="margin-top:12px">${state.scope==='limit'?`<label class="field"><span>N</span><input class="input" id="nt-limit" type="number" min="1" max="200" value="${state.limit}"></label>`:state.scope==='single'?`<label class="field"><span>第几集</span><input class="input" id="nt-p" type="number" min="1" placeholder="例如 49" value="${esc(state.p)}"></label>`:''}</div>
            <div class="row between" style="margin-top:18px"><button class="btn" id="nt-back">上一步</button><button class="btn primary" id="nt-next2">下一步</button></div>
          </div>
          <div class="step-panel ${step===3?'active':''}">
            <div class="form-grid">
              <label class="field"><span>质量档位</span><select class="select" id="nt-quality">${(meta.tiers||[]).map(t=>`<option value="${esc(t.key)}" ${state.quality===t.key?'selected':''}>${esc(t.label)}</option>`).join('')}</select><span class="hint">${esc(tierFor(meta).tagline || '')}</span></label>
              <label class="field"><span>课程类型</span><select class="select" id="nt-profile"><option value="auto" ${state.profile==='auto'?'selected':''}>自动识别</option>${(meta.course_profiles||[]).map(p=>`<option value="${esc(p.key)}" ${state.profile===p.key?'selected':''}>${esc(p.label)}</option>`).join('')}<option value="none" ${state.profile==='none'?'selected':''}>不套预设</option></select><span class="hint">只影响转写模型、术语表和推理强度；笔记结构由内容自动判断。</span></label>
              <label class="field"><span>模型供应商</span><select class="select" id="nt-preset">${(meta.llm_presets||[]).map(p=>`<option value="${esc(p.key)}" ${state.preset===p.key?'selected':''}>${esc(p.label||p.key)}</option>`).join('')}</select></label>
              <label class="field"><span>模型</span><select class="select" id="nt-model"><option value="">供应商默认</option>${models.map(m=>`<option value="${esc(m.id)}" ${state.model===m.id?'selected':''}>${esc(m.name||m.id)}</option>`).join('')}</select></label>
              <label class="field"><span>自动术语表</span><select class="select" id="nt-glossary">${[['title+subtitle','标题 + 字幕'],['title','只用标题'],['subtitle','只用字幕'],['off','不用']].map(([k,l])=>`<option value="${k}" ${state.glossaryMode===k?'selected':''}>${l}</option>`).join('')}</select></label>
              <label class="field"><span>标题表情</span><label class="check-control"><input type="checkbox" id="nt-emoji" ${state.emoji?'checked':''}><span>章节标题显示 emoji</span></label></label>
              <label class="field"><span>按需截图</span><label class="check-control"><input type="checkbox" id="nt-frames" ${state.frames?'checked':''}><span>让模型自己决定看画面</span></label></label>
              <label class="field"><span>笔记时间戳</span><label class="check-control"><input type="checkbox" id="nt-timestamps" ${state.timestamps?'checked':''}><span>文末生成时间轴</span></label></label>
              <label class="field full"><span>缓存</span><label class="check-control"><input type="checkbox" id="nt-force" ${state.force?'checked':''}><span>忽略已有产物，全部重跑</span></label></label>
            </div>
            <div class="row" style="margin-top:18px"><button class="btn" id="nt-back2">上一步</button></div>
          </div>
        </div>
        <div id="nt-summary">${summary(meta, models)}</div>
      </div>`;
    wire();
    enhanceSelects(page);
  }

  function wire() {
    const url = page.querySelector('#nt-url');
    url?.addEventListener('input', () => {
      state.url = url.value;
      state.peek = null;
      state.peeking = false;
      peekSeq += 1;
      refreshPeekUI();
      clearTimeout(peekTimer);
      peekTimer = setTimeout(peek, 700);
    });
    url?.addEventListener('blur', () => { clearTimeout(peekTimer); state.url = url.value; peek(); });
    page.querySelector('#nt-next')?.addEventListener('click', () => { state.step = 2; paint(); });
    page.querySelectorAll('input[name="scope"]').forEach((r) => r.addEventListener('change', () => { state.scope = r.value; paint(); }));
    page.querySelector('#nt-limit')?.addEventListener('change', (e) => { state.limit = Math.max(1, +e.target.value || 1); paint(); });
    page.querySelector('#nt-p')?.addEventListener('input', (e) => { state.p = e.target.value; updateSummary(); });
    page.querySelector('#nt-back')?.addEventListener('click', () => { state.step = 1; paint(); });
    page.querySelector('#nt-next2')?.addEventListener('click', () => { state.step = 3; paint(); });
    page.querySelector('#nt-back2')?.addEventListener('click', () => { state.step = 2; paint(); });
    page.querySelector('#nt-quality')?.addEventListener('change', (e) => { state.quality = e.target.value; paint(); });
    page.querySelector('#nt-profile')?.addEventListener('change', (e) => { state.profile = e.target.value; paint(); });
    page.querySelector('#nt-preset')?.addEventListener('change', async (e) => { state.preset = e.target.value; state.model = ''; await loadModels(); paint(); });
    page.querySelector('#nt-model')?.addEventListener('change', (e) => { state.model = e.target.value; updateSummary(); });
    page.querySelector('#nt-glossary')?.addEventListener('change', (e) => { state.glossaryMode = e.target.value; updateSummary(); });
    page.querySelector('#nt-emoji')?.addEventListener('change', (e) => { state.emoji = e.target.checked; updateSummary(); });
    page.querySelector('#nt-frames')?.addEventListener('change', (e) => { state.frames = e.target.checked; paint(); });
    page.querySelector('#nt-timestamps')?.addEventListener('change', (e) => { state.timestamps = e.target.checked; updateSummary(); });
    page.querySelector('#nt-force')?.addEventListener('change', (e) => { state.force = e.target.checked; updateSummary(); });
    page.querySelector('#nt-start')?.addEventListener('click', start);
    page.querySelector('#start-task')?.addEventListener('click', start);
  }

  async function start() {
    if (!state.peek?.ok) return;
    if (state.scope === 'single' && !state.p) {
      toast('请填写要处理的集数', 'error');
      return;
    }
    const btn = page.querySelector('#nt-start') || page.querySelector('#start-task');
    if (btn) btn.disabled = true;
    const linkEpisode = state.scope === 'link' && state.peek?.count === 1 && state.peek?.episode_index
      ? String(state.peek.episode_index)
      : null;
    const onlyPage = state.scope === 'single' ? state.p : linkEpisode;
    const allPages = state.scope === 'all' || state.scope === 'limit'
      || (state.scope === 'link' && !onlyPage && (state.peek?.count || 0) > 1);
    const body = {
      url: state.url,
      quality: state.quality,
      course_profile: state.profile,
      llm_preset: state.preset || null,
      model: state.model || null,
      glossary_mode: state.glossaryMode,
      frames: state.frames,
      timestamps: state.timestamps,
      emoji: state.emoji,
      force: state.force,
      all_pages: allPages,
      limit: state.scope === 'limit' ? state.limit : null,
      p: onlyPage,
    };
    try {
      await api.post('/api/grab', body);
      toast('任务已开始');
      state.step = 1;
      state.url = '';
      state.peek = null;
      state.peeking = false;
      state.scope = 'link';
      state.p = '';
      state.limit = 3;
      state.model = '';
      applyDefaults();
      navigate('/runs');
    } catch (e) {
      toast(e.message, 'error');
      if (btn) btn.disabled = false;
    }
  }

  paint();
  loadModels().then(() => {
    if (!page.isConnected) return;
    const select = page.querySelector('#nt-model');
    if (select) {
      select.innerHTML = `<option value="">供应商默认</option>${models.map((m) => `<option value="${esc(m.id)}" ${state.model === m.id ? 'selected' : ''}>${esc(m.name || m.id)}</option>`).join('')}`;
    }
    updateSummary();
  });
  return { title: '新建任务', crumb: [] };
}
