import { api, qs } from '../api.js?v=20261203-concurrency4';
import { esc, fmtWhen, statusBadge, toast, emptyState, thumb, openDeleteScope, enhanceSelects } from '../ui.js?v=20261203-concurrency4';

const state = { q: '', status: 'all', sort: 'recent', page: 1, limit: 20, selected: new Set() };

function courseRow(c) {
  const checked = state.selected.has(c.course_id) ? 'checked' : '';
  return `<tr data-id="${esc(c.course_id)}">
    <td><input type="checkbox" data-select="${esc(c.course_id)}" ${checked} aria-label="选择课程"></td>
    <td><div class="course-title-wrap">
      ${thumb(c.title, c.cover_url, 'cover')}
      <div class="info"><a class="name" href="/courses/${encodeURIComponent(c.course_id)}" data-link title="${esc(c.title)}">${esc(c.title)}</a><div class="meta">${esc(c.up_name || '')} · ${esc(c.course_id)}</div></div>
    </div></td>
    <td class="cell-progress"><div class="top"><span>${Number(c.percent || 0).toFixed(1)}%</span><span>${c.done}/${c.total} 集 · ${c.notes || 0} 篇</span></div><div class="progress"><i style="width:${Math.min(100, Math.max(0, Number(c.percent || 0)))}%"></i></div></td>
    <td class="status-col">${c.failed_count ? `<span class="badge danger">${c.failed_count} 失败</span>` : statusBadge(c.state)}</td>
    <td class="num">${fmtWhen(c.updated_at)}</td>
    <td class="actions">
      <a class="btn small" href="/courses/${encodeURIComponent(c.course_id)}" data-link>查看</a>
      <button class="btn small danger" data-act="delete" data-id="${esc(c.course_id)}">删除</button>
    </td>
  </tr>`;
}

async function openDelete(course, onDone) {
  const scope = await openDeleteScope({
    title: `删除「${course.title}」`,
    intro: '删除范围默认只移除记录；中间产物和导出成品可选，删除会先进入回收站，可在设置 → 数据中恢复。',
    recordsHint: '课程、单集、任务与产物索引；不会动磁盘文件',
    dataHint: `data/courses/${course.course_id} 下的字幕、转写、截图与笔记`,
    notesHint: 'notes/ 下的 Markdown、assets 与目录；删除会先进入回收站，可在设置 → 数据中恢复',
    onConfirm: (chosen) => api.delete(`/api/courses/${encodeURIComponent(course.course_id)}`, chosen),
  });
  if (scope) {
    toast('已删除');
    onDone?.();
  }
}

