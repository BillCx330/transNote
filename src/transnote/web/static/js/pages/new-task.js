import { api } from '../api.js?v=20261203-concurrency3';
import { esc, toast, enhanceSelects } from '../ui.js?v=20261203-concurrency3';
import { navigate } from '../router.js?v=20261203-concurrency3';

const STAGE_LABELS = {
  acquire: '采集', transcribe: '转写', normalize: '清洗', segment: '分章',
  frames: '取帧', outline: '规划', summarize: '整理', render: '渲染',
};

const ASR_MODELS = [
  ['tiny', 'tiny（最快，中英混说差）'],
  ['base', 'base'],
  ['small', 'small（标准档默认）'],
  ['medium', 'medium（更准，更慢）'],
  ['large-v3', 'large-v3（最准，最慢）'],
];

const REASONING_LABELS = { high: '高', medium: '中', low: '低' };

const state = {
  step: 1,
  url: '',
  peek: null,
  peeking: false,
  peekUrl: '',
  scope: 'link',
  p: '',
  limit: 3,
  quality: 'balanced',
  profile: 'auto',
  preset: '',
  model: '',
  modelManual: '',
  glossaryMode: 'title+subtitle',
  frames: true,
  factcheck: true,
  timestamps: false,
  emoji: false,
  force: false,
  subFile: null,
  uploadingSub: false,
  advancedOpen: false,
  modelsError: '',
  modelsLoading: true,
  reviewRounds: '',
  asrDevice: 'auto',
  subtitleLang: 'zh',
  jobs: 1,
  timeout: 0,
  framesMax: '',
  framesSteps: '',
  visionConcurrency: '',
  frameAppendix: true,
  inlineFrames: true,
  asrModel: '',
  glossary: '',
  reasoningEffort: '',
  fromStage: '',
  noLlm: false,
  keepAudio: true,
  rawSubtitle: false,
  t2s: true,
  initialized: false,
};

const MODELS_CACHE_TTL_MS = 3 * 60_000;
const modelsCache = new Map();
let meta = null;
let models = [];

// Saving a Key (or switching preset) changes what the provider returns. Keep a
// short TTL for cross-tab changes, and clear immediately when settings notifies us.
document.addEventListener('tn:meta-changed', () => { modelsCache.clear(); });

