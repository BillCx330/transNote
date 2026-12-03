import { api } from '../api.js?v=20261203-onboarding';
import { esc, fmtWhen, fmtDuration, emptyState, thumb, toast } from '../ui.js?v=20261203-onboarding';

const STAGE_LABELS = {
  acquire: '采集', transcribe: '转写', normalize: '清洗', segment: '分章',
  frames: '取帧', outline: '规划', summarize: '整理', render: '渲染',
};

function stat(label, value, meta = '') {
  return `<div class="metric"><div class="metric-label">${esc(label)}</div><div class="metric-value">${esc(value)}</div><div class="metric-meta">${esc(meta)}</div></div>`;
}

function activeRun(running) {
  if (!running?.running) {
    return `<div class="now-copy">
      <div class="now-kicker">当前没有任务</div>
      <h2>把一节课，变成一份可以慢慢读的讲义。</h2>
      <p>粘贴 B 站链接，采集、转写、整理与排版交给流水线。</p>
      <div class="now-actions"><a class="btn primary" href="/new" data-link>新建任务</a><a class="btn subtle" href="/courses" data-link>浏览课程库</a></div>
    </div>`;
  }
  const p = running.progress || {};
  const ep = running.episode || {};
  const stages = running.stages || {};
  const pills = Object.entries(STAGE_LABELS).map(([k, label]) => {
    const s = stages[k] || 'pending';
    return `<span class="stage-pill ${s === 'done' ? 'done' : s === 'running' ? 'run' : ''}">${label}</span>`;
  }).join('');
  const pct = Number(p.episode_percent || 0);
  const pos = ep.index ?? ep.idx ?? 1;
  const total = ep.total ?? p.episodes_total;
  const single = Number(total || p.episodes_total || 1) <= 1;
  const barPct = single ? pct : Number(p.course_percent || 0);
  const part = String(ep.title || '').trim();
  const course = String(running.course_title || '').trim();
  const partNote = !single && part && part !== course ? ` · 分P「${esc(part)}」` : '';
  return `<div class="now-copy">
    <div class="now-kicker"><span class="live-dot"></span>正在处理${p.stage ? ` · ${esc(STAGE_LABELS[p.stage] || p.stage)}` : ''}</div>
    <h2>${esc(course || part || '准备中…')}</h2>
    <p>第 ${esc(pos)} 集${total ? ` / 共 ${esc(total)} 集` : ''}${partNote} · 已用 ${fmtDuration(p.elapsed_s)}</p>
    <div class="stage-line">${pills}</div>
    <div class="progress large"><i style="width:${Math.min(100, Math.max(0, barPct))}%"></i></div>
    <div class="now-progress-meta"><span>${single ? '本集' : '合集'} ${single ? pct.toFixed(1) : Number(p.course_percent || 0).toFixed(1)}%</span><span>${esc(p.episodes_done || 0)}/${esc(p.episodes_total || 0)} 集${p.episodes_failed ? ` · 失败 ${esc(p.episodes_failed)}` : ''}</span></div>
  </div>
  <div class="now-aside">
    <div class="now-value">${pct.toFixed(0)}<small>%</small></div>
    <div class="now-value-label">本集进度</div>
    <a class="btn small" href="/runs" data-link>查看任务</a>
  </div>`;
}

function recentCourses(items) {
  if (!items?.length) {
    return emptyState('还没有课程', '粘贴一个 B 站链接，生成第一份讲义。', '<a class="btn primary" href="/new" data-link>新建任务</a>');
  }
  return items.map((c) => `
    <a class="course-mini" href="/courses/${encodeURIComponent(c.course_id)}" data-link style="color:inherit">
      ${thumb(c.title, c.cover_url, 'cover')}
      <div class="info"><div class="name">${esc(c.title)}</div><div class="meta">${esc(c.up_name || '')} · ${esc(c.done)}/${esc(c.total)} 集 · ${fmtWhen(c.updated_at)}</div></div>
      <div class="pct">${Number(c.percent || 0).toFixed(0)}%</div>
    </a>`).join('');
}

function failureList(items) {
  if (!items?.length) return '<div class="mini" style="padding:14px 0">没有失败项。</div>';
  return `<div class="fail-list">${items.map((f) => `
    <div class="fail-item"><div class="fail-info"><div class="fail-title">P${esc(f.idx)} ${esc(f.title || '')}</div><div class="fail-meta"><b class="fail-code">${esc(f.code || f.stage || '失败')}</b></div></div><a class="btn small subtle" href="/courses/${encodeURIComponent(f.course_id)}?tab=failed" data-link>查看</a></div>`).join('')}</div>`;
}

export default async function overview() {
  const page = document.getElementById('page');
  const data = await api.get('/api/overview');
  if (!page.isConnected) return null;
  const s = data.stats || {};
  const render = () => {
    const completion = s.episodes ? ((s.done ?? 0) / s.episodes) * 100 : 0;
    page.innerHTML = `
      <div class="page-head">
        <div><h1>概览</h1><div class="sub">把 B 站课程变成可阅读、可检索的讲义。</div></div>
        <div class="actions"><button class="btn small subtle" id="ov-refresh">刷新</button></div>
      </div>
      <section class="overview-now">${activeRun(data.running)}</section>
      <div class="metric-strip">
        ${stat('课程', s.courses ?? 0, '已登记的合集')}
        ${stat('完成度', `${completion.toFixed(1)}%`, `${s.done ?? 0} 集已完成`)}
        ${stat('讲义', s.notes ?? 0, 'notes/ 中的成品')}
        ${stat('失败', s.failed ?? 0, s.failed ? '需要处理' : '运行正常')}
      </div>
      <div class="overview-columns">
        <section class="overview-section">
          <header class="section-head"><h2>最近课程</h2><a href="/courses" data-link>全部课程</a></header>
          <div id="ov-recent">${recentCourses(data.recent)}</div>
        </section>
        <section class="overview-section">
          <header class="section-head"><h2>需要处理</h2><a href="/runs" data-link>任务中心</a></header>
          <div id="ov-failed">${failureList(data.failed_items)}</div>
        </section>
      </div>
      <footer class="env-line">
        <span><b>模型</b>${esc(data.model || '—')}</span>
        <span><b>供应商</b>${esc(data.preset || '默认')}</span>
        <span><b>大模型</b>${data.llm_configured ? '已配置' : '未配置'}</span>
        <span><b>服务</b>正常</span>
      </footer>`;
    page.querySelector('#ov-refresh')?.addEventListener('click', async () => {
      try { await overview(); } catch (e) { toast(e.message, 'error'); }
    });
  };
  render();
  return { title: '概览', crumb: [] };
}
