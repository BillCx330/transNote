import { api, qs } from '../api.js?v=20261121-rc3';
import { esc, fmtWhen, fmtMs, statusBadge, toast, confirmDialog, emptyState, thumb, dismissModal, bindModal } from '../ui.js?v=20261121-rc3';
import { navigate } from '../router.js?v=20261121-rc3';

function deleteEpisodeDialog(course, ep) {
  return `<div class="modal" role="dialog" aria-modal="true">
    <div class="modal-head"><h3>删除 P${ep.idx}「${esc(ep.title)}」</h3><button class="modal-close" data-act="close" aria-label="关闭">×</button></div>
    <div class="modal-body">
      <div class="mini">默认只移除这条分集记录；中间产物和导出笔记可选。</div>
      <label class="check-row"><input type="checkbox" id="ep-records" checked><span class="text"><b>移除数据库记录</b><span>任务、产物索引与单集状态</span></span></label>
      <label class="check-row"><input type="checkbox" id="ep-data"><span class="text"><b>删除中间产物</b><span>该集的字幕、转写、截图、note.md</span></span></label>
      <label class="check-row"><input type="checkbox" id="ep-notes"><span class="text"><b>删除导出笔记</b><span>notes/ 中对应的 Markdown 与 assets</span></span></label>
      <div id="ep-error" class="error-banner hidden"></div>
    </div>
    <div class="modal-foot"><button class="btn" data-act="close">取消</button><button class="btn danger" data-act="ok">删除</button></div>
  </div>`;
}

