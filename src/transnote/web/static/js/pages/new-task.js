import { api } from '../api.js?v=20261119-modern14';
import { esc, toast, debounce } from '../ui.js?v=20261119-modern14';
import { navigate } from '../router.js?v=20261119-modern14';

const state = {
  step: 1,
  url: '',
  peek: null,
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
  force: false,
};

function stepBar() {
  return `<div class="stepbar">
    ${[[1,'链接'],[2,'范围'],[3,'选项']].map(([n, label], i) => `
      ${i ? '<span class="step-arrow">›</span>' : ''}
      <div class="step ${state.step === n ? 'active' : state.step > n ? 'done' : ''}"><span class="n">${state.step > n ? '✓' : n}</span>${label}</div>`).join('')}
  </div>`;
}

function peekCard() {
  if (!state.peek) return `<div class="hint">粘贴链接后会自动解析合集信息。</div>`;
  const p = state.peek;
  if (!p.ok) return `<div class="error-banner">${esc(p.error || '无法解析链接')}</div>`;
  return `<div class="peek-card"><div class="info" style="flex:1">
    <div class="name">${esc(p.title)}</div>
    <div class="meta">${esc(p.up || '')} · ${p.total} 集 · ${esc(p.scope || '')}</div>
    ${p.profile ? `<div class="row" style="margin-top:6px"><span class="badge brand">识别为 ${esc(p.profile_label || p.profile)}</span><span class="mini">ASR ${esc(p.profile_asr || '—')}</span></div>` : ''}
  </div></div>`;
}

function summary() {
  const count = state.scope === 'all' ? (state.peek?.total || '?') : state.scope === 'limit' ? state.limit : state.scope === 'single' ? 1 : (state.peek?.count || 1);
  return `<div class="card summary-card"><div class="card-head"><h3>任务摘要</h3></div><div class="card-body">
    <div class="summary-row"><span>课程</span><b>${esc(state.peek?.title || '尚未解析')}</b></div>
    <div class="summary-row"><span>范围</span><b>${state.scope === 'all' ? '全部' : state.scope === 'limit' ? `前 ${state.limit} 集` : state.scope === 'single' ? `第 ${state.p || '—'} 集` : '链接默认'}</b></div>
    <div class="summary-row"><span>预计处理</span><b>${count} 集</b></div>
    <div class="summary-row"><span>质量档位</span><b>${esc(state.quality)}</b></div>
    <div class="summary-row"><span>课程类型</span><b>${esc(state.profile)}</b></div>
    <div class="summary-row"><span>术语表</span><b>${esc(state.glossaryMode)}</b></div>
    ${state.frames ? '<div class="summary-row"><span>按需截图</span><b>开启</b></div>' : ''}
    <button class="btn primary" id="start-task" style="width:100%;margin-top:14px" ${state.peek?.ok ? '' : 'disabled'}>开始处理</button>
    <div class="hint" style="margin-top:8px">任务开始后可在「任务」页查看日志与进度。</div>
  </div></div>`;
}

