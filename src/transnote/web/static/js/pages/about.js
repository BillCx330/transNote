import { api } from '../api.js?v=20261203-concurrency3';
import { esc } from '../ui.js?v=20261203-concurrency3';

export default async function about() {
  const page = document.getElementById('page');
  let meta = {};
  try { meta = await api.get('/api/meta'); } catch { /* ignore */ }
  if (!page.isConnected) return null;
  page.innerHTML = `<div class="page-head"><div><h1>诊断与关于</h1><div class="sub">本机服务状态、功能说明与文档入口。</div></div></div>
    <div class="grid cols-2">
      <div class="card"><div class="card-head"><h3>运行环境</h3></div><div class="card-body stack">
        <div class="summary-row"><span>服务</span><b><span class="badge success">正常</span></b></div>
        <div class="summary-row"><span>模型</span><b>${esc(meta.model || '—')}</b></div>
        <div class="summary-row"><span>供应商</span><b>${esc(meta.llm_preset || '—')}</b></div>
        <div class="summary-row"><span>Web 地址</span><b class="mono">${esc(meta.host || '127.0.0.1')}:${esc(meta.port || 8765)}</b></div>
        <div class="summary-row"><span>版本</span><b>0.1.0</b></div>
      </div></div>
      <div class="card"><div class="card-head"><h3>自检与设置</h3></div><div class="card-body stack">
        <a class="btn" href="/settings?tab=diagnostics" data-link>运行本机自检</a>
        <a class="btn" href="/settings?tab=processing" data-link>处理默认值与术语表</a>
        <a class="btn" href="/api/health" target="_blank">打开 /api/health</a>
        <a class="btn" href="/api/meta" target="_blank">打开 /api/meta</a>
        <div class="hint">ffmpeg、yt-dlp、Cookie、大模型 Key、转写引擎、GPU 与数据目录都在「设置 → 诊断」里检查。</div>
      </div></div>
      <div class="card"><div class="card-head"><h3>能力关键词</h3></div><div class="card-body"><div class="stack">
        <div class="hint">从 B 站链接到可阅读讲义，中间会经过这些步骤：</div>
        <div class="row wrap">
          <span class="badge">字幕优先</span><span class="badge">本地 ASR</span><span class="badge">术语表纠错</span>
          <span class="badge">时间轴分章</span><span class="badge">知识点规划</span><span class="badge">讲义式写作</span>
          <span class="badge">按需截图</span><span class="badge">画面 OCR</span><span class="badge">claim 级事实核查</span>
          <span class="badge">作者补充</span><span class="badge">老师纠错</span><span class="badge">docx / Obsidian</span>
        </div>
        <div class="hint">截图可以内联到正文；事实核查只阻塞错误归属、虚构视频细节和可证伪事实，不限制作者补充与延伸。</div>
      </div></div></div>
      <div class="card"><div class="card-head"><h3>文档</h3></div><div class="card-body stack">
        <div class="hint">公开文档在仓库根目录：README、LEGAL.md、CONTRIBUTING.md、SECURITY.md。</div>
        <div class="summary-row"><span>使用说明</span><b>README.md</b></div>
        <div class="summary-row"><span>许可证与合规</span><b>LEGAL.md</b></div>
        <div class="summary-row"><span>贡献指南</span><b>CONTRIBUTING.md</b></div>
        <div class="summary-row"><span>安全问题</span><b>SECURITY.md</b></div>
      </div></div>
      <div class="card"><div class="card-head"><h3>提示</h3></div><div class="card-body"><div class="mini">这个服务只监听本机，没有多用户鉴权。不要把它暴露到公网；删除操作会先进入回收站（默认保留 30 天），清理前请确认范围。B 站请求有最小间隔，批量跑很多集时建议适当调大。</div></div></div>
    </div>`;
  return { title: '诊断', crumb: [] };
}
