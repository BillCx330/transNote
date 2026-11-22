import { api } from '../api.js?v=20261121-rc23';
import { esc, fmtWhen, fmtMs, toast, confirmDialog } from '../ui.js?v=20261121-rc23';
import { navigate } from '../router.js?v=20261121-rc23';

const DROP_TAGS = 'script,iframe,object,embed,link,meta,form,base,style,noscript';

function sanitizeHtml(html) {
  const t = document.createElement('template');
  t.innerHTML = html;
  t.content.querySelectorAll(DROP_TAGS).forEach((n) => n.remove());
  t.content.querySelectorAll('*').forEach((n) => {
    [...n.attributes].forEach((a) => {
      const name = a.name.toLowerCase();
      if (name.startsWith('on')) n.removeAttribute(a.name);
      else if ((name === 'href' || name === 'src' || name === 'xlink:href') && /^\s*(javascript|data:text\/html)/i.test(a.value)) n.removeAttribute(a.name);
    });
  });
  return t.innerHTML;
}

function protectMath(md) {
  const store = [];
  const re = /\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|(?<!\\)\$(?!\$)[^$\n]+?(?<!\\)\$/g;
  const text = String(md ?? '').replace(re, (m) => {
    const i = store.length;
    store.push(m);
    return `@@TRANSNOTE_MATH_${i}@@`;
  });
  return { text, restore: (html) => html.replace(/@@TRANSNOTE_MATH_(\d+)@@/g, (_, i) => store[+i] ?? '') };
}

function splitFrontmatter(md) {
  const m = md.match(/^---\r?\n([\s\S]*?)\r?\n---\r?\n?/);
  if (!m) return { fm: {}, body: md };
  const fm = {};
  m[1].split(/\r?\n/).forEach((line) => {
    const i = line.indexOf(':');
    if (i > 0) fm[line.slice(0, i).trim()] = line.slice(i + 1).trim().replace(/^"|"$/g, '');
  });
  return { fm, body: md.slice(m[0].length) };
}

const HEADING_EMOJI = /[\u{1F000}-\u{1FAFF}\u{2600}-\u{27BF}\u{FE0F}\u{200D}]+/gu;

function stripHeadingEmoji(root) {
  root.querySelectorAll('h1, h2, h3, h4, h5, h6').forEach((h) => {
    const walker = document.createTreeWalker(h, NodeFilter.SHOW_TEXT);
    let node = walker.nextNode();
    while (node) {
      const next = node.nodeValue.replace(HEADING_EMOJI, '').replace(/[ \t]{2,}/g, ' ');
      if (next !== node.nodeValue) node.nodeValue = next;
      node = walker.nextNode();
    }
  });
}

function addHeadingIds(html) {
  const t = document.createElement('template');
  t.innerHTML = html;
  const toc = [];
  t.content.querySelectorAll('h2, h3').forEach((h, i) => {
    const id = `sec-${i + 1}`;
    h.id = id;
    toc.push({ id, level: h.tagName === 'H2' ? 2 : 3, text: h.textContent.replace(HEADING_EMOJI, '').replace(/\s+/g, ' ').trim() });
  });
  return { html: t.innerHTML, toc };
}

