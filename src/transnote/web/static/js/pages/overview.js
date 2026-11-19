import { api } from '../api.js';
import { esc, fmtWhen, fmtDuration, statusBadge, emptyState } from '../ui.js';

const STAGE_LABELS = {
  acquire: '采集', transcribe: '转写', normalize: '清洗', segment: '分章',
  frames: '取帧', summarize: '整理', render: '渲染',
};

function stat(label, value, meta = '') {
  return `<div class="stat"><div class="label">${esc(label)}</div><div class="value">${esc(value)}</div><div class="meta">${esc(meta)}</div></div>`;
}

function activeRun(running) {
  if (!running?.running) {
    return `<div class="card card-pad"><div class="row between"><div><h3 style="margin:0 0 4px">当前没有任务</h3><div class="mini">新建一个任务，或去课程库继续未完成的合集。</div></div><a class="btn primary" href="/new" data-link>新建任务</a></div></div>`;
  }
  const p = running.progress || {};
  const ep = running.episode || {};
  const stages = running.stages || {};
  const pills = Object.entries(STAGE_LABELS).map(([k, label]) => {
    const s = stages[k] || 'pending';
    return `<span class="stage-pill ${s === 'done' ? 'done' : s === 'running' ? 'run' : ''}">${label}</span>`;
  }).join('');
  const pct = Number(p.episode_percent || 0);
  return `<div class="card active-run">
    <div class="run-top">
      <div style="flex:1;min-width:0">
        <div class="mini">${esc(running.course_title || '当前任务')}</div>
        <h3>${esc(ep.title || '准备中…')}</h3>
        <div class="mini">${p.stage ? `${esc(STAGE_LABELS[p.stage] || p.stage)} · ` : ''}已用 ${fmtDuration(p.elapsed_s)}${p.remaining_s != null ? ` · 预计还需 ${fmtDuration(p.remaining_s)}` : ''}</div>
      </div>
      ${statusBadge('running')}
      <a class="btn small" href="/runs" data-link>查看任务</a>
    </div>
    <div class="stage-line">${pills}</div>
    <div class="row" style="justify-content:space-between;margin-bottom:5px"><span class="mini">本次任务 ${Number(p.course_percent || 0).toFixed(1)}%</span><span class="mini num">${p.episodes_done || 0}/${p.episodes_total || 0} 集${p.episodes_failed ? ` · 失败 ${p.episodes_failed}` : ''}</span></div>
    <div class="progress large"><i style="width:${Math.min(100, Math.max(0, Number(p.course_percent || 0)))}%"></i></div>
    <div class="mini" style="margin-top:6px">本集 ${pct.toFixed(1)}%${p.remaining_episodes != null ? ` · 还剩 ${p.remaining_episodes} 集` : ''}</div>
  </div>`;
}

function recentCourses(items) {
  if (!items?.length) {
    return emptyState('还没有课程', '粘贴一个 B 站链接，生成第一份讲义。', '<a class="btn primary" href="/new" data-link>新建任务</a>');
  }
  return items.map((c) => `
    <a class="course-mini" href="/courses/${encodeURIComponent(c.course_id)}" data-link style="color:inherit">
      ${c.cover_url ? `<img class="cover" src="${esc(c.cover_url)}" alt="" onerror="this.style.display='none'">` : '<div class="cover"></div>'}
      <div class="info"><div class="name">${esc(c.title)}</div><div class="meta">${esc(c.up_name || '')} · ${c.done}/${c.total} 集 · ${fmtWhen(c.updated_at)}</div></div>
      <div class="pct">${Number(c.percent || 0).toFixed(0)}%</div>
    </a>`).join('');
}

function failureList(items) {
  if (!items?.length) return '<div class="mini" style="padding:12px 0">没有失败项。</div>';
  return `<div class="fail-list">${items.map((f) => `
    <div class="fail-item"><span class="dot"></span><span class="grow">P${f.idx} ${esc(f.title || '')} · ${esc(f.code || f.stage || '失败')}</span><a class="btn small subtle" href="/courses/${encodeURIComponent(f.course_id)}" data-link>查看</a></div>`).join('')}</div>`;
}

export default async function overview() {
  const data = await api.get('/api/overview');
  const s = data.stats || {};
  const page = document.getElementById('page');
  const render = () => {
    page.innerHTML = `
      <div class="page-head">
        <div><h1>概览</h1><div class="sub">把 B 站课程变成可阅读、可检索的讲义。</div></div>
        <div class="actions"><button class="btn" id="ov-refresh">刷新</button></div>
      </div>
      <div class="hero">
        <div><h2>${data.running?.running ? '正在生成讲义' : '今天想学点什么？'}</h2><p>${data.running?.running ? '任务在后台运行，离开页面也不会中断。' : '粘贴链接，选择课程类型，剩下的交给流水线。'}</p></div>
        <div class="hero-art">✦</div>
      </div>
      <div class="stat-grid">
        ${stat('课程', s.courses ?? 0, '已登记的合集')}
        ${stat('单集', s.episodes ?? 0, `${s.done ?? 0} 已完成 · ${s.pending ?? 0} 待处理`)}
        ${stat('讲义', s.notes ?? 0, 'notes/ 中的成品')}
        ${stat('失败', s.failed ?? 0, s.failed ? '需要处理' : '运行正常')}
      </div>
      <div class="overview-grid">
        <div class="stack">
          ${activeRun(data.running)}
          <div class="card"><div class="card-head"><h2>最近课程</h2><div class="right"><a class="btn small subtle" href="/courses" data-link>全部课程</a></div></div><div class="card-body" id="ov-recent">${recentCourses(data.recent)}</div></div>
        </div>
        <div class="stack">
          <div class="card"><div class="card-head"><h2>需要处理</h2><div class="right"><a class="btn small subtle" href="/runs" data-link>任务中心</a></div></div><div class="card-body" id="ov-failed">${failureList(data.failed_items)}</div></div>
          <div class="card"><div class="card-head"><h2>运行环境</h2></div><div class="card-body" style="display:grid;gap:8px">
            <div class="row between"><span class="mini">模型</span><b style="font-size:12px">${esc(data.model || '—')}</b></div>
            <div class="row between"><span class="mini">供应商</span><b style="font-size:12px">${esc(data.preset || '默认')}</b></div>
            <div class="row between"><span class="mini">大模型</span><span class="badge ${data.llm_configured ? 'success' : 'warn'}">${data.llm_configured ? '已配置' : '未配置'}</span></div>
            <div class="row between"><span class="mini">服务</span><span class="badge success">正常</span></div>
          </div></div>
        </div>
      </div>`;
    page.querySelector('#ov-refresh')?.addEventListener('click', () => overview());
  };
  render();
  return { title: '概览', crumb: [{ label: '工作台' }, { label: '概览' }] };
}