export default async function newTask() {
  const meta = await api.get('/api/meta');
  const page = document.getElementById('page');
  state.quality = meta.defaults?.quality || 'balanced';
  state.profile = meta.defaults?.course_profile || 'auto';
  state.preset = meta.defaults?.llm_preset || '';
  state.glossaryMode = meta.defaults?.glossary_mode || 'title+subtitle';
  state.frames = !!meta.defaults?.frames;
  let models = [];

  async function loadModels() {
    try {
      const r = await api.get('/api/models' + (state.preset ? `?preset=${encodeURIComponent(state.preset)}` : ''));
      models = r.models || [];
    } catch { models = []; }
  }
  async function peek() {
    const url = state.url.trim();
    if (!url) { state.peek = null; refreshPeekUI(); return; }
    try { state.peek = await api.get(`/api/peek?url=${encodeURIComponent(url)}`); }
    catch (e) { state.peek = { ok: false, error: e.message }; }
    refreshPeekUI();
  }

  function refreshPeekUI() {
    const box = page.querySelector('#nt-peek');
    if (box) box.innerHTML = peekCard();
    const next = page.querySelector('#nt-next');
    if (next) next.disabled = !state.peek?.ok;
    const summaryRoot = page.querySelector('#nt-summary');
    if (summaryRoot) summaryRoot.innerHTML = summary();
    page.querySelector('#start-task')?.addEventListener('click', start);
  }

  function paint() {
    const step = state.step;
    page.innerHTML = `<div class="page-head"><div><h1>新建任务</h1><div class="sub">粘贴链接，确认范围，然后交给流水线。</div></div></div>
      ${stepBar()}
      <div class="newtask-layout">
        <div class="card card-pad">
          <div class="step-panel ${step===1?'active':''}">
            <label class="field"><span>视频或合集链接</span><input class="input" id="nt-url" placeholder="https://www.bilibili.com/video/BV...?p=1" value="${esc(state.url)}"><span class="hint">支持多 P 稿件、UGC 合集和 b23.tv 短链。</span></label>
            <div id="nt-peek">${peekCard()}</div>
            <div class="row end" style="margin-top:18px"><button class="btn primary" id="nt-next" ${state.peek?.ok?'':'disabled'}>下一步</button></div>
          </div>
          <div class="step-panel ${step===2?'active':''}">
            <div class="section-title">处理范围</div>
            ${[['link','链接默认（有 ?p= 只跑一集，否则整课）'],['all','整个合集'],['limit','只处理前 N 集'],['single','只处理指定单集']].map(([k,l]) => `<label class="check-row"><input type="radio" name="scope" value="${k}" ${state.scope===k?'checked':''}><span class="text"><b>${l}</b></span></label>`).join('')}
            <div id="scope-extra" style="margin-top:12px">${state.scope==='limit'?`<label class="field"><span>N</span><input class="input" id="nt-limit" type="number" min="1" max="200" value="${state.limit}"></label>`:state.scope==='single'?`<label class="field"><span>第几集</span><input class="input" id="nt-p" type="number" min="1" placeholder="例如 49" value="${esc(state.p)}"></label>`:''}</div>
            <div class="row between" style="margin-top:18px"><button class="btn" id="nt-back">上一步</button><button class="btn primary" id="nt-next2">下一步</button></div>
          </div>
          <div class="step-panel ${step===3?'active':''}">
            <div class="form-grid">
              <label class="field"><span>质量档位</span><select class="select" id="nt-quality">${(meta.tiers||[]).map(t=>`<option value="${esc(t.key)}" ${state.quality===t.key?'selected':''}>${esc(t.label)}</option>`).join('')}</select></label>
              <label class="field"><span>课程类型</span><select class="select" id="nt-profile"><option value="auto" ${state.profile==='auto'?'selected':''}>自动识别</option>${(meta.course_profiles||[]).map(p=>`<option value="${esc(p.key)}" ${state.profile===p.key?'selected':''}>${esc(p.label)}</option>`).join('')}<option value="none" ${state.profile==='none'?'selected':''}>不套预设</option></select></label>
              <label class="field"><span>模型供应商</span><select class="select" id="nt-preset">${(meta.llm_presets||[]).map(p=>`<option value="${esc(p.key)}" ${state.preset===p.key?'selected':''}>${esc(p.label||p.key)}</option>`).join('')}</select></label>
              <label class="field"><span>模型</span><select class="select" id="nt-model"><option value="">供应商默认</option>${models.map(m=>`<option value="${esc(m.id)}" ${state.model===m.id?'selected':''}>${esc(m.name||m.id)}</option>`).join('')}</select></label>
              <label class="field"><span>自动术语表</span><select class="select" id="nt-glossary">${[['title+subtitle','标题 + 字幕'],['title','只用标题'],['subtitle','只用字幕'],['off','不用']].map(([k,l])=>`<option value="${k}" ${state.glossaryMode===k?'selected':''}>${l}</option>`).join('')}</select></label>
              <label class="field"><span>按需截图</span><label class="row" style="margin-top:7px"><input type="checkbox" id="nt-frames" ${state.frames?'checked':''}> 让模型自己决定看画面</label></label>
              <label class="field"><span>笔记时间戳</span><label class="row" style="margin-top:7px"><input type="checkbox" id="nt-timestamps" ${state.timestamps?'checked':''}> 文末生成时间轴</label></label>
              <label class="field"><span>缓存</span><label class="row" style="margin-top:7px"><input type="checkbox" id="nt-force" ${state.force?'checked':''}> 忽略已有产物，全部重跑</label></label>
            </div>
            <div class="row between" style="margin-top:18px"><button class="btn" id="nt-back2">上一步</button><button class="btn primary" id="nt-start" ${state.peek?.ok?'':'disabled'}>开始处理</button></div>
          </div>
        </div>
        <div id="nt-summary">${summary()}</div>
      </div>`;
    wire();
  }

  function wire() {
    const url = page.querySelector('#nt-url');
    url?.addEventListener('input', debounce(() => { state.url = url.value; peek(); }, 700));
    url?.addEventListener('blur', () => { state.url = url.value; peek(); });
    page.querySelector('#nt-next')?.addEventListener('click', () => { state.step = 2; paint(); });
    page.querySelectorAll('input[name="scope"]').forEach((r) => r.addEventListener('change', () => { state.scope = r.value; paint(); }));
    page.querySelector('#nt-limit')?.addEventListener('change', (e) => { state.limit = Math.max(1, +e.target.value || 1); paint(); });
    page.querySelector('#nt-p')?.addEventListener('input', (e) => { state.p = e.target.value; });
    page.querySelector('#nt-back')?.addEventListener('click', () => { state.step = 1; paint(); });
    page.querySelector('#nt-next2')?.addEventListener('click', () => { state.step = 3; paint(); });
    page.querySelector('#nt-back2')?.addEventListener('click', () => { state.step = 2; paint(); });
    page.querySelector('#nt-quality')?.addEventListener('change', (e) => { state.quality = e.target.value; paint(); });
    page.querySelector('#nt-profile')?.addEventListener('change', (e) => { state.profile = e.target.value; paint(); });
    page.querySelector('#nt-preset')?.addEventListener('change', async (e) => { state.preset = e.target.value; state.model = ''; await loadModels(); paint(); });
    page.querySelector('#nt-model')?.addEventListener('change', (e) => { state.model = e.target.value; });
    page.querySelector('#nt-glossary')?.addEventListener('change', (e) => { state.glossaryMode = e.target.value; });
    page.querySelector('#nt-frames')?.addEventListener('change', (e) => { state.frames = e.target.checked; paint(); });
    page.querySelector('#nt-timestamps')?.addEventListener('change', (e) => { state.timestamps = e.target.checked; });
    page.querySelector('#nt-force')?.addEventListener('change', (e) => { state.force = e.target.checked; });
    page.querySelector('#nt-start')?.addEventListener('click', start);
    page.querySelector('#start-task')?.addEventListener('click', start);
  }

  async function start() {
    if (!state.peek?.ok) return;
    const btn = page.querySelector('#nt-start') || page.querySelector('#start-task');
    if (btn) btn.disabled = true;
    const body = {
      url: state.url,
      quality: state.quality,
      course_profile: state.profile,
      llm_preset: state.preset || null,
      model: state.model || null,
      glossary_mode: state.glossaryMode,
      frames: state.frames,
      timestamps: state.timestamps,
      force: state.force,
      all_pages: state.scope === 'all' || state.scope === 'limit',
      limit: state.scope === 'limit' ? state.limit : null,
      p: state.scope === 'single' ? state.p : null,
    };
    try {
      await api.post('/api/grab', body);
      toast('任务已开始');
      navigate('/runs');
    } catch (e) {
      toast(e.message, 'error');
      if (btn) btn.disabled = false;
    }
  }

  await loadModels();
  paint();
  return { title: '新建任务', crumb: [] };
}
