import { api, qs } from '../api.js?v=20261203-concurrency3';
import { esc, safeHref, fmtWhen, fmtMs, statusBadge, toast, confirmDialog, emptyState, thumb, openDeleteScope } from '../ui.js?v=20261203-concurrency3';
import { navigate } from '../router.js?v=20261203-concurrency3';

async function openEpisodeDelete(course, ep, onDone) {
  const scope = await openDeleteScope({
    title: `删除 P${ep.idx}「${ep.title}」`,
    intro: '默认只移除这条分集记录；中间产物和导出笔记可选，删除会先进入回收站，可在设置 → 数据中恢复。',
    recordsHint: '任务、产物索引与单集状态',
    dataHint: '该集的字幕、转写、截图、note.md',
    notesHint: 'notes/ 中对应的 Markdown 与 assets',
    onConfirm: (chosen) => api.delete(`/api/courses/${encodeURIComponent(course.course_id)}/episodes/${ep.idx}`, chosen),
  });
  if (scope) {
    toast('已删除');
    onDone?.();
  }
}

export default async function courseDetail({ params, query }) {
  const page = document.getElementById('page');
  const courseId = params.id;
  let data = await api.get(`/api/courses/${encodeURIComponent(courseId)}`);
  if (!page.isConnected) return null;
  let filter = 'all';
  let q = '';
  let pageNo = 1;
  let searchTimer = null;
  let bulk = false;
  const selected = new Set();
  const limit = 50;
  let tab = query.get('tab') === 'failed' ? 'failed' : 'episodes';

  function filtered() {
    let eps = data.episodes || [];
    if (filter === 'done') eps = eps.filter((e) => e.status === 'done');
    if (filter === 'failed') eps = eps.filter((e) => e.status === 'failed');
    if (filter === 'pending') eps = eps.filter((e) => e.status === 'pending' || e.status === 'cancelled');
    if (filter === 'note') eps = eps.filter((e) => e.has_note);
    if (q.trim()) {
      const t = q.trim().toLowerCase();
      eps = eps.filter((e) => String(e.idx).includes(t) || (e.title || '').toLowerCase().includes(t));
    }
    return eps;
  }

  function render() {
    clearTimeout(searchTimer);
    const c = data.course;
    const eps = filtered();
    const pages = Math.max(1, Math.ceil(eps.length / limit));
    pageNo = Math.min(pageNo, pages);
    const shown = eps.slice((pageNo - 1) * limit, pageNo * limit);
    const focused = document.activeElement;
    const keepSearch = focused?.id === 'ep-q';
    const caret = keepSearch ? focused.selectionStart : null;
    page.innerHTML = `
      <div class="page-head"><div><h1>${esc(c.title)}</h1><div class="sub">${esc(c.up_name || '')} · ${esc(c.course_id)} · 最近处理 ${fmtWhen(c.updated_at)}</div></div><div class="actions"><a class="btn" href="/courses" data-link>返回课程库</a></div></div>
      <div class="detail-head">
        ${thumb(c.title, c.cover_url, 'detail-cover')}
        <div class="info">
          <div class="meta">${Number(c.percent || 0).toFixed(1)}% 完成 · ${c.done}/${c.total} 集 · ${c.notes || 0} 份笔记${c.failed_count ? ` · <span class="bad">${c.failed_count} 个失败</span>` : ''}</div>
          <div class="detail-stats"><div class="item"><b>${c.total}</b><span>总集数</span></div><div class="item"><b>${c.done}</b><span>已完成</span></div><div class="item"><b>${c.notes}</b><span>笔记</span></div><div class="item"><b>${c.failed_count}</b><span>失败</span></div></div>
          <div class="actions"><button class="btn primary" id="detail-continue">继续处理</button><button class="btn" id="detail-export">导出整课 docx</button><a class="btn" href="${esc(safeHref(c.source_url))}" target="_blank" rel="noreferrer">原视频</a><button class="btn danger" id="detail-delete">删除合集</button></div>
        </div>
      </div>
      <div class="tabs">
        <button class="tab ${tab==='episodes'?'active':''}" data-tab="episodes" aria-pressed="${tab==='episodes'}">分集</button>
        <button class="tab ${tab==='failed'?'active':''}" data-tab="failed" aria-pressed="${tab==='failed'}">失败项 ${c.failed_count?`(${c.failed_count})`:''}</button>
      </div>
      ${tab === 'episodes' ? `
        <div class="toolbar">
          <div class="search-wrap search"><input class="input" id="ep-q" placeholder="搜索标题或集数" value="${esc(q)}"><span class="search-ico">⌕</span></div>
          <div class="row wrap">${[['all','全部'],['done','已完成'],['failed','失败'],['pending','待处理'],['note','有笔记']].map(([k,l])=>`<button class="chip ${filter===k?'active':''}" data-filter="${k}" aria-pressed="${filter===k}">${l}</button>`).join('')}</div>
          ${bulk ? '<span class="chip active">批量</span>' : '<button class="chip" id="ep-bulk">批量选择</button>'}
          <span class="mini">${eps.length} 集</span>
        </div>
        ${bulk ? `<div class="bulkbar"><span class="mini" id="ep-selected">已选 ${selected.size}</span><span class="spacer"></span><button class="btn small" id="ep-select-all">全选本页</button><button class="btn small" id="ep-bulk-rerun" ${selected.size?'':'disabled'}>重跑选中</button><button class="btn small danger" id="ep-bulk-delete" ${selected.size?'':'disabled'}>删除选中</button><button class="btn small subtle" id="ep-bulk-cancel">退出批量</button></div>` : ''}
        <div class="table-wrap episodes-wrap"><table class="data episodes-table"><thead><tr><th class="num" style="width:58px">集</th><th>标题</th><th>状态</th><th>字幕</th><th class="num">时长</th><th class="num">字幕覆盖</th><th class="actions">操作</th></tr></thead><tbody>
          ${shown.length ? shown.map((e) => {
            const solo = c.total === 1 && e.title.trim() !== c.title.trim();
            const rowTitle = solo ? c.title : e.title;
            const rowSub = e.has_note ? '已生成讲义' : '';
            return `<tr class="${selected.has(e.idx) ? 'is-selected' : ''}">
            <td class="num">${e.idx}</td>
            <td><div class="title-main"><a href="/courses/${encodeURIComponent(courseId)}/episodes/${e.idx}" data-link title="${esc(rowTitle)}">${esc(rowTitle)}</a></div>${rowSub ? `<div class="title-sub">${esc(rowSub)}</div>` : ''}</td>
            <td>${statusBadge(e.status || 'pending')}</td>
            <td><span class="mini">${esc(e.subtitle_source || '—')}</span></td>
            <td class="num">${fmtMs(e.duration_ms)}</td>
            <td class="num">${e.coverage ? `${(e.coverage*100).toFixed(0)}%` : '—'}</td>
            <td class="actions">${bulk ? `<input class="ep-pick-check" type="checkbox" data-pick="${e.idx}" ${selected.has(e.idx) ? 'checked' : ''} aria-label="选择第 ${e.idx} 集">` : ''}${e.has_note?`<a class="btn small" href="/courses/${encodeURIComponent(courseId)}/episodes/${e.idx}" data-link>阅读</a>`:''}<button class="btn small subtle" data-rerun="${e.idx}">重跑</button><button class="btn small danger" data-del="${e.idx}">删除</button></td>
          </tr>`;
          }).join('') : `<tr><td colspan="7">${emptyState('没有匹配的分集', '换个筛选条件试试。')}</td></tr>`}
        </tbody></table></div>
        <div class="pager"><span class="pageinfo">第 ${pageNo}/${pages} 页</span><button class="btn small" id="ep-prev" ${pageNo<=1?'disabled':''}>上一页</button><button class="btn small" id="ep-next" ${pageNo>=pages?'disabled':''}>下一页</button></div>
      ` : `<div class="card"><div class="card-body">${(c.failed||[]).length ? `<div class="row between" style="margin-bottom:8px"><span class="mini">共 ${c.failed.length} 个失败项</span><button class="btn small" id="retry-all-failed">重试全部</button></div><div class="fail-list">${c.failed.map((f)=>`<div class="fail-item"><div class="fail-info"><div class="fail-title">P${f.idx} ${esc(f.title)}</div><div class="fail-meta"><b class="fail-code">${esc(f.code||f.stage||'失败')}</b>${f.msg?` · ${esc(f.msg)}`:''}</div></div><div class="fail-actions"><button class="btn small" data-retry="${f.idx}">重试</button><button class="btn small danger" data-delete-fail="${f.idx}">删除</button></div></div>`).join('')}</div>` : emptyState('没有失败项', '这个合集目前运行正常。')}</div></div>`}
    `;
    wire();
    if (keepSearch) {
      const input = page.querySelector('#ep-q');
      if (input) {
        input.focus({ preventScroll: true });
        if (caret != null) input.setSelectionRange(caret, caret);
      }
    }
  }

  function updateBulkBar() {
    const n = selected.size;
    const label = page.querySelector('#ep-selected');
    if (label) label.textContent = `已选 ${n}`;
    const rerun = page.querySelector('#ep-bulk-rerun');
    const del = page.querySelector('#ep-bulk-delete');
    if (rerun) rerun.disabled = !n;
    if (del) del.disabled = !n;
  }

  function wire() {
    page.querySelectorAll('[data-tab]').forEach((b) => b.onclick = () => {
      tab = b.dataset.tab;
      history.replaceState({}, '', `/courses/${encodeURIComponent(courseId)}${tab === 'failed' ? '?tab=failed' : ''}`);
      render();
      page.querySelector(`.tab[data-tab="${tab}"]`)?.focus({ preventScroll: true });
    });
    page.querySelector('#ep-q')?.addEventListener('input', (e) => {
      q = e.target.value;
      pageNo = 1;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(render, 220);
    });
    page.querySelectorAll('[data-filter]').forEach((b) => b.onclick = () => { filter = b.dataset.filter; pageNo = 1; render(); });
    page.querySelector('#ep-prev')?.addEventListener('click', () => { pageNo -= 1; render(); });
    page.querySelector('#ep-next')?.addEventListener('click', () => { pageNo += 1; render(); });
    page.querySelector('#ep-bulk')?.addEventListener('click', () => { bulk = true; selected.clear(); render(); });
    page.querySelector('#ep-bulk-cancel')?.addEventListener('click', () => { bulk = false; selected.clear(); render(); });
    page.querySelector('#ep-select-all')?.addEventListener('click', () => {
      page.querySelectorAll('[data-pick]').forEach((cb) => {
        cb.checked = true;
        selected.add(Number(cb.dataset.pick));
        cb.closest('tr')?.classList.add('is-selected');
      });
      updateBulkBar();
    });
    page.querySelectorAll('[data-pick]').forEach((cb) => cb.onchange = () => {
      const idx = Number(cb.dataset.pick);
      if (cb.checked) selected.add(idx); else selected.delete(idx);
      cb.closest('tr')?.classList.toggle('is-selected', cb.checked);
      updateBulkBar();
    });
    page.querySelector('#ep-bulk-rerun')?.addEventListener('click', async () => {
      const idxs = [...selected].sort((a, b) => a - b);
      if (!idxs.length) return;
      if (!await confirmDialog({
        title: `重跑选中的 ${idxs.length} 集？`,
        body: '<div class="mini">会忽略缓存重新采集、转写和生成，耗时与费用都会增加。</div>',
        confirmText: '重跑',
        danger: true,
      })) return;
      try {
        await api.post('/api/grab', savedConfig({ url: c().source_url, p: idxs.join(','), all_pages: false, force: true, from_stage: null }));
        toast(`已开始重跑 ${idxs.length} 集`);
        navigate('/runs');
      } catch (e) { toast(e.message, 'error'); }
    });
    page.querySelector('#ep-bulk-delete')?.addEventListener('click', async () => {
      const idxs = [...selected].sort((a, b) => a - b);
      if (!idxs.length) return;
      const scope = await openDeleteScope({
        title: `删除选中的 ${idxs.length} 集？`,
        intro: '默认只移除这些分集的记录；中间产物和导出笔记可选，删除会先进入回收站。',
        recordsHint: '单集状态、任务与产物索引',
        dataHint: '这些分集的字幕、转写、截图与 note.md',
        notesHint: 'notes/ 中对应的 Markdown 与 assets',
        onConfirm: async (chosen) => {
          for (const idx of idxs) {
            await api.delete(`/api/courses/${encodeURIComponent(courseId)}/episodes/${idx}`, chosen);
          }
          return true;
        },
      });
      if (!scope) return;
      toast(`已删除 ${idxs.length} 集`);
      selected.clear();
      try { data = await api.get(`/api/courses/${encodeURIComponent(courseId)}`); render(); }
      catch (e) { toast(e.message, 'error'); }
    });
    page.querySelector('#detail-export')?.addEventListener('click', () => window.open(`/api/export/docx?course_id=${encodeURIComponent(courseId)}`, '_blank'));
    page.querySelector('#detail-continue')?.addEventListener('click', async () => {
      try { await api.post('/api/grab', savedConfig({ url: c().source_url, all_pages: true, force: false, p: null, limit: null, from_stage: null })); toast('已开始继续处理'); navigate('/runs'); }
      catch (e) { toast(e.message, 'error'); }
    });
    page.querySelector('#detail-delete')?.addEventListener('click', async () => {
      const scope = await openDeleteScope({
        title: `删除合集「${c().title}」`,
        intro: '默认只移除数据库记录；中间产物和导出成品可选，删除会先进入回收站，可在设置 → 数据中恢复。',
        recordsHint: '课程、单集、任务与产物索引；不会动磁盘文件',
        dataHint: `data/courses/${courseId} 下的全部中间产物`,
        notesHint: 'notes/ 下该合集的 Markdown、assets 与目录',
        onConfirm: (chosen) => api.delete(`/api/courses/${encodeURIComponent(courseId)}`, chosen),
      });
      if (!scope) return;
      toast('已删除');
      if (scope.records) {
        navigate('/courses');
      } else {
        try { data = await api.get(`/api/courses/${encodeURIComponent(courseId)}`); render(); }
        catch (e) { toast(e.message, 'error'); }
      }
    });
    page.querySelectorAll('[data-del]').forEach((b) => b.onclick = () => {
      const ep = data.episodes.find((x) => String(x.idx) === b.dataset.del);
      if (ep) openEpisodeDelete(data.course, ep, async () => {
        try {
          data = await api.get(`/api/courses/${encodeURIComponent(courseId)}`);
          render();
        } catch (e) { toast(e.message, 'error'); }
      });
    });
    page.querySelectorAll('[data-rerun]').forEach((b) => b.onclick = async () => {
      const ep = data.episodes.find((x) => String(x.idx) === b.dataset.rerun);
      if (!ep) return;
      if (!await confirmDialog({
        title: `重跑第 ${ep.idx} 集？`,
        body: '<div class="mini">会忽略缓存重新采集、转写和生成，耗时与费用都会增加。</div>',
        confirmText: '重跑',
        danger: true,
      })) return;
      try { await api.post('/api/grab', savedConfig({ url: ep.page_url, all_pages: false, force: true, p: null, limit: null, from_stage: null })); toast('已开始重跑'); navigate('/runs'); }
      catch (e) { toast(e.message, 'error'); }
    });
    page.querySelectorAll('[data-delete-fail]').forEach((b) => b.onclick = async () => {
      const idx = Number(b.dataset.deleteFail);
      const scope = await openDeleteScope({
        title: `删除失败项 P${idx}？`,
        intro: '默认只移除该集记录；中间产物和导出成品可选，删除会先进入回收站，可在设置 → 数据中恢复。',
        recordsHint: '单集状态、任务与产物索引',
        dataHint: '该集的字幕、转写、截图与 note.md',
        notesHint: 'notes/ 中对应的 Markdown 与 assets',
        onConfirm: (chosen) => api.delete(`/api/courses/${encodeURIComponent(courseId)}/episodes/${idx}`, chosen),
      });
      if (!scope) return;
      toast('已删除');
      try {
        data = await api.get(`/api/courses/${encodeURIComponent(courseId)}`);
        render();
      } catch (e) { toast(e.message, 'error'); }
    });
    page.querySelectorAll('[data-retry]').forEach((b) => b.onclick = async () => {
      try { await api.post('/api/retry', { course_id: courseId, idxs: [Number(b.dataset.retry)], config: data.last_run?.config || null }); toast('已提交重试'); navigate('/runs'); }
      catch (e) { toast(e.message, 'error'); }
    });
    page.querySelector('#retry-all-failed')?.addEventListener('click', async () => {
      const failed = (c().failed || []).map((f) => Number(f.idx));
      if (!failed.length) return;
      if (!await confirmDialog({
        title: `重试全部 ${failed.length} 个失败项？`,
        body: '<div class="mini">会按上次任务的配置重试，不会重跑已成功的小节。</div>',
        confirmText: '重试全部',
      })) return;
      try {
        await api.post('/api/retry', { course_id: courseId, idxs: failed, config: data.last_run?.config || null });
        toast('已提交重试');
        navigate('/runs');
      } catch (e) { toast(e.message, 'error'); }
    });
  }
  const c = () => data.course;
  function savedConfig(overrides) {
    const base = { ...(data.last_run?.config || {}) };
    delete base.subtitle_file;
    delete base.url;
    return { ...base, ...overrides };
  }
  render();
  return {
    title: data.course.title,
    crumb: [{ label: '课程库', href: '/courses' }],
    unmount: () => { if (searchTimer) clearTimeout(searchTimer); searchTimer = null; },
  };
}
