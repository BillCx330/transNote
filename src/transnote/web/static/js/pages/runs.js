import { api } from '../api.js?v=20261203-concurrency3';
import { esc, safeHref, fmtDuration, fmtWhen, statusBadge, toast, thumb, copyText, confirmDialog, openDeleteScope } from '../ui.js?v=20261203-concurrency3';

const STAGE_LABELS = {
  acquire: '采集', transcribe: '转写', normalize: '清洗', segment: '分章',
  frames: '取帧', outline: '规划', summarize: '整理', render: '渲染',
};

export default async function runs() {
  const page = document.getElementById('page');
  let timer = null;
  let pollBusy = false;
  let mode = '';
  let idleKey = '';
  let failedKey = null;
  let hiddenSeq = 0;
  let currentLogSeq = 0;
  let currentWindowStart = 0;
  let renderedLogs = [];
  let logPinned = true;
  let currentLogs = [];
  let tick = 0;
  let cachedStatus = null;
  let refreshSeq = 0;
  let historyKey = '';

  page.innerHTML = `<div class="page-head"><div><h1>任务</h1><div class="sub">当前任务进度、阶段日志与失败重试。</div></div></div>
    <div class="run-grid"><div class="stack" id="run-left"></div><div class="stack" id="run-right"></div></div>
    <div id="run-history" style="margin-top:24px"></div>`;
  const left = page.querySelector('#run-left');
  const right = page.querySelector('#run-right');
  const historyBox = page.querySelector('#run-history');

  function atBottom(box) {
    return box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  }

  function logsHtml(lines) {
    return lines.map((line) => {
      const text = cleanLogLine(line);
      const match = text.match(/^(\d{2}:\d{2}:\d{2})\s*(.*)$/);
      const time = match ? match[1] : '';
      const msg = match ? match[2].replace(/^\s+/, '') : text;
      const err = /✗|error|失败|AUTH/i.test(text) ? ' err' : '';
      return `<div class="log-line${err}"><span class="log-time">${time ? esc(time) : ''}</span><span class="log-msg">${esc(msg)}</span></div>`;
    }).join('');
  }

  function cleanLogLine(line) {
    const text = String(line);
    const marker = text.indexOf('→');
    if (marker < 0) return text;
    const tail = text.slice(marker + 1).trim();
    const toolLine = text.slice(0, marker).includes('工具 ');
    if (toolLine && (tail.length > 80 || tail.includes('\n') || /\[\d{2}:\d{2}\]/.test(tail))) {
      return `${text.slice(0, marker + 1)} …`;
    }
    return text;
  }

  function buildRunning() {
    left.innerHTML = `<div class="card run-active"><div class="card-head"><h2 id="run-course">当前任务</h2><div class="right">${statusBadge('running')}<button class="btn small danger" id="run-stop">停止</button></div></div><div class="card-body">
      <div class="run-ep-head">
        <div class="run-ep-info"><div class="run-ep-title" id="run-ep">准备中…</div><div class="mini" id="run-stage"></div></div>
        <div class="run-percent"><b id="run-ep-pct">0%</b><span>本集</span></div>
      </div>
      <div class="stage-line" id="run-stages"></div>
      <div class="run-progress">
        <div class="row between"><span class="mini" id="run-bar-label">进度</span><span class="mini num" id="run-course-pct"></span></div>
        <div class="progress large"><i id="run-bar" style="width:0%"></i></div>
      </div>
      <div class="run-stats" id="run-stats"></div>
      <div id="run-error"></div>
    </div></div>
    <div class="card"><div class="card-head"><h2>运行日志</h2><div class="right"><button class="btn small subtle" id="log-copy">复制</button><button class="btn small subtle" id="log-clear">清屏</button></div></div><div class="card-body"><div class="log-box" id="log-box"></div></div></div>`;
    mode = 'running';
    hiddenSeq = 0;
    currentLogSeq = 0;
    currentWindowStart = 0;
    renderedLogs = [];
    logPinned = true;

    left.querySelector('#run-stop')?.addEventListener('click', async () => {
      if (!await confirmDialog({
        title: '停止当前任务？',
        body: '<div class="mini">当前单集收尾后不再继续，已经生成的成果会保留。</div>',
        confirmText: '停止任务',
        danger: true,
      })) return;
      try {
        const r = await api.post('/api/cancel');
        if (r.ok === false) toast(r.detail || '没有在跑的任务', 'error');
        else toast('已请求停止');
      } catch (e) { toast(e.message, 'error'); }
    });
    left.querySelector('#log-copy')?.addEventListener('click', () => {
      const skip = Math.min(currentLogs.length, Math.max(0, hiddenSeq - currentWindowStart));
      const visible = currentLogs.slice(skip).map(cleanLogLine).join('\n');
      copyText(visible || '（暂无日志）');
    });
    left.querySelector('#log-clear')?.addEventListener('click', () => {
      hiddenSeq = currentLogSeq;
      renderedLogs = [];
      const box = left.querySelector('#log-box');
      if (box) box.innerHTML = '';
    });
    const box = left.querySelector('#log-box');
    box?.addEventListener('scroll', () => { logPinned = atBottom(box); });
  }

  function updateLogs(logs, seq = 0, windowStart = 0) {
    currentLogs = logs;
    currentLogSeq = Number(seq) || 0;
    currentWindowStart = Number(windowStart) || 0;
    if (hiddenSeq > currentLogSeq) {
      hiddenSeq = 0;
      renderedLogs = [];
    }
    const skip = Math.min(logs.length, Math.max(0, hiddenSeq - currentWindowStart));
    const visible = logs.slice(skip);
    const box = left.querySelector('#log-box');
    if (!box) return;

    let full = renderedLogs.length > visible.length;
    if (!full) {
      for (let i = 0; i < renderedLogs.length; i += 1) {
        if (renderedLogs[i] !== visible[i]) { full = true; break; }
      }
    }
    const follow = logPinned || atBottom(box);
    const oldTop = box.scrollTop;

    if (full) {
      box.innerHTML = logsHtml(visible);
      renderedLogs = visible.slice();
    } else if (visible.length > renderedLogs.length) {
      const fragment = document.createElement('div');
      fragment.innerHTML = logsHtml(visible.slice(renderedLogs.length));
      while (fragment.firstChild) {
        const node = fragment.firstChild;
        if (node.nodeType === 1 && node.classList.contains('log-line')) node.classList.add('is-new');
        box.appendChild(node);
      }
      renderedLogs = visible.slice();
    }

    if (follow) {
      box.scrollTop = box.scrollHeight;
      logPinned = true;
    } else {
      box.scrollTop = oldTop;
    }
  }

  function updateRunning(running) {
    if (mode !== 'running') buildRunning();
    const p = running.progress || {};
    const ep = running.episode || {};
    const pos = ep.index ?? ep.idx ?? 1;
    const total = ep.total ?? p.episodes_total;
    const part = String(ep.title || '').trim();
    const course = String(running.course_title || '当前任务').trim();
    const single = Number(total || p.episodes_total || 1) <= 1;
    let epLabel = `第 ${pos} 集${total ? ` / 共 ${total} 集` : ''}`;
    if (!single && part && part !== course) epLabel += ` · 分P「${part}」`;

    const stages = running.stages || {};
    const pills = Object.entries(STAGE_LABELS).map(([k, label]) => {
      const s = stages[k] || 'pending';
      return `<span class="stage-pill ${s === 'done' ? 'done' : s === 'running' ? 'run' : ''}">${label}</span>`;
    }).join('');

    left.querySelector('#run-course').textContent = course;
    left.querySelector('#run-ep').textContent = epLabel;
    const stageLabel = p.stage ? (STAGE_LABELS[p.stage] || p.stage) : '准备';
    left.querySelector('#run-stage').textContent = `${stageLabel} · 本阶段 ${fmtDuration(p.stage_elapsed_s || 0)} · 总已用 ${fmtDuration(p.elapsed_s)}`;
    left.querySelector('#run-ep-pct').textContent = `${Number(p.episode_percent || 0).toFixed(1)}%`;
    left.querySelector('#run-stages').innerHTML = pills;
    const barPct = single ? Number(p.episode_percent || 0) : Number(p.course_percent || 0);
    left.querySelector('#run-bar-label').textContent = single ? '本集进度' : '合集进度';
    left.querySelector('#run-course-pct').textContent = single
      ? `${Number(p.episode_percent || 0).toFixed(1)}%`
      : `${Number(p.course_percent || 0).toFixed(1)}% · ${p.episodes_done || 0}/${p.episodes_total || 0} 集`;
    left.querySelector('#run-bar').style.width = `${Math.min(100, Math.max(0, barPct))}%`;
    left.querySelector('#run-stats').style.display = single ? 'none' : 'flex';
    left.querySelector('#run-stats').innerHTML = `<div class="item"><b>${esc(p.episodes_succeeded ?? p.episodes_done ?? 0)}</b><span>已完成</span></div><div class="item"><b>${esc(p.episodes_failed || 0)}</b><span>失败</span></div><div class="item"><b>${esc(p.remaining_episodes ?? '—')}</b><span>剩余集数</span></div>`;
    left.querySelector('#run-error').innerHTML = running.last_error
      ? `<div class="error-banner"><b>${esc(running.last_error.code || '错误')}</b> · ${esc(running.last_error.message || '')}<div class="mini">${esc(running.last_error.hint || '')}</div></div>`
      : '';
    updateLogs(running.logs || [], running.log_seq, running.log_window_start);
  }

  function idleLeft(status) {
    const recent = status.slice(0, 6).map((c) => `
      <a class="course-mini" href="/courses/${encodeURIComponent(c.course_id)}" data-link style="color:inherit">
        ${thumb(c.title, c.cover_url, 'cover')}
        <div class="info"><div class="name">${esc(c.title)}</div><div class="meta">${c.done}/${c.total} 集 · ${fmtWhen(c.updated_at)}</div></div>
        ${statusBadge(c.percent >= 100 ? 'done' : c.failed?.length ? 'failed' : 'active')}
      </a>`).join('') || '<div class="mini">还没有课程。</div>';
    left.innerHTML = `<div class="card"><div class="card-head"><h2>最近状态</h2><div class="right"><a class="btn small subtle" href="/courses" data-link>全部课程</a></div></div><div class="card-body" style="display:grid;gap:2px">${recent}</div></div>`;
    mode = 'idle';
  }

  function failedList(failed, status = []) {
    const courses = status.length;
    const done = status.reduce((n, c) => n + Number(c.done || 0), 0);
    const total = status.reduce((n, c) => n + Number(c.total || 0), 0);
    const failedCount = failed.length;
    right.innerHTML = `<div class="card"><div class="card-head"><h2>任务概览</h2><div class="right">${failedCount ? `<span class="badge danger">${failedCount} 项待处理</span>` : '<span class="badge success">运行正常</span>'}</div></div><div class="card-body">
      <div class="run-stats">
        <div class="item"><b>${courses}</b><span>合集</span></div>
        <div class="item"><b>${done}</b><span>已完成</span></div>
        <div class="item"><b>${total}</b><span>总集数</span></div>
        <div class="item"><b class="${failedCount ? 'bad' : ''}">${failedCount}</b><span>失败项</span></div>
      </div>
      <div class="section-title" style="margin:14px 0 8px">${failedCount ? '需要处理' : '运行状态'}</div>
      ${failedCount ? `<div class="fail-list">${failed.map((f) => `<div class="fail-item"><div class="fail-info"><div class="fail-title">P${esc(f.idx)} ${esc(f.title)}</div><div class="fail-meta"><b class="fail-code">${esc(f.code || f.stage || '失败')}</b></div></div><div class="fail-actions"><button class="btn small" data-retry="${esc(f.course_id)}:${esc(f.idx)}">重试</button><button class="btn small danger" data-delete-fail="${esc(f.course_id)}:${esc(f.idx)}">删除</button></div></div>`).join('')}</div>` : '<div class="mini">没有失败项，所有课程状态正常。</div>'}
      <div class="hint" style="margin-top:14px">任务运行时，这里会显示失败分集和可用操作。</div>
      <div class="row" style="margin-top:14px"><a class="btn small primary" href="/new" data-link>新建任务</a><a class="btn small" href="/courses" data-link>课程库</a></div>
    </div></div>`;
    right.querySelectorAll('[data-retry]').forEach((b) => {
      b.onclick = async () => {
        const [cid, idx] = b.dataset.retry.split(':');
        let config = null;
        try { config = (await api.get(`/api/courses/${encodeURIComponent(cid)}`)).last_run?.config || null; } catch {}
        try { await api.post('/api/retry', { course_id: cid, idxs: [Number(idx)], config }); toast('已提交重试'); } catch (e) { toast(e.message, 'error'); }
      };
    });
    right.querySelectorAll('[data-delete-fail]').forEach((b) => {
      b.onclick = async () => {
        const [cid, idx] = b.dataset.deleteFail.split(':');
        const scope = await openDeleteScope({
          title: `删除失败项 P${idx}？`,
          intro: '默认只移除该集记录；中间产物和导出成品可选，删除会先进入回收站，可在设置 → 数据中恢复。',
          recordsHint: '单集状态、任务与产物索引',
          dataHint: '该集的字幕、转写、截图与 note.md',
          notesHint: 'notes/ 中对应的 Markdown 与 assets',
          onConfirm: (chosen) => api.delete(`/api/courses/${encodeURIComponent(cid)}/episodes/${idx}`, chosen),
        });
        if (!scope) return;
        toast('已删除');
        cachedStatus = null;
        await refresh();
      };
    });
  }

  async function loadHistory() {
    if (!historyBox) return;
    let data;
    try { data = await api.get('/api/runs?limit=20'); } catch { return; }
    const runs = data.items || [];
    const key = runs.map((r) => `${r.id}:${r.status}:${r.done}:${r.total}:${r.failed}:${r.title}`).join('|');
    if (key === historyKey) return;
    historyKey = key;
    if (!runs.length) {
      historyBox.innerHTML = '<div class="card"><div class="card-head"><h2>任务历史</h2></div><div class="card-body"><div class="mini">还没有任务历史。</div></div></div>';
      return;
    }
    const kindLabel = { grab: '处理', retry: '重试' };
    const qualityLabel = { draft: '草稿', fast: '速览', balanced: '标准', thorough: '精读', custom: '自定义' };
    const profileLabel = { programming: '编程', math: '数学', language: '语言', general: '通识' };
    historyBox.innerHTML = `<div class="card"><div class="card-head"><h2>任务历史</h2><div class="right"><span class="mini">最近 ${runs.length} 次</span></div></div><div class="card-body"><div class="table-wrap"><table class="data"><thead><tr><th>开始</th><th>合集</th><th>类型</th><th>配置</th><th>结果</th><th class="actions">日志</th></tr></thead><tbody>${runs.map((r) => `<tr>
      <td class="num">${esc(fmtWhen(r.created_at))}</td>
      <td><div class="title-main" title="${esc(r.title || r.course_id || '')}">${esc(r.title || r.course_id || '—')}</div></td>
      <td>${esc(kindLabel[r.kind] || r.kind || '—')}</td>
      <td><span class="mini">${esc([qualityLabel[r.quality] || r.quality, profileLabel[r.course_profile] || r.course_profile].filter(Boolean).join(' / ') || '默认')}</span></td>
      <td>${statusBadge(r.status || 'pending')} <span class="mini">${esc(r.done)}/${esc(r.total)}${r.failed ? ` · 失败 ${esc(r.failed)}` : ''}</span></td>
      <td class="actions">${r.log_url ? `<a class="btn small subtle" href="${esc(safeHref(r.log_url))}" target="_blank" rel="noreferrer">查看</a>` : '—'}</td>
    </tr>`).join('')}</tbody></table></div></div></div>`;
  }

  async function refresh() {
    const seq = ++refreshSeq;
    let running;
    let status;
    const withStatus = !cachedStatus || tick % 5 === 0;
    tick += 1;
    try {
      if (withStatus) {
        [running, status] = await Promise.all([api.get('/api/running'), api.get('/api/status')]);
      } else {
        running = await api.get('/api/running');
        status = cachedStatus;
      }
    } catch (e) {
      if (seq !== refreshSeq) return;
      mode = '';
      left.innerHTML = `<div class="error-banner">${esc(e.message)}</div>`;
      return;
    }
    if (seq !== refreshSeq) return;
    if (withStatus) cachedStatus = status;

    if (running.running) {
      updateRunning(running);
    } else {
      const key = status.slice(0, 6)
        .map((c) => `${c.course_id}:${c.done}:${c.total}:${c.failed?.length || 0}`)
        .join('|');
      if (mode !== 'idle' || key !== idleKey) {
        idleLeft(status);
        idleKey = key;
      }
    }

    const failed = status.flatMap((c) => (c.failed || []).map((f) => ({ ...f, course_id: c.course_id })));
    const fkey = `${status.map((c) => `${c.course_id}:${c.done}/${c.total}`).join('|')}::${failed.map((f) => `${f.course_id}:${f.idx}:${f.code || f.stage || ''}`).join('|')}`;
    if (fkey !== failedKey) {
      failedList(failed, status);
      failedKey = fkey;
    }
    if (withStatus) loadHistory().catch(() => {});
  }

  await refresh();
  if (!page.isConnected) return { title: '任务', crumb: [] };
  timer = setInterval(() => {
    if (!page.isConnected) { clearInterval(timer); timer = null; return; }
    if (document.hidden || pollBusy) return;
    pollBusy = true;
    refresh().catch(() => {}).finally(() => { pollBusy = false; });
  }, 1000);
  return {
    title: '任务',
    crumb: [],
    unmount: () => { if (timer) clearInterval(timer); timer = null; },
  };
}