export default async function reader({ params }) {
  const courseId = params.id;
  const idx = Number(params.idx);
  const page = document.getElementById('page');
  const detail = await api.get(`/api/courses/${encodeURIComponent(courseId)}`);
  if (!page.isConnected) return null;
  const course = detail.course;
  const ep = detail.episodes.find((x) => x.idx === idx);
  const eps = detail.episodes;
  const pos = eps.findIndex((x) => x.idx === idx);
  let raw;
  try {
    raw = await api.text(`/api/note?course_id=${encodeURIComponent(courseId)}&idx=${idx}`);
  } catch (e) {
    if (!page.isConnected) return null;
    if (e.status && e.status !== 404) {
      page.innerHTML = `<div class="page-head"><div><h1>页面加载失败</h1><div class="sub">${esc(course.title)} · P${idx}</div></div></div>
        <div class="error-banner">${esc(e.message || '读取笔记失败')}</div>`;
      return { title: course.title, crumb: [{ label: '课程库', href: '/courses' }] };
    }
    const title = ep?.title || `P${idx}`;
    page.innerHTML = `<div class="page-head"><div><h1>${esc(title)}</h1><div class="sub">${esc(course.title)} · 这一集还没有生成笔记。</div></div></div>
      <div class="empty-state"><div class="empty-icon">·</div><h3>还没有笔记</h3><p>这集可能仍在处理、已停止，或只保留了中间产物。回到合集可以查看状态、继续处理或重跑。</p>
      <div class="row"><a class="btn primary" href="/courses/${encodeURIComponent(courseId)}?tab=episodes" data-link>返回合集</a><a class="btn" href="/runs" data-link>查看任务</a></div></div>`;
    return { title, crumb: [{ label: '课程库', href: '/courses' }, { label: course.title, href: `/courses/${encodeURIComponent(courseId)}` }] };
  }
  if (!page.isConnected) return null;
  const { fm, body } = splitFrontmatter(raw);
  let html = '';
  if (window.marked) {
    const p = protectMath(body);
    html = sanitizeHtml(p.restore(marked.parse(p.text)));
  } else {
    html = `<pre>${esc(body)}</pre>`;
  }
  const withIds = addHeadingIds(html);
  const typeMap = { programming: '编程', math: '数学', language: '语言', tool: '工具', general: '通识', other: '信息型' };
  const solo = eps.length === 1 && ep?.title && ep.title.trim() !== course.title.trim();
  const displayTitle = solo ? course.title : (ep?.title || fm.title || `P${idx}`);

  page.innerHTML = `
    <div class="reader-topbar">
      <a class="btn small subtle" href="/courses/${encodeURIComponent(courseId)}" data-link>← 返回合集</a>
      <div class="title"><b>${esc(displayTitle)}</b><span>${esc(course.up_name || '')} · P${idx}${fm.duration ? ` · ${esc(fm.duration)}` : ''}</span></div>
      <div class="reader-search"><span class="mini">⌕</span><input id="note-search" placeholder="在笔记中查找" aria-label="在笔记中查找"></div>
      <button class="btn small subtle" id="font-dec" title="减小字号" aria-label="减小字号">A−</button>
      <button class="btn small subtle" id="font-inc" title="增大字号" aria-label="增大字号">A+</button>
      <a class="btn small" href="/api/note?course_id=${encodeURIComponent(courseId)}&idx=${idx}&download=1" download="p${String(idx).padStart(3, '0')}.md">下载 .md</a>
      <button class="btn small" id="reader-docx">整课 docx</button>
      <button class="btn small subtle" id="reader-rerun">重跑此集</button>
      <button class="btn small danger" id="reader-delete">删除笔记</button>
    </div>
    ${Number(fm.fabrication_issues || 0) > 0 ? `<div class="error-banner" style="margin-bottom:16px"><b>审校仍有 ${esc(fm.fabrication_issues)} 条编造风险</b> · 建议对照原视频核对关键数字、API 和行为描述。</div>` : ''}
    <div class="reader-layout">
      <aside class="reader-toc" aria-label="目录">
        <div class="toc-title">目录</div>
        ${withIds.toc.map((t) => `<a class="toc-link ${t.level === 3 ? 'l3' : ''}" href="#${t.id}" data-toc="${t.id}">${esc(t.text)}</a>`).join('') || '<div class="mini">没有小节</div>'}
      </aside>
      <article class="note-paper" id="note-paper">${withIds.html}</article>
      <aside class="reader-meta">
        <div class="meta-card"><h4>本集信息</h4>
          <div class="meta-row"><span>类型</span><b>${esc(typeMap[fm.content_type] || fm.content_type || '—')}</b></div>
          <div class="meta-row"><span>字幕来源</span><b>${esc(fm.subtitle_source || ep?.subtitle_source || '—')}</b></div>
          <div class="meta-row"><span>语音覆盖</span><b>${fm.coverage ? `${(parseFloat(fm.coverage) * 100).toFixed(0)}%` : '—'}</b></div>
          <div class="meta-row"><span>时长</span><b>${esc(fm.duration || '—')}</b></div>
          <div class="meta-row"><span>模型</span><b>${esc(fm.summary_model || '—')}</b></div>
          ${Number(fm.quality_score || 0) ? `<div class="meta-row"><span>自评</span><b>${esc(fm.quality_score)} 分 / ${esc(fm.review_rounds || 0)} 轮</b></div>` : ''}
          ${Number(fm.fabrication_issues || 0) > 0 ? `<div class="meta-row"><span>编造风险</span><b><span class="badge danger">${esc(fm.fabrication_issues)} 条</span></b></div>` : ''}
          <div class="meta-row"><span>生成于</span><b>${esc((fm.generated_at || '').slice(0, 16).replace('T', ' '))}</b></div>
        </div>
        <div class="meta-card"><h4>阅读</h4>
          <div class="reader-actions">
            <button class="btn small" id="reader-immersive">沉浸阅读</button>
          </div>
        </div>
        <div class="meta-card"><h4>导航</h4>
          <div class="reader-actions">
            <button class="btn small" id="reader-prev" ${pos <= 0 ? 'disabled' : ''}>← 上一集</button>
            <button class="btn small" id="reader-next" ${pos < 0 || pos >= eps.length - 1 ? 'disabled' : ''}>下一集 →</button>
            <a class="btn small" href="${esc(ep?.page_url || course.source_url)}" target="_blank" rel="noreferrer">打开原视频</a>
          </div>
        </div>
      </aside>
    </div>`;

  const paper = page.querySelector('#note-paper');
  stripHeadingEmoji(paper);
  if (window.renderMathInElement) {
    try {
      renderMathInElement(paper, {
        delimiters: [
          { left: '$$', right: '$$', display: true },
          { left: '\\[', right: '\\]', display: true },
          { left: '$', right: '$', display: false },
          { left: '\\(', right: '\\)', display: false },
        ],
        throwOnError: false,
      });
    } catch { /* ignore */ }
  }
  paper.querySelectorAll('img').forEach((img) => {
    const src = img.getAttribute('src') || '';
    if (src.startsWith('frames/')) {
      img.src = `/api/frame?course_id=${encodeURIComponent(courseId)}&idx=${idx}&name=${encodeURIComponent(src.slice(7))}`;
    }
  });
  if (pos >= 0) {
    page.querySelector('#reader-prev')?.addEventListener('click', () => { if (pos > 0) navigate(`/courses/${encodeURIComponent(courseId)}/episodes/${eps[pos - 1].idx}`); });
    page.querySelector('#reader-next')?.addEventListener('click', () => { if (pos < eps.length - 1) navigate(`/courses/${encodeURIComponent(courseId)}/episodes/${eps[pos + 1].idx}`); });
  }
  page.querySelector('#reader-docx')?.addEventListener('click', () => window.open(`/api/export/docx?course_id=${encodeURIComponent(courseId)}`, '_blank'));
  page.querySelector('#reader-rerun')?.addEventListener('click', async () => {
    if (!await confirmDialog({ title: '重跑这一集？', body: '<div class="mini">会忽略缓存，重新采集/转写/生成，耗时和费用都会增加。</div>', confirmText: '重跑', danger: true })) return;
    try { await api.post('/api/grab', { url: ep?.page_url || course.source_url, all_pages: false, force: true, quality: 'balanced', course_profile: 'auto' }); toast('已开始重跑'); navigate('/runs'); }
    catch (e) { toast(e.message, 'error'); }
  });
  page.querySelector('#reader-delete')?.addEventListener('click', async () => {
    if (!await confirmDialog({ title: '删除这份笔记？', body: '<div class="mini">只删除 notes/ 中的成品文件，保留转写和中间产物。</div>', confirmText: '删除笔记', danger: true })) return;
    try {
      await api.delete(`/api/courses/${encodeURIComponent(courseId)}/episodes/${idx}`, { records: false, data: false, notes: true });
      toast('已删除笔记'); navigate(`/courses/${encodeURIComponent(courseId)}`);
    } catch (e) { toast(e.message, 'error'); }
  });
  let size = 16;
  page.querySelector('#font-inc')?.addEventListener('click', () => { size = Math.min(22, size + 1); paper.style.fontSize = `${size}px`; });
  page.querySelector('#font-dec')?.addEventListener('click', () => { size = Math.max(13, size - 1); paper.style.fontSize = `${size}px`; });

  const immersiveBtn = page.querySelector('#reader-immersive');
  const setImmersive = (on) => {
    document.body.classList.toggle('reader-immersive', on);
    if (immersiveBtn) immersiveBtn.textContent = on ? '退出沉浸' : '沉浸阅读';
  };
  immersiveBtn?.addEventListener('click', () => setImmersive(!document.body.classList.contains('reader-immersive')));
  const onKey = (e) => {
    if (e.key !== 'Escape' || document.querySelector('.modal-backdrop')) return;
    if (document.body.classList.contains('reader-immersive')) setImmersive(false);
  };
  document.addEventListener('keydown', onKey);

  const headings = [...paper.querySelectorAll('h2,h3')];
  const tocLinks = [...page.querySelectorAll('.toc-link')];
  let spyTick = false;
  const syncToc = () => {
    spyTick = false;
    if (!headings.length) return;
    const header = document.querySelector('.app-header');
    const offset = (header && getComputedStyle(header).display !== 'none' ? header.getBoundingClientRect().height : 0) + 28;
    let current = headings[0].id;
    for (const h of headings) {
      if (h.getBoundingClientRect().top <= offset) current = h.id;
      else break;
    }
    tocLinks.forEach((a) => a.classList.toggle('active', a.dataset.toc === current));
  };
  const onScroll = () => {
    if (spyTick) return;
    spyTick = true;
    requestAnimationFrame(syncToc);
  };
  window.addEventListener('scroll', onScroll, { passive: true });
  window.addEventListener('resize', onScroll, { passive: true });
  syncToc();
  const smooth = matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth';
  page.querySelectorAll('[data-toc]').forEach((a) => a.addEventListener('click', (e) => {
    e.preventDefault();
    const target = page.querySelector(`#${a.dataset.toc}`);
    target?.scrollIntoView({ behavior: smooth, block: 'start' });
    tocLinks.forEach((x) => x.classList.toggle('active', x === a));
  }));
  const search = page.querySelector('#note-search');
  search?.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    const needle = search.value.trim();
    if (!needle) return;
    const found = [...paper.querySelectorAll('h2,h3,p,li')].find((n) => n.textContent.includes(needle));
    if (found) found.scrollIntoView({ behavior: smooth, block: 'center' });
    else toast('没有找到', 'error');
  });
  return {
    title: displayTitle,
    crumb: [{ label: '课程库', href: '/courses' }, { label: course.title, href: `/courses/${courseId}` }],
    unmount: () => {
      window.removeEventListener('scroll', onScroll);
      window.removeEventListener('resize', onScroll);
      document.removeEventListener('keydown', onKey);
      setImmersive(false);
    },
  };
}
