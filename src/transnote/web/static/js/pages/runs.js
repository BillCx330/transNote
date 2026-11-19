import { api } from '../api.js?v=20261119-modern16';
import { esc, fmtDuration, fmtWhen, statusBadge, toast, thumb } from '../ui.js?v=20261119-modern16';

const STAGE_LABELS = {
  acquire: '采集', transcribe: '转写', normalize: '清洗', segment: '分章',
  frames: '取帧', summarize: '整理', render: '渲染',
};

export default async function runs() {
  const page = document.getElementById('page');
  let timer = null;
  let lastLogs = '';
  let lastLeftKey = '';

  page.innerHTML = `<div class="page-head"><div><h1>任务</h1><div class="sub">当前任务进度、阶段日志与失败重试。</div></div></div>
    <div class="run-grid"><div class="stack" id="run-left"></div><div class="stack" id="run-right"></div></div>`;
  const left = page.querySelector('#run-left');
  const right = page.querySelector('#run-right');

  async function refresh() {
    let running;
    let status;
    try {
      [running, status] = await Promise.all([api.get('/api/running'), api.get('/api/status')]);
    } catch (e) {
      left.innerHTML = `<div class="error-banner">${esc(e.message)}</div>`;
      return;
    }
    const p = running.progress || {};
    const statusKey = status.slice(0, 6)
      .map((c) => `${c.course_id}:${c.done}:${c.total}:${c.failed?.length || 0}`)
      .join('|');
    const key = running.running
      ? JSON.stringify([running.course_title, running.episode?.title, p.stage, p.episode_percent, p.course_percent, p.episodes_done, p.episodes_failed, (running.logs || []).length, (running.logs || []).slice(-1)[0]])
      : `idle:${statusKey}`;
    if (running.running && key !== lastLeftKey) {
      lastLeftKey = key;
      const ep = running.episode || {};
      const stages = running.stages || {};
      const pills = Object.entries(STAGE_LABELS).map(([k, label]) => {
        const s = stages[k] || 'pending';
        return `<span class="stage-pill ${s === 'done' ? 'done' : s === 'running' ? 'run' : ''}">${label}</span>`;
      }).join('');
      left.innerHTML = `<div class="card"><div class="card-head"><h2>${esc(running.course_title || '当前任务')}</h2><div class="right">${statusBadge('running')}<button class="btn small danger" id="run-stop">停止</button></div></div><div class="card-body">
        <div class="row between"><div><b>${esc(ep.title || '准备中…')}</b><div class="mini">${p.stage ? esc(STAGE_LABELS[p.stage] || p.stage) : '准备'} · 已用 ${fmtDuration(p.elapsed_s)}${p.remaining_s != null ? ` · 预计还需 ${fmtDuration(p.remaining_s)}` : ''}</div></div><span class="mini num">${Number(p.episode_percent || 0).toFixed(1)}%</span></div>
        <div class="stage-line">${pills}</div>
        <div class="progress large"><i style="width:${Math.min(100, Number(p.course_percent || 0))}%"></i></div>
        <div class="run-stats"><div class="item"><b>${p.episodes_done || 0}</b><span>已完成</span></div><div class="item"><b>${p.episodes_failed || 0}</b><span>失败</span></div><div class="item"><b>${p.remaining_episodes ?? '—'}</b><span>剩余集数</span></div></div>
        ${running.last_error ? `<div class="error-banner"><b>${esc(running.last_error.code || '错误')}</b> · ${esc(running.last_error.message || '')}<div class="mini">${esc(running.last_error.hint || '')}</div></div>` : ''}
        <div class="later"></div>
      </div></div>
      <div class="card"><div class="card-head"><h2>运行日志</h2><div class="right"><button class="btn small subtle" id="log-copy">复制</button><button class="btn small subtle" id="log-clear">清屏</button></div></div><div class="card-body"><div class="log-box" id="log-box">${logsHtml(running.logs || [])}</div></div></div>`;
      left.querySelector('#run-stop')?.addEventListener('click', async () => {
        if (!confirm('停止当前任务？当前单集收尾后不再继续，成果会保留。')) return;
        try { await api.post('/api/cancel'); toast('已请求停止'); } catch (e) { toast(e.message, 'error'); }
      });
      left.querySelector('#log-copy')?.addEventListener('click', async () => {
        try { await navigator.clipboard.writeText((running.logs || []).join('\n')); toast('已复制日志'); } catch { toast('复制失败', 'error'); }
      });
      left.querySelector('#log-clear')?.addEventListener('click', () => { left.querySelector('#log-box').textContent = ''; });
      const box = left.querySelector('#log-box');
      const joined = (running.logs || []).join('\n');
      if (joined !== lastLogs) {
        lastLogs = joined;
        box.innerHTML = logsHtml(running.logs || []);
        box.scrollTop = box.scrollHeight;
      }
    } else if (!running.running && key !== lastLeftKey) {
      lastLeftKey = key;
      const recent = status.slice(0, 6).map((c) => `
        <a class="course-mini" href="/courses/${encodeURIComponent(c.course_id)}" data-link style="color:inherit">
          ${thumb(c.title, c.cover_url, 'cover')}
          <div class="info"><div class="name">${esc(c.title)}</div><div class="meta">${c.done}/${c.total} 集 · ${fmtWhen(c.updated_at)}</div></div>
          ${statusBadge(c.percent >= 100 ? 'done' : c.failed?.length ? 'failed' : 'active')}
        </a>`).join('') || '<div class="mini">还没有课程。</div>';
      left.innerHTML = `
        <div class="card run-empty">
          <div class="run-empty-icon">✦</div>
          <h3>准备好开始新的讲义</h3>
          <p class="mini">粘贴一个 B 站链接，transNote 会采集、转写并生成可阅读、可检索的笔记。</p>
          <div class="row wrap"><a class="btn primary" href="/new" data-link>新建任务</a><a class="btn" href="/courses" data-link>浏览课程库</a></div>
        </div>
        <div class="card"><div class="card-head"><h2>最近状态</h2><div class="right"><a class="btn small subtle" href="/courses" data-link>全部课程</a></div></div><div class="card-body" style="display:grid;gap:2px">${recent}</div></div>`;
    }
    const failed = status.flatMap((c) => (c.failed || []).map((f) => ({ ...f, course_id: c.course_id })));
    right.innerHTML = `<div class="card"><div class="card-head"><h2>失败项</h2><div class="right">${failed.length ? `<span class="badge">${failed.length}</span>` : ''}</div></div><div class="card-body">${failed.length ? `<div class="fail-list">${failed.map((f) => `<div class="fail-item"><div class="fail-info"><div class="fail-title">P${f.idx} ${esc(f.title)}</div><div class="fail-meta"><b class="fail-code">${esc(f.code || f.stage || '失败')}</b></div></div><button class="btn small" data-retry="${f.course_id}:${f.idx}">重试</button></div>`).join('')}</div>` : '<div class="mini" style="padding:10px 0">没有失败项。</div>'}</div></div>`;
    right.querySelectorAll('[data-retry]').forEach((b) => b.onclick = async () => {
      const [cid, idx] = b.dataset.retry.split(':');
      try { await api.post('/api/retry', { course_id: cid, idxs: [Number(idx)] }); toast('已提交重试'); } catch (e) { toast(e.message, 'error'); }
    });
  }

  function logsHtml(lines) {
    return lines.map((line) => {
      const text = String(line);
      return `<div class="${/✗|error|失败|AUTH/i.test(text) ? 'err' : ''}">${esc(text)}</div>`;
    }).join('');
  }

  await refresh();
  timer = setInterval(() => { if (!document.hidden) refresh().catch(() => {}); }, 2500);
  return {
    title: '任务',
    crumb: [],
    unmount: () => { if (timer) clearInterval(timer); },
  };
}
