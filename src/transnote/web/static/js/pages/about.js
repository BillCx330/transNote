import { api } from '../api.js?v=20261122-rc65';
import { esc } from '../ui.js?v=20261122-rc65';

export default async function about() {
  const page = document.getElementById('page');
  let meta = {};
  try { meta = await api.get('/api/meta'); } catch { /* ignore */ }
  if (!page.isConnected) return null;
  page.innerHTML = `<div class="page-head"><div><h1>诊断与关于</h1><div class="sub">本机服务状态、版本和文档入口。</div></div></div>
    <div class="grid cols-2">
      <div class="card"><div class="card-head"><h3>运行环境</h3></div><div class="card-body stack">
        <div class="summary-row"><span>服务</span><b><span class="badge success">正常</span></b></div>
        <div class="summary-row"><span>模型</span><b>${esc(meta.model || '—')}</b></div>
        <div class="summary-row"><span>供应商</span><b>${esc(meta.llm_preset || '—')}</b></div>
        <div class="summary-row"><span>Web 地址</span><b class="mono">${esc(meta.host || '127.0.0.1')}:${esc(meta.port || 8765)}</b></div>
        <div class="summary-row"><span>版本</span><b>0.1.0</b></div>
      </div></div>
      <div class="card"><div class="card-head"><h3>自检入口</h3></div><div class="card-body stack">
        <a class="btn" href="/api/health" target="_blank">打开 /api/health</a>
        <a class="btn" href="/api/meta" target="_blank">打开 /api/meta</a>
        <a class="btn" href="/settings?tab=models" data-link>打开模型与档位设置</a>
        <div class="hint">环境依赖（ffmpeg、CUDA、模型下载）请运行 <code>transnote doctor</code>。</div>
      </div></div>
      <div class="card"><div class="card-head"><h3>文档</h3></div><div class="card-body stack">
        <div class="hint">项目文档在仓库的 <code>docs/</code>：当前状态、运行手册、交接清单、质量与进度。</div>
        <div class="summary-row"><span>当前状态</span><b>docs/00-current-status.md</b></div>
        <div class="summary-row"><span>运行手册</span><b>docs/08-runbook.md</b></div>
        <div class="summary-row"><span>交接清单</span><b>docs/09-handover.md</b></div>
      </div></div>
      <div class="card"><div class="card-head"><h3>提示</h3></div><div class="card-body"><div class="mini">这个服务只监听本机，没有多用户鉴权。不要把它暴露到公网；删除操作会先进入回收站（默认保留 30 天），清理前请确认范围。</div></div></div>
    </div>`;
  return { title: '诊断', crumb: [] };
}