async function openEpisodeDelete(course, ep, onDone) {
  const root = document.getElementById('modal-root');
  const wrap = document.createElement('div');
  wrap.className = 'modal-backdrop';
  wrap.innerHTML = deleteEpisodeDialog(course, ep);
  root.appendChild(wrap);
  const close = () => { unbind(); dismissModal(wrap); };
  let unbind = () => {};
  unbind = bindModal(wrap, close);
  wrap.querySelectorAll('[data-act="close"]').forEach((b) => { b.onclick = close; });
  wrap.querySelector('[data-act="ok"]').onclick = async () => {
    const records = wrap.querySelector('#ep-records').checked;
    const data = wrap.querySelector('#ep-data').checked;
    const notes = wrap.querySelector('#ep-notes').checked;
    const err = wrap.querySelector('#ep-error');
    if (!records && !data && !notes) {
      err.textContent = '至少选择一项删除范围'; err.classList.remove('hidden'); return;
    }
    const btn = wrap.querySelector('[data-act="ok"]');
    btn.disabled = true;
    try {
      await api.delete(`/api/courses/${encodeURIComponent(course.course_id)}/episodes/${ep.idx}`, { records, data, notes });
      close(); toast('已删除'); onDone?.();
    } catch (e) {
      err.textContent = e.message; err.classList.remove('hidden'); btn.disabled = false;
    }
  };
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
          <div class="actions"><button class="btn primary" id="detail-continue">继续处理</button><button class="btn" id="detail-export">导出 docx</button><a class="btn" href="${esc(c.source_url)}" target="_blank" rel="noreferrer">原视频</a><button class="btn danger" id="detail-delete">移除记录</button></div>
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
          <span class="mini">${eps.length} 集</span>
        </div>
        <div class="table-wrap episodes-wrap"><table class="data episodes-table"><thead><tr><th class="num" style="width:58px">集</th><th>标题</th><th>状态</th><th>字幕</th><th class="num">时长</th><th class="num">覆盖率</th><th class="actions">操作</th></tr></thead><tbody>
          ${shown.length ? shown.map((e) => {
            const solo = c.total === 1 && e.title.trim() !== c.title.trim();
            const rowTitle = solo ? c.title : e.title;
            const rowSub = e.has_note ? '已生成讲义' : '';
            return `<tr>
            <td class="num">${e.idx}</td>
            <td><div class="title-main"><a href="/courses/${encodeURIComponent(courseId)}/episodes/${e.idx}" data-link title="${esc(rowTitle)}">${esc(rowTitle)}</a></div>${rowSub ? `<div class="title-sub">${esc(rowSub)}</div>` : ''}</td>
            <td>${statusBadge(e.status === 'done' ? 'done' : e.status === 'failed' ? 'failed' : e.status === 'pending' ? 'pending' : 'active')}</td>
            <td><span class="mini">${esc(e.subtitle_source || '—')}</span></td>
            <td class="num">${fmtMs(e.duration_ms)}</td>
            <td class="num">${e.coverage ? `${(e.coverage*100).toFixed(0)}%` : '—'}</td>
            <td class="actions">${e.has_note?`<a class="btn small" href="/courses/${encodeURIComponent(courseId)}/episodes/${e.idx}" data-link>阅读</a>`:''}<button class="btn small subtle" data-rerun="${e.idx}">重跑</button><button class="btn small danger" data-del="${e.idx}">删除</button></td>
          </tr>`;
          }).join('') : `<tr><td colspan="7">${emptyState('没有匹配的分集', '换个筛选条件试试。')}</td></tr>`}
        </tbody></table></div>
        <div class="pager"><span class="pageinfo">第 ${pageNo}/${pages} 页</span><button class="btn small" id="ep-prev" ${pageNo<=1?'disabled':''}>上一页</button><button class="btn small" id="ep-next" ${pageNo>=pages?'disabled':''}>下一页</button></div>
      ` : `<div class="card"><div class="card-body">${(c.failed||[]).length ? `<div class="fail-list">${c.failed.map((f)=>`<div class="fail-item"><div class="fail-info"><div class="fail-title">P${f.idx} ${esc(f.title)}</div><div class="fail-meta"><b class="fail-code">${esc(f.code||f.stage||'失败')}</b>${f.msg?` · ${esc(f.msg)}`:''}</div></div><div class="fail-actions"><button class="btn small" data-retry="${f.idx}">重试</button><button class="btn small danger" data-delete-fail="${f.idx}">删除</button></div></div>`).join('')}</div>` : emptyState('没有失败项', '这个合集目前运行正常。')}</div></div>`}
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
    page.querySelector('#detail-export')?.addEventListener('click', () => window.open(`/api/export/docx?course_id=${encodeURIComponent(courseId)}`, '_blank'));
    page.querySelector('#detail-continue')?.addEventListener('click', async () => {
      try { await api.post('/api/grab', { url: c().source_url, all_pages: true, quality: 'balanced', course_profile: 'auto' }); toast('已开始继续处理'); navigate('/runs'); }
      catch (e) { toast(e.message, 'error'); }
    });
    page.querySelector('#detail-delete')?.addEventListener('click', async () => {
      if (await confirmDialog({ title: '删除合集记录？', body: '<div class="mini">只删除数据库记录，data/ 与 notes/ 文件会保留。也可以在课程库中勾选“删除产物/成品”。</div>', confirmText: '删除记录', danger: true })) {
        try { await api.delete(`/api/courses/${encodeURIComponent(courseId)}`, { records: true }); toast('已删除'); navigate('/courses'); }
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
      try { await api.post('/api/grab', { url: ep.page_url, all_pages: false, force: true, quality: 'balanced', course_profile: 'auto' }); toast('已开始重跑'); navigate('/runs'); }
      catch (e) { toast(e.message, 'error'); }
    });
    page.querySelectorAll('[data-delete-fail]').forEach((b) => b.onclick = async () => {
      const idx = Number(b.dataset.deleteFail);
      if (!await confirmDialog({
        title: `删除失败项 P${idx}？`,
        body: '<div class="mini">只移除该集的数据库记录，data/ 中间产物与 notes/ 成品会保留。再次运行链接时可以重新创建。</div>',
        confirmText: '删除记录',
        danger: true,
      })) return;
      b.disabled = true;
      try {
        await api.delete(`/api/courses/${encodeURIComponent(courseId)}/episodes/${idx}`, { records: true });
        data = await api.get(`/api/courses/${encodeURIComponent(courseId)}`);
        toast('已删除失败记录');
        render();
      } catch (e) {
        toast(e.message, 'error');
        b.disabled = false;
      }
    });
    page.querySelectorAll('[data-retry]').forEach((b) => b.onclick = async () => {
      try { await api.post('/api/retry', { course_id: courseId, idxs: [Number(b.dataset.retry)] }); toast('已提交重试'); navigate('/runs'); }
      catch (e) { toast(e.message, 'error'); }
    });
  }
  const c = () => data.course;
  render();
  return { title: data.course.title, crumb: [{ label: '课程库', href: '/courses' }] };
}