export default async function courses() {
  const page = document.getElementById('page');
  // The state object lives at module scope so filters survive a refresh; the
  // selection must not survive a route change, or stale invisible ids get acted on.
  state.selected.clear();
  let searchTimer = null;
  let loadSeq = 0;
  await load({ initial: true });
  async function load(opts = {}) {
    const initial = opts.initial === true;
    clearTimeout(searchTimer);
    const seq = ++loadSeq;
    let data;
    try {
      data = await api.get('/api/courses' + qs({ q: state.q, status: state.status, sort: state.sort, page: state.page, limit: state.limit }));
    } catch (e) {
      if (initial) throw e;
      if (seq === loadSeq && page.isConnected) toast(e.message, 'error');
      return;
    }
    if (seq !== loadSeq) return;
    render(data);
  }
  function render(data) {
    const allChecked = data.items.length > 0 && data.items.every((c) => state.selected.has(c.course_id));
    const focused = document.activeElement;
    const keepSearch = focused?.id === 'course-q';
    const caret = keepSearch ? focused.selectionStart : null;
    page.innerHTML = `
      <div class="page-head"><div><h1>课程库</h1><div class="sub">所有处理过的合集与成品笔记。</div></div></div>
      <div class="toolbar">
        <div class="search-wrap search"><input class="input" id="course-q" placeholder="搜索标题、UP 或 BV 号" value="${esc(state.q)}" aria-label="搜索课程"><span class="search-ico">⌕</span></div>
        <div class="row wrap" id="course-filters">
          ${[['all','全部'],['active','部分完成'],['done','已完成'],['failed','有失败'],['pending','未开始']].map(([k,l]) => `<button class="chip ${state.status===k?'active':''}" data-status="${k}" aria-pressed="${state.status===k}">${l}</button>`).join('')}
        </div>
        <select class="select" id="course-sort" aria-label="排序">
          <option value="recent" ${state.sort==='recent'?'selected':''}>最近处理</option>
          <option value="progress" ${state.sort==='progress'?'selected':''}>进度</option>
          <option value="title" ${state.sort==='title'?'selected':''}>标题</option>
        </select>
        <button class="btn icon subtle" id="course-refresh" title="刷新" aria-label="刷新课程列表">↻</button>
      </div>
      <div id="bulkbar"></div>
      <div class="table-wrap courses-wrap"><table class="data courses-table">
        <thead><tr>
          <th style="width:34px"><input type="checkbox" id="check-all" ${allChecked?'checked':''} aria-label="全选"></th>
          <th>合集</th><th>进度</th><th class="status-col">状态</th><th class="num">最近处理</th><th class="actions">操作</th>
        </tr></thead>
        <tbody>${data.items.length ? data.items.map(courseRow).join('') : `<tr><td colspan="6">${emptyState('没有匹配的课程', state.q ? '换个关键词试试。' : '先新建一个任务。', '<a class="btn primary" href="/new" data-link>新建任务</a>')}</td></tr>`}</tbody>
      </table></div>
      <div class="pager"><span class="pageinfo">共 ${data.total} 条 · 第 ${data.page}/${data.total_pages} 页</span>
        <button class="btn small" id="prev-page" ${data.page<=1?'disabled':''}>上一页</button>
        <button class="btn small" id="next-page" ${data.page>=data.total_pages?'disabled':''}>下一页</button>
      </div>`;
    wire(data);
    enhanceSelects(page);
    if (keepSearch) {
      const input = page.querySelector('#course-q');
      if (input) {
        input.focus({ preventScroll: true });
        if (caret != null) input.setSelectionRange(caret, caret);
      }
    }
  }
  function updateBulk() {
    const n = state.selected.size;
    const bar = page.querySelector('#bulkbar');
    bar.innerHTML = n ? `<div class="bulkbar"><b>${n}</b> 门课程已选择<span class="spacer"></span><button class="btn small" id="bulk-clear">取消选择</button><button class="btn small danger" id="bulk-delete">删除</button></div>` : '';
    bar.querySelector('#bulk-clear')?.addEventListener('click', () => { state.selected.clear(); load(); });
    bar.querySelector('#bulk-delete')?.addEventListener('click', async () => {
      const ids = [...state.selected];
      if (!ids.length) return;
      const scope = await openDeleteScope({
        title: `删除选中的 ${ids.length} 门课程？`,
        intro: '默认只移除数据库记录；中间产物和导出成品可选，删除会先进入回收站，可在设置 → 数据中恢复。',
        recordsHint: '课程、单集、任务与产物索引；不会动磁盘文件',
        dataHint: 'data/courses 下这些课程的字幕、转写、截图与笔记',
        notesHint: 'notes/ 下这些课程的 Markdown、assets 与目录',
        onConfirm: async (chosen) => {
          for (const id of ids) {
            await api.delete(`/api/courses/${encodeURIComponent(id)}`, chosen);
          }
          return true;
        },
      });
      if (!scope) return;
      state.selected.clear();
      toast('已删除');
      await load();
    });
  }
  function wire(data) {
    updateBulk();
    const q = page.querySelector('#course-q');
    q?.addEventListener('input', () => {
      state.q = q.value.trim();
      state.page = 1;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(load, 260);
    });
    page.querySelectorAll('[data-status]').forEach((b) => b.addEventListener('click', () => { state.status = b.dataset.status; state.page = 1; load(); }));
    page.querySelector('#course-sort')?.addEventListener('change', (e) => { state.sort = e.target.value; state.page = 1; load(); });
    page.querySelector('#course-refresh')?.addEventListener('click', load);
    page.querySelector('#prev-page')?.addEventListener('click', () => { state.page -= 1; load(); });
    page.querySelector('#next-page')?.addEventListener('click', () => { state.page += 1; load(); });
    page.querySelector('#check-all')?.addEventListener('change', (e) => {
      data.items.forEach((c) => e.target.checked ? state.selected.add(c.course_id) : state.selected.delete(c.course_id));
      load();
    });
    page.querySelectorAll('[data-select]').forEach((cb) => cb.addEventListener('change', () => {
      if (cb.checked) state.selected.add(cb.dataset.select); else state.selected.delete(cb.dataset.select);
      updateBulk();
    }));
    page.querySelectorAll('[data-act="delete"]').forEach((b) => b.addEventListener('click', () => {
      const c = data.items.find((x) => x.course_id === b.dataset.id);
      if (c) openDelete(c, load);
    }));
  }
  return {
    title: '课程库',
    crumb: [],
    unmount: () => { state.selected.clear(); },
  };
}