function stepBar() {
  return `<div class="stepbar">
    ${[[1, '链接'], [2, '范围'], [3, '选项']].map(([n, label], i) => `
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

function parseEpisodes(raw) {
  const text = String(raw || '').replace(/[，、；;]/g, ',');
  if (!text.trim()) return [];
  // 先把区间两侧的空格收紧，兼容“1 - 9”；再按逗号和空白拆成单个数字或区间。
  const tokens = text.replace(/\s*([-~～–—])\s*/g, '$1')
    .split(',').flatMap((x) => x.trim().split(/\s+/)).filter(Boolean);
  const out = new Set();
  for (const token of tokens) {
    const m = token.match(/^(\d+)(?:-(\d+))?$/);
    if (!m) return null;
    let start = Number(m[1]);
    let end = m[2] === undefined ? start : Number(m[2]);
    if (start < 1 || end < 1) return null;
    if (start > end) [start, end] = [end, start];
    if (end - start + 1 > 2000) return null;
    for (let i = start; i <= end; i += 1) out.add(i);
  }
  return [...out].sort((a, b) => a - b);
}

function pCount() {
  const parsed = parseEpisodes(state.p);
  return parsed === null ? 0 : parsed.length;
}

function numericOrNull(value) {
  if (value === '' || value === null || value === undefined) return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function clampedInt(value, min, max) {
  const n = numericOrNull(value);
  return n === null ? null : Math.max(min, Math.min(max, Math.round(n)));
}

function clampNumberInput(el, min, max) {
  if (!el) return '';
  if (el.value === '') return '';
  const n = clampedInt(el.value, min, max);
  if (n === null) { el.value = ''; return ''; }
  el.value = String(n);
  return n;
}

function tierFor() {
  return (meta?.tiers || []).find((t) => t.key === state.quality) || {};
}

function tierParams() {
  const t = tierFor();
  const review = Number(t.review_rounds || 0);
  return {
    asr: t.asr_model || '—',
    fill: t.fill_gaps ? '开启' : '关闭',
    review: review ? `${review} 轮 / 门槛 ${t.review_threshold ?? '—'}` : '不审校',
    window: t.window_ms ? `${Math.round(t.window_ms / 60000)} 分钟` : '—',
  };
}

function effectiveAsr() {
  if (state.asrModel) return state.asrModel;
  const profile = profileInfo();
  if (state.quality === 'balanced' && profile.entry?.asr_model) return profile.entry.asr_model;
  return tierParams().asr;
}

function reviewLabel() {
  if (state.reviewRounds !== '') {
    const n = Number(state.reviewRounds);
    return n ? `${n} 轮（本次覆盖）` : '不审校（本次覆盖）';
  }
  return tierParams().review;
}

function profileInfo() {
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
  if (state.scope === 'single') {
    const n = pCount();
    return n > 1 ? `指定 ${n} 集` : `第 ${state.p.trim() || '—'} 集`;
  }
  if (p?.episode_index) return `第 ${p.episode_index} 集${p.episode_title ? ` · ${p.episode_title}` : ''}`;
  if ((p?.count || 0) > 1) return `链接默认 · 全部 ${p.count} 集（未定位到单集）`;
  return '链接默认';
}

function modelLabel() {
  const preset = (meta?.llm_presets || []).find((x) => x.key === state.preset) || {};
  if (state.modelManual.trim()) return `${preset.label || state.preset || '默认供应商'} · ${state.modelManual.trim()}（手动）`;
  const chosen = state.model ? models.find((m) => m.id === state.model) : null;
  return `${preset.label || state.preset || '默认供应商'} · ${chosen?.name || chosen?.id || preset.model || '供应商默认'}`;
}

function fmtModelMB(mb) {
  const n = Number(mb || 0);
  if (!n) return '未知';
  return n >= 1024 ? `${(n / 1024).toFixed(1)} GB` : `${Math.round(n)} MB`;
}

function asrModelInfo(name) {
  return (meta?.asr?.models || []).find((m) => m.name === name) || {};
}

function asrOptionLabel(name, label) {
  const info = asrModelInfo(name);
  if (!info.name) return label;
  return info.downloaded
    ? `已缓存 · ${label}`
    : `需下载 ${fmtModelMB(info.download_mb)} · ${label}`;
}

function asrCacheSuffix(name) {
  const info = asrModelInfo(name);
  if (!info.name) return '';
  return info.downloaded ? ' · 已缓存' : ` · 未缓存（约 ${fmtModelMB(info.download_mb)}）`;
}

function cudaInfo() {
  return meta?.asr?.cuda || { ok: false, detail: '尚未检测' };
}

function cookieWarningHtml() {
  const c = meta?.cookie;
  if (!c?.configured) {
    return '<div class="hint" style="margin-bottom:14px">未配置 Cookie：拿不到 B 站 AI 字幕，任务会使用音频转写。</div>';
  }
  if (c.verify && c.verify.ok === false) {
    const detail = c.verify.detail || '验证失败';
    const loginIssue = /未登录|失效|-101|SESSDATA/i.test(detail);
    const head = loginIssue ? 'Cookie 登录已失效' : 'Cookie 验证失败';
    const body = loginIssue
      ? 'AI 字幕和观看历史定位不可用，任务会自动走音频转写。'
      : `${esc(detail)}。任务会自动走音频转写。`;
    return `<div class="error-banner" style="margin-bottom:16px"><b>${head}</b> · ${body}请到 <a href="/settings?tab=credentials" data-link>设置 → 凭据</a> 扫码或重新粘贴 Cookie。</div>`;
  }
  if (!c.verify) {
    return '<div class="hint" style="margin-bottom:14px">Cookie 未验证，正在检查登录态…</div>';
  }
  return '';
}

function asrSourceLabel() {
  if (state.asrModel) return '手动覆盖';
  const p = profileInfo();
  if (state.quality === 'balanced' && p.entry?.asr_model && p.entry.asr_model !== tierFor().asr_model) {
    return `${p.entry.label || p.label}预设`;
  }
  return '质量档位';
}

function profileHintText() {
  const p = profileInfo();
  if (state.profile === 'auto' && !state.peek?.profile) {
    return '粘贴链接后按标题自动识别；预设只补充术语表和必要的 ASR/思考设置。';
  }
  const entry = p.entry;
  if (!entry) return '不套预设；转写、术语表和思考强度完全跟随质量档位与手选项。';
  const bits = [];
  const baseAsr = tierFor().asr_model || '—';
  if (entry.asr_model) {
    if (state.asrModel) bits.push(`ASR 手动 ${state.asrModel}`);
    else if (state.quality === 'balanced' && entry.asr_model !== baseAsr) bits.push(`ASR ${baseAsr} → ${entry.asr_model}`);
    else if (state.quality === 'balanced') bits.push(`ASR ${baseAsr}`);
    else bits.push(`ASR 保持档位 ${baseAsr}`);
  }
  if (entry.reasoning_effort) {
    if (state.reasoningEffort) bits.push(`思考手动 ${REASONING_LABELS[state.reasoningEffort] || state.reasoningEffort}`);
    else if (state.quality === 'balanced' || state.quality === 'thorough') {
      bits.push(`思考 ${REASONING_LABELS[entry.reasoning_effort] || entry.reasoning_effort}`);
    } else {
      bits.push('思考保持当前设置');
    }
  }
  if (state.glossaryMode === 'off') bits.push('术语表关闭（预设不补）');
  else if (state.glossaryMode === 'subtitle') bits.push('术语表从字幕补充');
  else if (state.glossary.trim()) bits.push('术语表使用手填内容');
  else bits.push('补充课程术语表');
  return `${bits.join('；')}。笔记结构仍由内容判断。`;
}

function qualityHintText() {
  const t = tierFor();
  const base = t.asr_model || '—';
  const eff = effectiveAsr();
  const p = profileInfo();
  let note;
  if (state.asrModel) note = `基础 ${base} → 手动 ${eff}`;
  else if (state.quality === 'balanced' && p.entry?.asr_model && eff !== base) {
    note = `基础 ${base} → 本课 ${eff}（${p.entry.label || p.label}预设）`;
  } else {
    note = `转写 ${eff}`;
  }
  return [t.tagline || '', `${note}${asrCacheSuffix(eff)}`].filter(Boolean).join(' · ');
}

function asrEnvHtml() {
  const info = meta?.asr || {};
  const cuda = cudaInfo();
  const models = info.models || [];
  const cached = models.filter((m) => m.downloaded).map((m) => m.name);
  const missing = models.filter((m) => !m.downloaded).map((m) => m.name);
  return `<div class="asr-env">
    <div class="asr-env-row"><span class="asr-dot ${info.engine_available === false ? 'warn' : 'ok'}"></span><b>引擎</b><span>${info.engine_available === false ? "未安装 faster-whisper（pip install -e '.[asr-whisper]'）" : 'faster-whisper 已安装'}</span></div>
    <div class="asr-env-row"><span class="asr-dot ${cuda.ok ? 'ok' : 'warn'}"></span><b>GPU</b><span>${cuda.ok ? '可用' : '不可用'} · ${esc(cuda.detail || '')}</span></div>
    <div class="asr-env-row"><span class="asr-dot ${missing.length ? 'warn' : 'ok'}"></span><b>模型缓存</b><span>${cached.length ? `已缓存 ${esc(cached.join(' / '))}` : '尚无缓存'}${missing.length ? `；未缓存 ${esc(missing.join(' / '))}` : ''}</span></div>
    ${info.cache_dir ? `<div class="asr-env-path"><b>缓存目录</b><span class="mono">${esc(info.cache_dir)}</span></div>` : ''}
  </div>`;
}

function advancedBadge() {
  const d = meta?.defaults || {};
  let n = 0;
  if (state.reviewRounds !== '') n++;
  if (Number(state.jobs) !== 1) n++;
  if (state.asrDevice !== (d.asr_device || 'auto')) n++;
  if (state.subtitleLang !== (d.subtitle_lang || 'zh')) n++;
  if (Number(state.timeout) !== Number(d.timeout_s ?? 0)) n++;
  if (String(state.framesMax) !== String(d.frames_max ?? '')) n++;
  if (String(state.framesSteps) !== String(d.frames_steps ?? '')) n++;
  if (String(state.visionConcurrency) !== String(d.vision_concurrency ?? '')) n++;
  if (state.asrModel) n++;
  if (state.glossary.trim() !== String(d.glossary || '').trim()) n++;
  if (state.reasoningEffort !== (d.reasoning_effort || '')) n++;
  if (state.fromStage) n++;
  if (state.noLlm !== !!d.no_llm) n++;
  if (state.keepAudio !== (d.keep_audio !== false)) n++;
  if (state.rawSubtitle !== !!d.raw_subtitle) n++;
  if (state.t2s !== (d.t2s !== false)) n++;
  if (state.modelManual.trim()) n++;
  return n ? `已改 ${n} 项` : '默认';
}

function summary() {
  const count = state.scope === 'all'
    ? (state.peek?.total || '?')
    : state.scope === 'limit'
      ? state.limit
      : state.scope === 'single'
        ? (pCount() || '?')
        : (state.peek?.count || 1);
  const p = tierParams();
  const profile = profileInfo();
  const glossary = state.glossary.trim()
    ? `${state.glossary.trim().split(/[,，\n]/)[0]}…（手动）`
    : ({ 'title+subtitle': '标题 + 字幕', title: '只用标题', subtitle: '只用字幕', off: '不用' }[state.glossaryMode] || state.glossaryMode);
  const reasoning = state.reasoningEffort
    ? `${REASONING_LABELS[state.reasoningEffort] || state.reasoningEffort}（本次覆盖）`
    : ((state.quality === 'balanced' || state.quality === 'thorough') && profile.entry?.reasoning_effort
      ? `${REASONING_LABELS[profile.entry.reasoning_effort] || profile.entry.reasoning_effort}（${profile.entry.label || profile.label}预设）`
      : '');
  const asrSource = asrSourceLabel();
  const lang = { zh: '中文', en: '英文', ja: '日文' }[state.subtitleLang] || state.subtitleLang;
  return `<div class="card summary-card"><div class="card-head"><h3>任务摘要</h3></div><div class="card-body">
    <div class="summary-row"><span>课程</span><b>${esc(state.peek?.title || '尚未解析')}</b></div>
    <div class="summary-row"><span>范围</span><b>${esc(scopeLabel())}</b></div>
    <div class="summary-row"><span>预计处理</span><b>${count} 集</b></div>
    <div class="summary-row"><span>质量档位</span><b>${esc(tierFor().label || state.quality)}</b></div>
    <div class="tier-detail compact">
      <div class="tier-params">
        <div><span>转写</span><b>${esc(effectiveAsr())}${asrSource !== '质量档位' ? `（${esc(asrSource)}）` : ''}${state.asrDevice !== 'auto' ? ` · ${esc(state.asrDevice)}` : ''}${esc(asrCacheSuffix(effectiveAsr()))}</b></div>
        <div><span>补全遗漏</span><b>${esc(p.fill)}</b></div>
        <div><span>审校</span><b>${state.factcheck ? '事实核查（声明级）' : esc(reviewLabel())}</b></div>
        <div><span>分段窗口</span><b>${esc(p.window)}</b></div>
      </div>
    </div>
    <div class="summary-row"><span>模型</span><b>${esc(modelLabel())}</b></div>
    <div class="summary-row"><span>并发</span><b>${state.jobs > 1 ? `${state.jobs} 集同时处理` : '1（顺序处理）'}</b></div>
    ${reasoning ? `<div class="summary-row"><span>推理</span><b>${esc(reasoning)}</b></div>` : ''}
    <div class="summary-row"><span>课程类型</span><b>${esc(profile.label)}</b></div>
    <div class="summary-row"><span>术语表</span><b>${esc(glossary)}</b></div>
    <div class="summary-row"><span>字幕语言</span><b>${esc(lang)}</b></div>
    <div class="summary-row"><span>按需截图</span><b>${state.frames ? `开启${state.framesMax || state.framesSteps ? ` · ${state.framesMax || '默认'} 帧 / ${state.framesSteps || '默认'} 轮` : ''}${state.visionConcurrency ? ` · 视觉并发 ${state.visionConcurrency} 路` : ''}` : '关闭'}</b></div>
    ${state.frames ? `<div class="summary-row"><span>图片用法</span><b>${[state.frameAppendix ? '文末摘录' : '', state.inlineFrames ? '正文内联' : ''].filter(Boolean).join(' + ') || '只保留画面文字'}</b></div>` : ''}
    <div class="summary-row"><span>事实核查</span><b>${state.factcheck ? '开启' : '关闭'}</b></div>
    <div class="summary-row"><span>笔记时间戳</span><b>${state.timestamps ? '开启' : '关闭'}</b></div>
    <div class="summary-row"><span>标题表情</span><b>${state.emoji ? '开启' : '关闭'}</b></div>
    <div class="summary-row"><span>附原始转写</span><b>${state.rawSubtitle ? '开启' : '关闭'}</b></div>
    <div class="summary-row"><span>繁转简</span><b>${state.t2s ? '开启（转写稿）' : '关闭'}</b></div>
    <div class="summary-row"><span>保留音频</span><b>${state.keepAudio ? '开启' : '关闭'}</b></div>
    ${state.fromStage ? `<div class="summary-row"><span>重跑起点</span><b>${esc(STAGE_LABELS[state.fromStage] || state.fromStage)}</b></div>` : ''}
    ${state.noLlm ? '<div class="summary-row"><span>生成方式</span><b>抽取式（不用大模型）</b></div>' : ''}
    <div class="summary-row"><span>手动字幕</span><b>${state.subFile ? esc(state.subFile.name) : '不使用'}</b></div>
    <div class="summary-row"><span>缓存</span><b>${state.force ? '忽略重跑' : '复用已有'}</b></div>
    <button class="btn primary" id="start-task" style="width:100%;margin-top:14px" ${state.peek?.ok ? '' : 'disabled'}>开始处理</button>
    <div class="hint" style="margin-top:8px">任务开始后可在「任务」页查看日志与进度。</div>
  </div></div>`;
}

function advancedOptions() {
  const d = meta?.defaults || {};
  const stages = (meta?.stages || Object.keys(STAGE_LABELS));
  const cuda = cudaInfo();
  return `<details class="advanced" id="nt-advanced" ${state.advancedOpen ? 'open' : ''}>
    <summary><span>高级选项</span><span class="badge" id="nt-adv-badge">${esc(advancedBadge())}</span></summary>
    <div class="advbody">
      ${asrEnvHtml()}
      <div class="form-grid">
        <label class="field"><span>审校轮数（覆盖档位）</span>
          <select class="select" id="nt-review">
            <option value="" ${state.reviewRounds === '' ? 'selected' : ''}>跟随档位</option>
            ${[0, 1, 2, 3, 4].map((n) => `<option value="${n}" ${String(state.reviewRounds) === String(n) ? 'selected' : ''}>${n === 0 ? '0 轮 · 不审' : `${n} 轮`}</option>`).join('')}
          </select>
          <span class="hint">覆盖质量档位里的审校轮数</span>
        </label>
        <label class="field"><span>转写设备</span>
          <select class="select" id="nt-device">
            <option value="auto" ${state.asrDevice === 'auto' ? 'selected' : ''}>自动（GPU 优先）</option>
            <option value="cuda" ${state.asrDevice === 'cuda' ? 'selected' : ''} ${cuda.ok ? '' : 'disabled'}>强制 GPU${cuda.ok ? '' : '（本机不可用）'}</option>
            <option value="cpu" ${state.asrDevice === 'cpu' ? 'selected' : ''}>强制 CPU</option>
          </select>
          <span class="hint">${cuda.ok ? 'CUDA 已就绪，强制 GPU 会直接使用显卡' : 'CUDA 不可用；自动模式会回退 CPU，强制 GPU 已禁用'}</span>
        </label>
        <label class="field"><span>字幕语言优先</span>
          <select class="select" id="nt-subtitle-lang">
            ${[['zh', '中文'], ['en', '英文'], ['ja', '日文']].map(([k, l]) => `<option value="${k}" ${state.subtitleLang === k ? 'selected' : ''}>${l}</option>`).join('')}
          </select>
        </label>
        <label class="field"><span>转写模型</span>
          <select class="select" id="nt-asr-model">
            <option value="" ${state.asrModel === '' ? 'selected' : ''}>跟随档位 / 课程预设</option>
            ${ASR_MODELS.map(([k, l]) => `<option value="${k}" ${state.asrModel === k ? 'selected' : ''}>${esc(asrOptionLabel(k, l))}</option>`).join('')}
          </select>
          <span class="hint">未缓存的模型首次使用会自动下载；体积见选项前缀</span>
        </label>
        <label class="field"><span>并发 / 每阶段超时（秒）</span>
          <div class="row"><input class="input" id="nt-jobs" type="number" min="1" max="${Number(meta?.max_jobs || 2)}" value="${esc(state.jobs)}" aria-label="并发分集数"><input class="input" id="nt-timeout" type="number" min="0" step="1" value="${esc(state.timeout)}" aria-label="每阶段超时秒数"></div>
          <span class="hint">网页最多 ${Number(meta?.max_jobs || 2)} 集并发；实测 ASR 重负载建议 2，更高并发请用 CLI --jobs。超时按单个阶段计算，填 0 表示自动</span>
        </label>
        <label class="field"><span>思考强度</span>
          <select class="select" id="nt-reasoning">
            ${[['', '跟随服务端 / 预设'], ['low', '低（快、便宜）'], ['medium', '中'], ['high', '高（更深、更慢）']].map(([k, l]) => `<option value="${k}" ${state.reasoningEffort === k ? 'selected' : ''}>${l}</option>`).join('')}
          </select>
        </label>
        <label class="field"><span>重跑起点</span>
          <select class="select" id="nt-from-stage">
            <option value="">按缓存（默认）</option>
            ${stages.map((s) => `<option value="${esc(s)}" ${state.fromStage === s ? 'selected' : ''}>从「${esc(STAGE_LABELS[s] || s)}」起重跑</option>`).join('')}
          </select>
          <span class="hint">上游阶段仍走缓存，只重算起点之后</span>
        </label>
        <label class="field"><span>截图上限 / 取帧轮数 / 视觉并发</span>
          <div class="row"><input class="input" id="nt-frames-max" type="number" min="1" max="60" placeholder="${esc(d.frames_max ?? 30)}" value="${esc(state.framesMax)}" aria-label="截图上限"><input class="input" id="nt-frames-steps" type="number" min="1" max="24" placeholder="${esc(d.frames_steps ?? 16)}" value="${esc(state.framesSteps)}" aria-label="取帧轮数"><input class="input" id="nt-vision-concurrency" type="number" min="1" max="4" placeholder="${esc(d.vision_concurrency ?? 2)}" value="${esc(state.visionConcurrency)}" aria-label="视觉并发"></div>
          <span class="hint">长课建议截图上限 30–60；视觉并发只影响截图转文字速度，接口限流时调回 1</span>
        </label>
        <label class="field full"><span>手动术语表</span>
          <input class="input" id="nt-manual-glossary" placeholder="Copilot, GPT-4 Turbo, DALL·E 3, pandas" value="${esc(state.glossary)}">
          <span class="hint">逗号分隔；会追加到自动术语表，用于纠正专名</span>
        </label>
        <label class="field full"><span>手动模型名（可选）</span>
          <input class="input" id="nt-model-manual" placeholder="留空使用上方模型选择；模型列表获取失败时可填" value="${esc(state.modelManual)}">
        </label>
      </div>
      <div class="adv-checks">
        <label class="check-control"><input type="checkbox" id="nt-no-llm" ${state.noLlm ? 'checked' : ''}><span>不用大模型（抽取式，质量低）</span></label>
        <label class="check-control"><input type="checkbox" id="nt-keep-audio" ${state.keepAudio ? 'checked' : ''}><span>保留音频 wav</span></label>
        <label class="check-control"><input type="checkbox" id="nt-raw-subtitle" ${state.rawSubtitle ? 'checked' : ''}><span>文末附原始转写</span></label>
        <label class="check-control" title="只转换字幕 / ASR 转写文本；已经是简体时不会变化"><input type="checkbox" id="nt-t2s" ${state.t2s ? 'checked' : ''}><span>繁转简（只处理转写稿）</span></label>
      </div>
      <div class="row" style="margin-top:14px"><button class="btn small subtle" id="nt-adv-reset">恢复默认</button></div>
    </div>
  </details>`;
}

function subtitleBox() {
  return `<div class="advanced-section">
    <h4>手动字幕（可选）</h4>
    <div class="row wrap">
      <input class="input" type="file" id="nt-subfile" accept=".srt,.json" style="padding:8px;max-width:340px">
      <button class="btn small subtle" id="nt-subclear" ${state.subFile ? '' : 'disabled'}>清除</button>
    </div>
    <div class="hint" id="nt-submeta">${state.subFile
      ? `已上传：${esc(state.subFile.name)}（只用于本次第一个处理的分集）`
      : '未选择。只用于本次第一个处理的分集，适合官方无字幕的课。'}</div>
  </div>`;
}

export default async function newTask() {
  const page = document.getElementById('page');
  meta = await api.get('/api/meta');
  if (!page.isConnected) return null;
  if (meta?.asr?.cuda?.ok === false && state.asrDevice === 'cuda') state.asrDevice = 'auto';
  const tierKeys = new Set((meta.tiers || []).map((t) => t.key));
  if (!tierKeys.has(state.quality)) state.quality = meta.defaults?.quality || 'balanced';
  const presetKeys = new Set((meta.llm_presets || []).map((p) => p.key));
  if (state.preset && !presetKeys.has(state.preset)) {
    state.preset = meta.llm_preset || '';
    state.model = '';
    state.modelManual = '';
  }
  const profileKeys = new Set(['auto', 'none', ...(meta.course_profiles || []).map((p) => p.key)]);
  if (!profileKeys.has(state.profile)) state.profile = 'auto';

  function applyDefaults() {
    const d = meta.defaults || {};
    const cudaOk = meta?.asr?.cuda?.ok !== false;
    state.quality = d.quality || 'balanced';
    state.profile = d.course_profile || 'auto';
    state.preset = d.llm_preset || '';
    state.glossaryMode = d.glossary_mode || 'title+subtitle';
    state.frames = !!d.frames;
    state.factcheck = d.factcheck !== false;
    state.timestamps = !!d.timestamps;
    state.emoji = !!d.emoji;
    state.force = false;
    state.reviewRounds = '';
    state.asrDevice = (!cudaOk && d.asr_device === 'cuda') ? 'auto' : (d.asr_device || 'auto');
    state.subtitleLang = d.subtitle_lang || 'zh';
    // /api/running exposes one episode progress slot; multiple workers would
    // overwrite each other in the web UI. Keep the web form single-worker.
    state.jobs = 1;
    state.timeout = d.timeout_s ?? 0;
    state.framesMax = d.frames_max ?? '';
    state.framesSteps = d.frames_steps ?? '';
    state.visionConcurrency = d.vision_concurrency ?? '';
    state.frameAppendix = d.frame_appendix !== false;
    state.inlineFrames = d.inline_frames !== false;
    state.asrModel = '';
    state.glossary = d.glossary || '';
    state.reasoningEffort = d.reasoning_effort || '';
    state.fromStage = '';
    state.noLlm = !!d.no_llm;
    state.keepAudio = d.keep_audio !== false;
    state.rawSubtitle = !!d.raw_subtitle;
    state.t2s = d.t2s !== false;
  }
  if (!state.initialized) {
    applyDefaults();
    state.initialized = true;
  }
  state.peeking = false;
  let modelsSeq = 0;
  let peekSeq = 0;
  let peekTimer = null;

  function refreshModelOptions() {
    const select = page.querySelector('#nt-model');
    if (select) {
      select.innerHTML = `<option value="">供应商默认</option>${models.map((m) => `<option value="${esc(m.id)}" ${state.model === m.id ? 'selected' : ''}>${esc(m.name || m.id)}</option>`).join('')}`;
    }
    const hint = page.querySelector('#nt-model-hint');
    if (hint) {
      hint.textContent = state.modelsLoading
        ? '正在读取可用模型…'
        : state.modelsError
          ? `模型列表获取失败：${state.modelsError}。可在高级选项里手动填写模型名。`
          : `共 ${models.length} 个可用模型`;
    }
    updateSummary();
  }

  async function loadModels() {
    const presetKey = state.preset || '';
    const cached = modelsCache.get(presetKey);
    if (cached && Date.now() - cached.at < MODELS_CACHE_TTL_MS) {
      models = cached.models;
      state.modelsError = '';
      state.modelsLoading = false;
      return;
    }
    const seq = ++modelsSeq;
    state.modelsLoading = true;
    state.modelsError = '';
    try {
      const r = await api.get('/api/models' + (state.preset ? `?preset=${encodeURIComponent(state.preset)}` : ''), { timeout: 45_000 });
      if (seq !== modelsSeq || presetKey !== (state.preset || '')) return;
      if (r.ok === false) {
        models = [];
        state.modelsError = r.error || '未知错误';
      } else {
        models = r.models || [];
        state.modelsError = '';
        modelsCache.set(presetKey, { models, at: Date.now() });
      }
    } catch (e) {
      if (seq !== modelsSeq || presetKey !== (state.preset || '')) return;
      models = [];
      state.modelsError = e.message;
    }
    state.modelsLoading = false;
    if (page.isConnected) refreshModelOptions();
  }

  async function peek() {
    if (!page.isConnected) return;
    const url = state.url.trim();
    const seq = ++peekSeq;
    state.peekUrl = url;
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
    try { result = await api.get(`/api/peek?url=${encodeURIComponent(url)}`, { timeout: 45_000 }); }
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
    root.innerHTML = summary();
    root.querySelector('#start-task')?.addEventListener('click', start);
  }

  function updateAdvBadge() {
    const badge = page.querySelector('#nt-adv-badge');
    if (badge) badge.textContent = advancedBadge();
  }

  let cookieSeq = 0;
  async function ensureCookieVerified() {
    const c = meta?.cookie;
    if (!c?.configured || c.verify) return;
    const seq = ++cookieSeq;
    try {
      const r = await api.post('/api/settings/cookie/verify', undefined, { timeout: 45_000 });
      if (seq !== cookieSeq || !page.isConnected) return;
      meta.cookie = { ...c, verify: r.verify || null };
    } catch (e) {
      if (seq !== cookieSeq || !page.isConnected) return;
      meta.cookie = { ...c, verify: { ok: false, detail: `验证失败：${e.message}` } };
    }
    updateCookieWarning();
  }

  function updateCookieWarning() {
    const box = page.querySelector('#cookie-warning');
    if (box) box.innerHTML = cookieWarningHtml();
  }

  function paint() {
    const step = state.step;
    page.innerHTML = `<div class="page-head"><div><h1>新建任务</h1><div class="sub">粘贴链接，确认范围；转写、规划、截图与事实核查会自动完成。</div></div></div>
      <div id="cookie-warning">${cookieWarningHtml()}</div>
      ${stepBar()}
      <div class="newtask-layout">
        <div class="card card-pad">
          <div class="step-panel ${step === 1 ? 'active' : ''}">
            <label class="field"><span>视频或合集链接</span><input class="input" id="nt-url" placeholder="https://www.bilibili.com/video/BV...?p=1" value="${esc(state.url)}"><span class="hint">支持多 P 稿件、UGC 合集和 b23.tv 短链；不带 ?p= 时优先定位当前单集，不会默认整课。</span></label>
            <div id="nt-peek">${peekCard()}</div>
            ${subtitleBox()}
            <div class="row end" style="margin-top:18px"><button class="btn primary" id="nt-next" ${state.peek?.ok ? '' : 'disabled'}>下一步</button></div>
          </div>
          <div class="step-panel ${step === 2 ? 'active' : ''}">
            <div class="section-title">处理范围</div>
            ${[['link', '链接默认（有 ?p= 只跑该集，否则优先定位当前单集）'], ['all', '整个合集'], ['limit', '只处理前 N 集'], ['single', '只处理指定分集']].map(([k, l]) => `<label class="check-row radio-row"><input type="radio" name="scope" value="${k}" ${state.scope === k ? 'checked' : ''}><span class="text"><b>${l}</b></span></label>`).join('')}
            <div id="scope-extra" style="margin-top:12px">${state.scope === 'limit' ? `<label class="field"><span>N</span><input class="input" id="nt-limit" type="number" min="1" max="200" value="${state.limit}"></label>` : state.scope === 'single' ? `<label class="field"><span>第几集（数字或区间）</span><input class="input" id="nt-p" type="text" placeholder="例如 1-9,12,20-25" value="${esc(state.p)}"><span class="hint">支持 1,2,5、1-9，区间与数字可用逗号混用；只处理这些分集</span></label>` : ''}</div>
            <div class="row between" style="margin-top:18px"><button class="btn" id="nt-back">上一步</button><button class="btn primary" id="nt-next2">下一步</button></div>
          </div>
          <div class="step-panel ${step === 3 ? 'active' : ''}">
            <div class="form-grid">
              <label class="field"><span>质量档位</span><select class="select" id="nt-quality">${(meta.tiers || []).map((t) => `<option value="${esc(t.key)}" ${state.quality === t.key ? 'selected' : ''}>${esc(t.label)}</option>`).join('')}</select><span class="hint">${esc(qualityHintText())}</span></label>
              <label class="field"><span>课程类型</span><select class="select" id="nt-profile"><option value="auto" ${state.profile === 'auto' ? 'selected' : ''}>自动识别</option>${(meta.course_profiles || []).map((p) => `<option value="${esc(p.key)}" ${state.profile === p.key ? 'selected' : ''}>${esc(p.label)}</option>`).join('')}<option value="none" ${state.profile === 'none' ? 'selected' : ''}>不套预设</option></select><span class="hint">${esc(profileHintText())}</span></label>
              <label class="field"><span>模型供应商</span><select class="select" id="nt-preset">${(meta.llm_presets || []).map((p) => `<option value="${esc(p.key)}" ${state.preset === p.key ? 'selected' : ''}>${esc(p.label || p.key)}</option>`).join('')}</select></label>
              <label class="field"><span>模型</span><select class="select" id="nt-model"><option value="">供应商默认</option>${models.map((m) => `<option value="${esc(m.id)}" ${state.model === m.id ? 'selected' : ''}>${esc(m.name || m.id)}</option>`).join('')}</select><span class="hint" id="nt-model-hint">${state.modelsLoading ? '正在读取可用模型…' : state.modelsError ? `模型列表获取失败：${esc(state.modelsError)}。可在高级选项里手动填写模型名。` : `共 ${models.length} 个可用模型`}</span></label>
              <label class="field"><span>自动术语表</span><select class="select" id="nt-glossary-mode"><option value="title+subtitle" ${state.glossaryMode === 'title+subtitle' ? 'selected' : ''}>标题 + 字幕</option><option value="title" ${state.glossaryMode === 'title' ? 'selected' : ''}>只用标题</option><option value="subtitle" ${state.glossaryMode === 'subtitle' ? 'selected' : ''}>只用字幕</option><option value="off" ${state.glossaryMode === 'off' ? 'selected' : ''}>不用</option></select></label>
              <label class="field"><span>标题表情</span><label class="check-control"><input type="checkbox" id="nt-emoji" ${state.emoji ? 'checked' : ''}><span>章节标题显示 emoji</span></label></label>
              <label class="field"><span>按需截图</span><label class="check-control"><input type="checkbox" id="nt-frames" ${state.frames ? 'checked' : ''}><span>让模型自己决定看画面</span></label></label>
              <label class="field"><span>事实核查</span><label class="check-control"><input type="checkbox" id="nt-factcheck" ${state.factcheck ? 'checked' : ''}><span>核查事实与归属，允许补充纠正</span></label></label>
              <label class="field"><span>图片用法</span>
                <div class="row wrap">
                  <label class="check-control ${state.frames ? '' : 'is-disabled'}" title="允许模型把关系图、代码界面、公式截图放进相关正文"><input type="checkbox" id="nt-inline-frames" ${state.inlineFrames ? 'checked' : ''} ${state.frames ? '' : 'disabled'}><span>正文内联图示 / 截图</span></label>
                  <label class="check-control ${state.frames ? '' : 'is-disabled'}" title="文末追加带时间的截图与画面文字"><input type="checkbox" id="nt-frame-appendix" ${state.frameAppendix ? 'checked' : ''} ${state.frames ? '' : 'disabled'}><span>文末附「画面摘录」</span></label>
                </div>
                <span class="hint">${state.frames ? '都关掉时只保留画面文字，不往笔记里放图片；对已缓存的截图也生效' : '先勾选「按需截图」才能调整图片用法'}</span>
              </label>
              <label class="field"><span>笔记时间戳</span><label class="check-control"><input type="checkbox" id="nt-timestamps" ${state.timestamps ? 'checked' : ''}><span>文末生成时间轴</span></label></label>
              <label class="field full"><span>缓存</span><label class="check-control"><input type="checkbox" id="nt-force" ${state.force ? 'checked' : ''}><span>忽略已有产物，全部重跑</span></label></label>
            </div>
            ${advancedOptions()}
            <div class="row" style="margin-top:18px"><button class="btn" id="nt-back2">上一步</button></div>
          </div>
        </div>
        <div id="nt-summary">${summary()}</div>
      </div>`;
    wire();
    enhanceSelects(page);
  }

  function updateSubMeta() {
    const metaBox = page.querySelector('#nt-submeta');
    if (metaBox) {
      metaBox.textContent = state.subFile
        ? `已上传：${state.subFile.name}（只用于本次第一个处理的分集）`
        : '未选择。只用于本次第一个处理的分集，适合官方无字幕的课。';
    }
    const clear = page.querySelector('#nt-subclear');
    if (clear) clear.disabled = !state.subFile;
    updateSummary();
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
    url?.addEventListener('blur', () => {
      clearTimeout(peekTimer);
      state.url = url.value;
      // Clicking a button first blurs the input; don't restart a finished peek and disable that button.
      if (state.peekUrl === state.url.trim() && (state.peek || state.peeking)) return;
      peek();
    });
    page.querySelector('#nt-next')?.addEventListener('click', () => { state.step = 2; paint(); });
    page.querySelectorAll('input[name="scope"]').forEach((r) => r.addEventListener('change', () => { state.scope = r.value; paint(); }));
    page.querySelector('#nt-limit')?.addEventListener('change', (e) => { state.limit = Math.max(1, +e.target.value || 1); paint(); });
    page.querySelector('#nt-p')?.addEventListener('input', (e) => { state.p = e.target.value; updateSummary(); });
    page.querySelector('#nt-back')?.addEventListener('click', () => { state.step = 1; paint(); });
    page.querySelector('#nt-next2')?.addEventListener('click', () => { state.step = 3; paint(); });
    page.querySelector('#nt-back2')?.addEventListener('click', () => { state.step = 2; paint(); });
    page.querySelector('#nt-quality')?.addEventListener('change', (e) => { state.quality = e.target.value; paint(); });
    page.querySelector('#nt-profile')?.addEventListener('change', (e) => { state.profile = e.target.value; paint(); });
    page.querySelector('#nt-preset')?.addEventListener('change', async (e) => {
      state.preset = e.target.value;
      state.model = '';
      state.modelManual = '';
      await loadModels();
      paint();
    });
    page.querySelector('#nt-model')?.addEventListener('change', (e) => { state.model = e.target.value; updateSummary(); });
    page.querySelector('#nt-glossary-mode')?.addEventListener('change', (e) => { state.glossaryMode = e.target.value; updateSummary(); });
    page.querySelector('#nt-emoji')?.addEventListener('change', (e) => { state.emoji = e.target.checked; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-frames')?.addEventListener('change', (e) => { state.frames = e.target.checked; paint(); });
    page.querySelector('#nt-factcheck')?.addEventListener('change', (e) => { state.factcheck = e.target.checked; updateSummary(); });
    page.querySelector('#nt-timestamps')?.addEventListener('change', (e) => { state.timestamps = e.target.checked; updateSummary(); });
    page.querySelector('#nt-force')?.addEventListener('change', (e) => { state.force = e.target.checked; updateSummary(); });

    const adv = page.querySelector('#nt-advanced');
    adv?.addEventListener('toggle', () => { state.advancedOpen = adv.open; });
    page.querySelector('#nt-review')?.addEventListener('change', (e) => { state.reviewRounds = e.target.value; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-device')?.addEventListener('change', (e) => { state.asrDevice = e.target.value; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-subtitle-lang')?.addEventListener('change', (e) => { state.subtitleLang = e.target.value; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-asr-model')?.addEventListener('change', (e) => { state.asrModel = e.target.value; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-jobs')?.addEventListener('change', (e) => {
      state.jobs = clampedInt(e.target.value, 1, Number(meta?.max_jobs || 2)) ?? 1;
      e.target.value = String(state.jobs);
      updateSummary();
      updateAdvBadge();
    });
    page.querySelector('#nt-timeout')?.addEventListener('change', (e) => { state.timeout = Math.max(0, +e.target.value || 0); e.target.value = state.timeout; updateSummary(); updateAdvBadge(); });
    const bindNumber = (id, key, min, max) => {
      const el = page.querySelector(id);
      if (!el) return;
      const sync = () => { state[key] = clampNumberInput(el, min, max); updateSummary(); updateAdvBadge(); };
      el.addEventListener('input', sync);
      el.addEventListener('change', sync);
      el.addEventListener('blur', sync);
    };
    bindNumber('#nt-frames-max', 'framesMax', 1, 60);
    bindNumber('#nt-frames-steps', 'framesSteps', 1, 24);
    bindNumber('#nt-vision-concurrency', 'visionConcurrency', 1, 4);
    page.querySelector('#nt-frame-appendix')?.addEventListener('change', (e) => { state.frameAppendix = e.target.checked; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-inline-frames')?.addEventListener('change', (e) => { state.inlineFrames = e.target.checked; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-reasoning')?.addEventListener('change', (e) => { state.reasoningEffort = e.target.value; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-from-stage')?.addEventListener('change', (e) => { state.fromStage = e.target.value; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-manual-glossary')?.addEventListener('input', (e) => { state.glossary = e.target.value; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-model-manual')?.addEventListener('input', (e) => { state.modelManual = e.target.value; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-no-llm')?.addEventListener('change', (e) => { state.noLlm = e.target.checked; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-keep-audio')?.addEventListener('change', (e) => { state.keepAudio = e.target.checked; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-raw-subtitle')?.addEventListener('change', (e) => { state.rawSubtitle = e.target.checked; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-t2s')?.addEventListener('change', (e) => { state.t2s = e.target.checked; updateSummary(); updateAdvBadge(); });
    page.querySelector('#nt-adv-reset')?.addEventListener('click', () => {
      applyDefaults();
      state.modelManual = '';
      state.advancedOpen = true;
      paint();
    });

    const subInput = page.querySelector('#nt-subfile');
    subInput?.addEventListener('change', async () => {
      const file = subInput.files?.[0];
      if (!file) return;
      if (!/\.(srt|json)$/i.test(file.name)) { toast('只支持 .srt / .json 字幕', 'error'); subInput.value = ''; return; }
      if (file.size > 5 * 1024 * 1024) { toast('字幕文件过大（上限 5MB）', 'error'); subInput.value = ''; return; }
      state.uploadingSub = true;
      try {
        const r = await api.post('/api/subtitle', { name: file.name, text: await file.text() });
        state.subFile = { path: r.path, name: r.name };
        updateSubMeta();
        toast('字幕已上传');
      } catch (e) { toast(e.message, 'error'); }
      finally {
        state.uploadingSub = false;
        subInput.value = '';
      }
    });
    page.querySelector('#nt-subclear')?.addEventListener('click', () => {
      state.subFile = null;
      updateSubMeta();
    });

    page.querySelector('#start-task')?.addEventListener('click', start);
  }

  async function start() {
    if (!state.peek?.ok) return;
    const parsed = parseEpisodes(state.p);
    if (state.scope === 'single' && parsed === null) {
      toast('分集格式应为 1,2,5 或 1-9,12 这样的数字/区间列表', 'error');
      return;
    }
    if (state.scope === 'single' && !parsed.length) {
      toast('请填写要处理的分集', 'error');
      return;
    }
    const btn = page.querySelector('#start-task');
    if (btn) btn.disabled = true;
    const linkEpisode = state.scope === 'link' && state.peek?.count === 1 && state.peek?.episode_index
      ? String(state.peek.episode_index)
      : null;
    const onlyPage = state.scope === 'single' ? parsed.join(',') : linkEpisode;
    const allPages = state.scope === 'all' || state.scope === 'limit'
      || (state.scope === 'link' && !onlyPage && (state.peek?.count || 0) > 1);
    const body = {
      url: state.url,
      quality: state.quality,
      course_profile: state.profile,
      llm_preset: state.preset || null,
      model: state.modelManual.trim() || state.model || null,
      glossary_mode: state.glossaryMode,
      glossary: state.glossary.trim() || null,
      frames: state.frames,
      factcheck: state.factcheck,
      frames_max: clampedInt(state.framesMax, 1, 60),
      frames_steps: clampedInt(state.framesSteps, 1, 24),
      vision_concurrency: clampedInt(state.visionConcurrency, 1, 4),
      frame_appendix: state.frameAppendix,
      inline_frames: state.inlineFrames,
      timestamps: state.timestamps,
      emoji: state.emoji,
      force: state.force,
      all_pages: allPages,
      limit: state.scope === 'limit' ? state.limit : null,
      p: onlyPage,
      review_rounds: state.reviewRounds === '' ? null : Number(state.reviewRounds),
      asr_device: state.asrDevice,
      asr_model: state.asrModel || null,
      subtitle_lang: state.subtitleLang,
      jobs: state.jobs,
      timeout_s: Number(state.timeout) || 0,
      reasoning_effort: state.reasoningEffort || null,
      from_stage: state.fromStage || null,
      no_llm: state.noLlm,
      keep_audio: state.keepAudio,
      raw_subtitle: state.rawSubtitle,
      t2s: state.t2s,
      subtitle_file: state.subFile?.path || null,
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
      state.modelManual = '';
      state.subFile = null;
      state.advancedOpen = false;
      applyDefaults();
      navigate('/runs');
    } catch (e) {
      toast(e.message, 'error');
      if (btn) btn.disabled = false;
    }
  }

  paint();
  ensureCookieVerified();
  loadModels().then(() => {
    if (!page.isConnected) return;
    refreshModelOptions();
  });
  return {
    title: '新建任务',
    crumb: [],
    unmount: () => { if (peekTimer) clearTimeout(peekTimer); peekTimer = null; },
  };
}
