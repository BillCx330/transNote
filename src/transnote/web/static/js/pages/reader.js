import { api } from '../api.js?v=20261203-concurrency3';
import { esc, safeHref, fmtWhen, fmtMs, toast, confirmDialog } from '../ui.js?v=20261203-concurrency3';
import { navigate } from '../router.js?v=20261203-concurrency3';
import DOMPurify from '../../vendor/purify.es.js?v=20261203-concurrency3';

// Notes are authored by an LLM from Bilibili titles/subtitles, so the body is
// untrusted. DOMPurify is the primary filter; the config below narrows it to
// plain HTML (no SVG/MathML/forms/media) and a conservative data: policy.
const SAFE_DATA_IMAGE = /^data:image\/(?:png|jpe?g|gif|webp|avif|bmp);base64,/i;
const PURIFY_CONFIG = {
  USE_PROFILES: { html: true },
  FORBID_TAGS: [
    'style', 'form', 'input', 'button', 'textarea', 'select', 'option',
    'audio', 'video', 'source', 'track', 'canvas', 'iframe', 'object',
    'embed', 'link', 'meta', 'base', 'template', 'svg', 'math',
    'frame', 'frameset', 'applet', 'marquee', 'noscript',
  ],
  FORBID_ATTR: [
    'style', 'srcset', 'formaction', 'action', 'form', 'ping', 'srcdoc',
    'background', 'dynsrc', 'lowsrc', 'xmlns', 'xmlns:xlink',
  ],
  ALLOW_DATA_ATTR: false,
};

let purifyHooksInstalled = false;
function installPurifyHooks() {
  if (purifyHooksInstalled) return;
  DOMPurify.addHook('uponSanitizeAttribute', (_node, data) => {
    const name = String(data.attrName || '').toLowerCase();
    if (!['href', 'src', 'poster', 'data'].includes(name)) return;
    const compact = String(data.attrValue || '').replace(/[\u0000-\u0020]+/g, '').toLowerCase();
    if (compact.startsWith('data:') && !SAFE_DATA_IMAGE.test(compact)) {
      data.keepAttr = false;
    }
  });
  purifyHooksInstalled = true;
}

function sanitizeHtml(html) {
  installPurifyHooks();
  const clean = DOMPurify.sanitize(String(html ?? ''), {
    ...PURIFY_CONFIG,
    RETURN_DOM_FRAGMENT: true,
  });
  if (clean instanceof DocumentFragment) return clean;
  // Defensive fallback: if a future DOMPurify build ignores RETURN_DOM_FRAGMENT,
  // parse the already-sanitized string rather than returning it as HTML.
  const t = document.createElement('template');
  t.innerHTML = String(clean);
  return t.content;
}

function auditHtml(audit, fm) {
  const fab = audit?.fabrication || [];
  const count = Number(audit?.fabrication_count ?? fm.fabrication_issues ?? 0);
  const strictTypes = ['事实错误', '编造', '归属'];
  const others = (audit?.issues || []).filter((x) => !strictTypes.includes(x.type));
  const hard = audit?.hard_warnings || [];
  const blocks = [];
  if (audit?.factcheck_error) {
    blocks.push(`<div class="audit-box warn">
      <div class="audit-head"><b>事实核查未完成</b><span class="mini">${esc(audit.factcheck_error)}</span></div>
      <div class="mini">这份笔记仍然可用，但事实/归属风险没有被系统核对。</div>
    </div>`);
  }
  if (hard.length) {
    blocks.push(`<details class="audit-box warn"><summary>结构自检 ${esc(hard.length)} 条</summary>
      <ul class="audit-list">${hard.map((x) => `<li>${esc(x)}</li>`).join('')}</ul>
    </details>`);
  }
  if (count > 0) {
    const items = fab.map((x) => `<li><span class="badge danger">${esc(x.type || '编造')}</span> ${esc(x.detail || '')}</li>`).join('');
    blocks.push(`<div class="audit-box danger">
      <div class="audit-head"><b>审校指出 ${esc(count)} 条事实 / 归属风险</b><span class="mini">建议对照原视频核对关键数字、API 和行为描述</span></div>
      ${items ? `<details class="audit-details" open><summary>查看具体位置</summary><ol class="audit-list">${items}</ol></details>` : `<div class="mini">这份旧笔记只记录了数量；重新生成后可查看具体问题位置。</div>`}
    </div>`);
  }
  if (others.length) {
    blocks.push(`<details class="audit-box neutral"><summary>审校还留有 ${others.length} 条提示</summary>
      <ol class="audit-list">${others.map((x) => `<li><span class="badge">${esc(x.type || '问题')}</span> ${esc(x.detail || '')}</li>`).join('')}</ol>
    </details>`);
  }
  return blocks.join('');
}

function protectMath(md) {
  const store = [];
  const codeStore = [];
  const re = /\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|(?<!\\)\$(?!\$)[^$\n]+?(?<!\\)\$/g;
  // 先保护围栏代码和行内代码：编程课里的 `$a` / `$b` 不能被跨反引号拼成公式。
  let text = String(md ?? '').replace(/(`{3,}[\s\S]*?`{3,}|`[^`\n]*`)/g, (m) => {
    const i = codeStore.length;
    codeStore.push(m);
    return `@@TRANSNOTE_CODE_${i}@@`;
  });
  text = text.replace(re, (m) => {
    const i = store.length;
    store.push(m);
    return `@@TRANSNOTE_MATH_${i}@@`;
  });
  text = text.replace(/@@TRANSNOTE_CODE_(\d+)@@/g, (_, i) => codeStore[Number(i)] ?? '');
  return { text, store };
}

// 还原公式必须在 DOMPurify 之后、以文本节点形式插回：$n<r$ 里的 `<r`
// 如果走 innerHTML，会被浏览器当成标签，整段正文直接被吞掉。
function restoreMathDom(root, store) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const nodes = [];
  let node = walker.nextNode();
  while (node) {
    if (node.nodeValue.includes('@@TRANSNOTE_MATH_')) nodes.push(node);
    node = walker.nextNode();
  }
  for (const textNode of nodes) {
    const parts = textNode.nodeValue.split(/(@@TRANSNOTE_MATH_\d+@@)/g);
    if (parts.length === 1) continue;
    const frag = document.createDocumentFragment();
    for (const part of parts) {
      const m = part.match(/^@@TRANSNOTE_MATH_(\d+)@@$/);
      if (m) frag.appendChild(document.createTextNode(store[Number(m[1])] || ''));
      else frag.appendChild(document.createTextNode(part));
    }
    textNode.replaceWith(frag);
  }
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

const TEX_GREEK = {
  alpha: 'α', beta: 'β', gamma: 'γ', delta: 'δ', epsilon: 'ε', theta: 'θ',
  lambda: 'λ', mu: 'μ', pi: 'π', rho: 'ρ', sigma: 'σ', tau: 'τ',
  phi: 'φ', chi: 'χ', psi: 'ψ', omega: 'ω', Gamma: 'Γ', Delta: 'Δ',
  Theta: 'Θ', Lambda: 'Λ', Sigma: 'Σ', Phi: 'Φ', Psi: 'Ψ', Omega: 'Ω',
};

function simplifyTex(tex) {
  let t = String(tex || '');
  const rules = [
    [/\\frac\{([^{}]*)\}\{([^{}]*)\}/g, '$1/$2'],
    [/\\sqrt\{([^{}]*)\}/g, '√($1)'],
    [/\\sum/g, '∑'], [/\\prod/g, '∏'], [/\\int/g, '∫'],
    [/\\le(q)?/g, '≤'], [/\\ge(q)?/g, '≥'], [/\\ne(q)?/g, '≠'],
    [/\\times/g, '×'], [/\\cdot/g, '·'], [/\\in/g, '∈'],
    [/\\to|\\rightarrow/g, '→'], [/\\leftarrow/g, '←'],
    [/\\(alpha|beta|gamma|delta|epsilon|theta|lambda|mu|pi|rho|sigma|tau|phi|chi|psi|omega|Gamma|Delta|Theta|Lambda|Sigma|Phi|Psi|Omega)\b/g,
      (_, name) => TEX_GREEK[name] || name],
    [/\\(text|mathrm|mathbf|left|right|displaystyle|textstyle|limits|nolimits)\b/g, ''],
    // 未知命令保留命令名（\sin→sin、\lim→lim），不要整段删空。
    [/\\([a-zA-Z]+)\*?/g, '$1'],
    [/[{}]/g, ''],
    [/\s+/g, ' '],
  ];
  for (const [re, to] of rules) t = t.replace(re, to);
  return t.trim();
}

function headingText(h) {
  // KaTeX 会同时塞 MathML、视觉 HTML 和原始 LaTeX annotation；
  // textContent 会把同一个公式读三遍。TOC 优先用 annotation，复杂公式
  // 至少给出 a/b、∑ 这类可读文本，而不是视觉层黏成 ab。
  const clone = h.cloneNode(true);
  clone.querySelectorAll('.katex').forEach((k) => {
    const ann = k.querySelector('annotation[encoding="application/x-tex"]');
    const label = simplifyTex(
      ann?.textContent || k.querySelector('.katex-html')?.textContent || '',
    );
    k.replaceWith(document.createTextNode(label ? ` ${label} ` : ' '));
  });
  clone.querySelectorAll('.katex-mathml').forEach((n) => n.remove());
  return clone.textContent
    .replace(HEADING_EMOJI, '')
    .replace(/\${1,2}([^$]+)\${1,2}/g, '$1')
    .replace(/\\\((.+?)\\\)|\\\[(.+?)\\\]/g, '$1$2')
    .replace(/\s+/g, ' ')
    .trim();
}

function addHeadingIds(root) {
  const toc = [];
  root.querySelectorAll('h2, h3').forEach((h, i) => {
    const id = `sec-${i + 1}`;
    h.id = id;
    toc.push({ id, level: h.tagName === 'H2' ? 2 : 3, text: headingText(h) });
  });
  return toc;
}

export default async function reader({ params, query }) {
  const courseId = params.id;
  const idx = Number(params.idx);
  const page = document.getElementById('page');
  const detail = await api.get(`/api/courses/${encodeURIComponent(courseId)}`);
  if (!page.isConnected) return null;
  const course = detail.course;
  const ep = detail.episodes.find((x) => x.idx === idx);
  const eps = detail.episodes;
  const pos = eps.findIndex((x) => x.idx === idx);
  function savedGrabConfig(overrides) {
    const base = { ...(detail.last_run?.config || {}) };
    delete base.url;
    delete base.subtitle_file;
    return { ...base, ...overrides };
  }
  let raw;
  try {
    raw = await api.text(`/api/note?course_id=${encodeURIComponent(courseId)}&idx=${idx}`);
  } catch (e) {
    if (!page.isConnected) return null;
    if (e.status !== 404) {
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
  let audit = null;
  try {
    audit = await api.get(`/api/note/audit?course_id=${encodeURIComponent(courseId)}&idx=${idx}`);
  } catch { /* 旧服务/旧笔记没有 audit 接口时退回 frontmatter 数量 */ }
  if (!page.isConnected) return null;
  const { fm, body } = splitFrontmatter(raw);
  let noteContent;
  if (window.marked) {
    const p = protectMath(body);
    noteContent = sanitizeHtml(marked.parse(p.text));
    restoreMathDom(noteContent, p.store);
  } else {
    const fallback = document.createElement('template');
    fallback.innerHTML = `<pre>${esc(body)}</pre>`;
    noteContent = fallback.content;
  }
  const typeMap = { programming: '编程', math: '数学', language: '语言', tool: '工具', general: '通识', other: '信息型' };
  const solo = eps.length === 1 && ep?.title && ep.title.trim() !== course.title.trim();
  const displayTitle = solo ? course.title : (ep?.title || fm.title || `P${idx}`);

  page.innerHTML = `
    <div class="reader-topbar">
      <a class="btn small subtle" href="/courses/${encodeURIComponent(courseId)}" data-link>← 返回合集</a>
      <div class="title"><b>${esc(displayTitle)}</b><span>${esc(course.up_name || '')} · P${idx}${fm.duration ? ` · ${esc(fm.duration)}` : ''}</span></div>
      <div class="reader-search topbar-search"><span class="mini">⌕</span><input id="note-search-top" class="note-search-input" placeholder="在笔记中查找" aria-label="在笔记中查找"></div>
      <button class="btn small subtle" id="font-dec" title="减小字号" aria-label="减小字号">A−</button>
      <button class="btn small subtle" id="font-inc" title="增大字号" aria-label="增大字号">A+</button>
      <a class="btn small" href="/api/note?course_id=${encodeURIComponent(courseId)}&idx=${idx}&download=1" download="p${String(idx).padStart(3, '0')}.md">下载 .md</a>
      <button class="btn small" id="reader-docx">本集 docx</button>
      <button class="btn small subtle" id="reader-rerun">重跑此集</button>
      <button class="btn small danger" id="reader-delete">删除笔记</button>
    </div>
    ${auditHtml(audit, fm)}
    <div class="reader-layout">
      <aside class="reader-toc" aria-label="目录">
        <div class="toc-title">目录</div>
        <div id="reader-toc-links"><div class="mini">正在整理目录…</div></div>
      </aside>
      <article class="note-paper" id="note-paper"></article>
      <aside class="reader-meta">
        <div class="meta-card"><h4>本集信息</h4>
          <div class="meta-row"><span>类型</span><b>${esc(typeMap[fm.content_type] || fm.content_type || '—')}</b></div>
          <div class="meta-row"><span>字幕来源</span><b>${esc(fm.subtitle_source || ep?.subtitle_source || '—')}</b></div>
          <div class="meta-row"><span>语音覆盖</span><b>${fm.coverage ? `${(parseFloat(fm.coverage) * 100).toFixed(0)}%` : '—'}</b></div>
          <div class="meta-row"><span>时长</span><b>${esc(fm.duration || '—')}</b></div>
          <div class="meta-row"><span>模型</span><b>${esc(fm.summary_model || '—')}</b></div>
          ${Number(fm.quality_score || 0) ? `<div class="meta-row"><span>自评</span><b>${esc(fm.quality_score)} 分 / ${esc(fm.review_rounds || 0)} 轮</b></div>` : ''}
          ${Number(fm.fabrication_issues || 0) > 0 ? `<div class="meta-row"><span>事实 / 归属风险</span><b><span class="badge danger">${esc(fm.fabrication_issues)} 条</span></b></div>` : ''}
          <div class="meta-row"><span>生成于</span><b>${esc((fm.generated_at || '').slice(0, 16).replace('T', ' '))}</b></div>
        </div>
        <div class="meta-card"><h4>搜索</h4>
          <div class="reader-search side-search"><span class="mini">⌕</span><input id="note-search-side" class="note-search-input" placeholder="在笔记中查找" aria-label="在笔记中查找"></div>
          <div class="match-row"><span class="mini" id="match-side-count">—</span><span class="spacer"></span><button class="btn small" id="match-side-prev" title="上一个匹配" aria-label="上一个匹配">↑</button><button class="btn small" id="match-side-next" title="下一个匹配" aria-label="下一个匹配">↓</button></div>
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
            <a class="btn small" href="${esc(safeHref(ep?.page_url || course.source_url))}" target="_blank" rel="noreferrer">打开原视频</a>
          </div>
        </div>
      </aside>
    </div>
    <div class="reader-foot-nav">
      <button class="btn small" data-reader-prev ${pos <= 0 ? 'disabled' : ''}>← 上一集</button>
      <a class="btn small" href="/courses/${encodeURIComponent(courseId)}" data-link>返回合集</a>
      <button class="btn small" data-reader-next ${pos < 0 || pos >= eps.length - 1 ? 'disabled' : ''}>下一集 →</button>
    </div>
    <div class="match-float" id="match-float" hidden><span class="mini" id="match-float-count">0/0</span><button class="search-nav" id="match-float-prev" title="上一个匹配" aria-label="上一个匹配">↑</button><button class="search-nav" id="match-float-next" title="下一个匹配" aria-label="下一个匹配">↓</button></div>`;

  const paper = page.querySelector('#note-paper');
  paper.append(noteContent);
  if (fm.emoji_headings !== 'true') stripHeadingEmoji(paper);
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
  // 目录必须在公式渲染之后生成：否则标题里的 $k$ 会以 LaTeX 原文出现，
  // 而 KaTeX 的输出有 MathML/视觉层两份，直接 textContent 又会重复。
  const toc = addHeadingIds(paper);
  const tocHost = page.querySelector('#reader-toc-links');
  if (tocHost) {
    tocHost.innerHTML = toc.map((t) => `<a class="toc-link ${t.level === 3 ? 'l3' : ''}" href="#${t.id}" data-toc="${t.id}">${esc(t.text)}</a>`).join('')
      || '<div class="mini">没有小节</div>';
  }
  paper.addEventListener('copy', (e) => {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || !sel.rangeCount || !e.clipboardData) return;
    const range = sel.getRangeAt(0);
    const common = range.commonAncestorContainer;
    const commonEl = common.nodeType === Node.ELEMENT_NODE ? common : common.parentElement;
    const singleMath = commonEl?.closest('.katex');
    if (singleMath) {
      const tex = singleMath.querySelector('annotation[encoding="application/x-tex"]')?.textContent || '';
      if (tex) {
        const display = !!(singleMath.closest('.katex-display') || singleMath.querySelector('.katex-display'));
        const raw = display ? `$$${tex}$$` : `$${tex}$`;
        e.clipboardData.setData('text/plain', raw);
        // 富文本粘贴时 < 会被当成标签开头，必须转义后再写入 text/html。
        e.clipboardData.setData('text/html', esc(raw));
        e.preventDefault();
        return;
      }
    }
    const holder = document.createElement('div');
    holder.appendChild(range.cloneContents());
    const maths = [...holder.querySelectorAll('.katex')];
    if (!maths.length) return;
    maths.forEach((k) => {
      const tex = k.querySelector('annotation[encoding="application/x-tex"]')?.textContent || '';
      if (!tex) return;
      const display = !!(
        k.closest('.katex-display')
        || k.querySelector('.katex-display')
        || range.commonAncestorContainer.parentElement?.closest('.katex-display')
      );
      k.replaceWith(document.createTextNode(display ? `\n$$${tex}$$\n` : `$${tex}$`));
    });
    // innerText 保留段落/标题/列表之间的换行；textContent 会把整段黏成一行。
    holder.style.cssText = 'position:fixed;left:-9999px;top:0;white-space:pre-wrap';
    document.body.appendChild(holder);
    const plain = holder.innerText || holder.textContent || '';
    holder.remove();
    e.clipboardData.setData('text/plain', plain.replace(/\n{3,}/g, '\n\n'));
    e.clipboardData.setData('text/html', holder.innerHTML);
    e.preventDefault();
  });
  paper.querySelectorAll('img').forEach((img) => {
    img.loading = 'lazy';
    img.style.cursor = 'zoom-in';
    img.addEventListener('click', () => {
      const overlay = document.createElement('div');
      overlay.className = 'reader-lightbox';
      const big = document.createElement('img');
      big.src = img.src;
      big.alt = img.alt || '';
      overlay.appendChild(big);
      overlay.addEventListener('click', () => overlay.remove());
      document.body.appendChild(overlay);
    });
    const src = img.getAttribute('src') || '';
    if (src.startsWith('frames/')) {
      img.src = `/api/frame?course_id=${encodeURIComponent(courseId)}&idx=${idx}&name=${encodeURIComponent(src.slice(7))}`;
    }
  });
  if (pos >= 0) {
    const goPrev = () => { if (pos > 0) navigate(`/courses/${encodeURIComponent(courseId)}/episodes/${eps[pos - 1].idx}`); };
    const goNext = () => { if (pos < eps.length - 1) navigate(`/courses/${encodeURIComponent(courseId)}/episodes/${eps[pos + 1].idx}`); };
    page.querySelector('#reader-prev')?.addEventListener('click', goPrev);
    page.querySelector('#reader-next')?.addEventListener('click', goNext);
    page.querySelectorAll('[data-reader-prev]').forEach((el) => el.addEventListener('click', goPrev));
    page.querySelectorAll('[data-reader-next]').forEach((el) => el.addEventListener('click', goNext));
  }
  page.querySelector('#reader-docx')?.addEventListener('click', () => window.open(`/api/export/docx?course_id=${encodeURIComponent(courseId)}&idx=${idx}`, '_blank'));
  page.querySelector('#reader-rerun')?.addEventListener('click', async () => {
    if (!await confirmDialog({ title: '重跑这一集？', body: '<div class="mini">会忽略缓存，重新采集/转写/生成，耗时和费用都会增加。</div>', confirmText: '重跑', danger: true })) return;
    try { await api.post('/api/grab', savedGrabConfig({ url: ep?.page_url || course.source_url, all_pages: false, force: true, p: null, limit: null, from_stage: null })); toast('已开始重跑'); navigate('/runs'); }
    catch (e) { toast(e.message, 'error'); }
  });
  page.querySelector('#reader-delete')?.addEventListener('click', async () => {
    if (!await confirmDialog({ title: '删除这份笔记？', body: '<div class="mini">会删除 notes/ 与 data 中的成品笔记，保留转写和中间产物。</div>', confirmText: '删除笔记', danger: true })) return;
    try {
      await api.delete(`/api/courses/${encodeURIComponent(courseId)}/episodes/${idx}`, { records: false, data: false, notes: true });
      toast('已删除笔记'); navigate(`/courses/${encodeURIComponent(courseId)}`);
    } catch (e) { toast(e.message, 'error'); }
  });
  let size = Number(localStorage.getItem('tn-reader-font')) || 16;
  paper.style.fontSize = `${size}px`;
  const setFontSize = (next) => {
    size = Math.max(13, Math.min(22, next));
    paper.style.fontSize = `${size}px`;
    localStorage.setItem('tn-reader-font', String(size));
  };
  page.querySelector('#font-inc')?.addEventListener('click', () => setFontSize(size + 1));
  page.querySelector('#font-dec')?.addEventListener('click', () => setFontSize(size - 1));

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
  const searchInputs = [...page.querySelectorAll('.note-search-input')];
  const topSearch = page.querySelector('#note-search-top');
  const sideSearch = page.querySelector('#note-search-side');
  const matchFloat = page.querySelector('#match-float');
  const searchCount = page.querySelector('#match-side-count');
  const searchPrev = page.querySelector('#match-side-prev');
  const searchNext = page.querySelector('#match-side-next');
  const floatCount = page.querySelector('#match-float-count');
  const floatPrev = page.querySelector('#match-float-prev');
  const floatNext = page.querySelector('#match-float-next');
  let searchHits = [];
  let searchIndex = -1;
  let searchNeedle = '';

  // One search field sits in the top bar, the other in the right rail; only one is visible.
  const activeSearch = () => (matchMedia('(max-width: 1180px)').matches ? topSearch : sideSearch) || topSearch || sideSearch;
  const searchValue = () => activeSearch()?.value || '';
  const setSearchValue = (value) => searchInputs.forEach((input) => { input.value = value; });

  function setMatchUi() {
    const total = searchHits.length;
    const label = total ? `${searchIndex + 1}/${total}` : '—';
    [searchCount, floatCount].forEach((el) => { if (el) el.textContent = label; });
    [searchPrev, searchNext, floatPrev, floatNext].forEach((el) => { if (el) el.disabled = total < 2; });
    if (matchFloat) matchFloat.hidden = !total;
  }

  function clearSearchMarks() {
    const marks = [...paper.querySelectorAll('.search-hit, .math-search-hit')];
    marks.forEach((mark) => {
      if (mark.classList.contains('math-search-hit')) {
        mark.classList.remove('math-search-hit', 'current');
        return;
      }
      if (mark.tagName !== 'MARK') {
        mark.remove();
        return;
      }
      const parent = mark.parentNode;
      if (!parent) return;
      parent.replaceChild(document.createTextNode(mark.textContent || ''), mark);
      parent.normalize();
    });
  }

  function markMathMatches(needle) {
    const lower = needle.toLocaleLowerCase();
    const hits = [];
    paper.querySelectorAll('.katex annotation[encoding="application/x-tex"]').forEach((ann) => {
      const raw = ann.textContent || '';
      const label = simplifyTex(raw);
      if (!raw.toLocaleLowerCase().includes(lower) && !label.toLocaleLowerCase().includes(lower)) return;
      const katex = ann.closest('.katex');
      if (!katex) return;
      katex.classList.add('math-search-hit');
      hits.push(katex);
    });
    return hits;
  }

  function markMatches(needle) {
    const lower = needle.toLocaleLowerCase();
    const walker = document.createTreeWalker(paper, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        const text = node.nodeValue || '';
        if (!text || !text.toLocaleLowerCase().includes(lower)) return NodeFilter.FILTER_REJECT;
        const parent = node.parentElement;
        if (!parent || parent.closest('script,style,textarea,mark.search-hit,.katex')) {
          return NodeFilter.FILTER_REJECT;
        }
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    const hits = [];
    for (const node of nodes) {
      const text = node.nodeValue || '';
      const lowerText = text.toLocaleLowerCase();
      let start = 0;
      let idx = lowerText.indexOf(lower);
      if (idx < 0) continue;
      const frag = document.createDocumentFragment();
      while (idx >= 0) {
        if (idx > start) frag.appendChild(document.createTextNode(text.slice(start, idx)));
        const mark = document.createElement('mark');
        mark.className = 'search-hit';
        mark.textContent = text.slice(idx, idx + needle.length);
        frag.appendChild(mark);
        hits.push(mark);
        start = idx + needle.length;
        idx = lowerText.indexOf(lower, start);
      }
      if (start < text.length) frag.appendChild(document.createTextNode(text.slice(start)));
      node.parentNode?.replaceChild(frag, node);
    }
    return hits;
  }

  function focusSearchHit(index, { scroll = true } = {}) {
    if (!searchHits.length) {
      setMatchUi();
      return;
    }
    searchIndex = (index + searchHits.length) % searchHits.length;
    searchHits.forEach((mark, i) => mark.classList.toggle('current', i === searchIndex));
    setMatchUi();
    if (scroll) {
      const mark = searchHits[searchIndex];
      const rect = mark.getBoundingClientRect();
      const reduce = matchMedia('(prefers-reduced-motion: reduce)').matches;
      // Long jumps should land immediately; smooth scrolling several screens feels broken.
      const far = Math.abs(rect.top - innerHeight / 2) > innerHeight * 0.9;
      mark.scrollIntoView({ behavior: reduce || far ? 'instant' : 'smooth', block: 'center' });
    }
  }

  function runSearch(raw, { scroll = true, toastEmpty = false } = {}) {
    clearSearchMarks();
    searchHits = [];
    searchIndex = -1;
    const needle = String(raw || '').trim();
    searchNeedle = needle;
    if (!needle) {
      setMatchUi();
      return;
    }
    searchHits = [...markMatches(needle), ...markMathMatches(needle)];
    searchHits.sort((a, b) => (
      a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1
    ));
    if (!searchHits.length) {
      setMatchUi();
      if (toastEmpty) toast('没有找到', 'error');
      return;
    }
    focusSearchHit(0, { scroll });
  }

  const stepMatch = (delta) => {
    const q = searchValue().trim();
    if (q !== searchNeedle) runSearch(q, { toastEmpty: true });
    else if (!searchHits.length) runSearch(q);
    else focusSearchHit(searchIndex + delta);
  };
  [searchPrev, searchNext, floatPrev, floatNext].forEach((btn, i) => {
    btn?.addEventListener('click', () => stepMatch(i % 2 === 0 ? -1 : 1));
  });

  searchInputs.forEach((input) => {
    input.addEventListener('input', () => setSearchValue(input.value));
    input.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter') return;
      e.preventDefault();
      const q = input.value.trim();
      if (!searchHits.length || searchNeedle !== q) runSearch(q, { toastEmpty: true });
      else stepMatch(e.shiftKey ? -1 : 1);
    });
  });
  setMatchUi();

  const initialQuery = (query?.get('q') || '').trim();
  if (initialQuery) {
    setSearchValue(initialQuery);
    requestAnimationFrame(() => requestAnimationFrame(() => runSearch(initialQuery)));
  }
  return {
    title: displayTitle,
    crumb: [{ label: '课程库', href: '/courses' }, { label: course.title, href: `/courses/${encodeURIComponent(courseId)}` }],
    unmount: () => {
      window.removeEventListener('scroll', onScroll);
      window.removeEventListener('resize', onScroll);
      document.removeEventListener('keydown', onKey);
      setImmersive(false);
    },
  };
}
