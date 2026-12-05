import { api } from '../api.js?v=20261203-concurrency4';
import { navigate } from '../router.js?v=20261203-concurrency4';
import { enhanceSelects, esc, toast } from '../ui.js?v=20261203-concurrency4';

const STEP_LABELS = ['环境检查', '登录与模型', '试跑一集'];
const STATUS = {
  ok: ['success', '正常'],
  warn: ['warn', '注意'],
  fail: ['danger', '失败'],
};

function statusBadge(status) {
  const [cls, label] = STATUS[status] || STATUS.warn;
  return `<span class="badge ${cls}">${label}</span>`;
}

function cookieBadge(cookie = {}) {
  if (cookie.verify?.ok) return '<span class="badge success">已登录</span>';
  if (cookie.configured) return '<span class="badge warn">已配置 · 未验证</span>';
  return '<span class="badge warn">未配置</span>';
}

function llmBadge(llm = {}) {
  return llm.configured
    ? '<span class="badge success">已配置</span>'
    : '<span class="badge warn">未配置</span>';
}

function progressHtml(step) {
  return `<div class="welcome-progress">${STEP_LABELS.map((label, i) => {
    const cls = i < step ? 'done' : i === step ? 'active' : '';
    return `<div class="welcome-step ${cls}"><b>${i < step ? '✓' : i + 1}</b><span>${label}</span></div>`;
  }).join('')}</div>`;
}

function checksHtml(data) {
  const doctor = data.doctor || {};
  const checks = doctor.checks || [];
  if (!checks.length) return '<div class="mini">没有拿到自检结果，请点“重新检查”。</div>';
  return `<div class="welcome-checks">${checks.map((c) => `
    <div class="welcome-check">
      <div><b>${esc(c.name)}</b><span class="mini">${esc(c.detail || '')}</span></div>
      ${statusBadge(c.status)}
    </div>`).join('')}</div>
  ${doctor.ok ? '' : '<div class="error-banner">有检查未通过。ffmpeg 是硬依赖；其余项可以先继续，但处理视频前建议修好。</div>'}`;
}

function environmentHtml(data) {
  const doctor = data.doctor || {};
  return `<div class="card welcome-card">
    <div class="card-head"><h3>检查运行环境</h3><div class="right">${doctor.ok ? '<span class="badge success">可以开始</span>' : '<span class="badge danger">需要处理</span>'}</div></div>
    <div class="card-body stack">
      <div class="hint">先确认本机依赖。Cookie 和 LLM 不是启动必需，但会影响字幕获取和笔记质量。</div>
      ${checksHtml(data)}
      <div class="welcome-actions">
        <button class="btn" id="onb-recheck">重新检查</button>
        <div class="row"><button class="btn primary" id="onb-next">下一步</button></div>
      </div>
    </div>
  </div>`;
}

function credentialsHtml(data, preset) {
  const cookie = data.cookie || {};
  const llm = data.llm || {};
  const presets = data.presets || [];
  const options = presets.map((p) => `<option value="${esc(p.key)}" ${p.key === preset ? 'selected' : ''}>${esc(p.label)} · ${esc(p.model)}</option>`).join('');
  return `<div class="welcome-grid">
    <div class="welcome-panel stack">
      <div class="row" style="justify-content:space-between"><b>B 站登录</b>${cookieBadge(cookie)}</div>
      <div class="mini">${cookie.verify?.ok
        ? `已登录${cookie.verify.uname ? `：${esc(cookie.verify.uname)}` : ''}，可以读取 AI 字幕和观看历史。`
        : cookie.configured
          ? 'Cookie 已保存，建议点“验证登录”确认是否仍然有效。'
          : '不登录也可尝试匿名 AI 字幕；人工 CC 和部分视频需要登录，取不到才走本地 ASR。'}</div>
      <div class="row">
        <button class="btn primary" id="onb-qr-start">${cookie.configured ? '重新扫码' : '扫码登录'}</button>
        <button class="btn" id="onb-cookie-verify" ${cookie.configured ? '' : 'disabled'}>验证登录</button>
      </div>
      <div class="cookie-qr-box" id="onb-qr-box" hidden>
        <div class="cookie-qr-code" id="onb-qr-code"></div>
        <div class="cookie-qr-side">
          <div class="mini">用 B 站手机 App 扫描二维码</div>
          <button class="btn small" id="onb-qr-refresh" hidden>换一张</button>
          <div class="mini" id="onb-qr-status"></div>
        </div>
      </div>
    </div>
    <div class="welcome-panel stack">
      <div class="row" style="justify-content:space-between"><b>大模型</b>${llmBadge(llm)}</div>
      <div class="mini">${llm.configured
        ? `当前模型：${esc(llm.model || '—')}`
        : '不配置也能跑，但会降级为抽取式摘要，质量会弱一档。'}</div>
      <label class="field"><span>供应商</span><select class="select" id="onb-preset">${options || '<option value="">当前配置</option>'}</select></label>
      <label class="field"><span>API Key</span><input class="input" id="onb-key" type="password" autocomplete="off" placeholder="粘贴 API Key"></label>
      <div class="row"><button class="btn primary" id="onb-key-save">保存并测试</button></div>
      <div class="mini" id="onb-key-result"></div>
    </div>
  </div>
  <div class="welcome-actions">
    <button class="btn" id="onb-back">上一步</button>
    <div class="row"><button class="btn subtle" id="onb-skip-creds">稍后配置</button><button class="btn primary" id="onb-next">下一步</button></div>
  </div>`;
}

function trialHtml(data) {
  const cookie = data.cookie || {};
  const llm = data.llm || {};
  return `<div class="card welcome-card">
    <div class="card-head"><h3>试跑一集</h3><div class="right">${cookie.verify?.ok && llm.configured ? '<span class="badge success">配置完整</span>' : '<span class="badge warn">可以试跑</span>'}</div></div>
    <div class="card-body stack">
      <div class="hint">粘贴一个公开 B 站课程链接。建议先只跑第 1 集，确认链路和产物，再处理整门课。</div>
      <label class="field"><span>课程链接</span><input class="input" id="onb-url" placeholder="https://www.bilibili.com/video/BV..." autocomplete="off"></label>
      <div class="welcome-status-row">
        <span class="mini">B 站：${cookie.verify?.ok ? '已登录' : cookie.configured ? '已配置未验证' : '未登录'}</span>
        <span class="mini">大模型：${llm.configured ? esc(llm.model || '已配置') : '未配置，将使用抽取式摘要'}</span>
      </div>
      <div class="welcome-actions">
        <button class="btn" id="onb-back">上一步</button>
        <div class="row"><button class="btn subtle" id="onb-skip-run">先不跑，进入概览</button><button class="btn primary" id="onb-run">开始试跑第 1 集</button></div>
      </div>
      <div class="mini" id="onb-run-result"></div>
    </div>
  </div>`;
}

function doneHtml() {
  return `<div class="card welcome-card welcome-done"><div class="card-body stack">
    <div><span class="badge success">已完成</span></div>
    <h2 style="margin:0">配置已完成</h2>
    <p class="hint">可以开始处理课程了。需要改 Cookie、模型或处理参数时，随时打开设置；诊断页可以重新运行首次向导。</p>
    <div class="row"><a class="btn primary" href="/" data-link>进入概览</a><a class="btn" href="/new" data-link>新建任务</a><a class="btn subtle" href="/settings" data-link>打开设置</a></div>
  </div></div>`;
}

export default async function welcome({ query }) {
  const page = document.getElementById('page');
  let data;
  try {
    data = await api.get('/api/onboarding', { timeout: 60_000 });
  } catch (e) {
    page.innerHTML = `<div class="page-head"><div><h1>首次配置</h1><div class="sub">准备检查运行环境。</div></div></div>
      <div class="error-banner">${esc(e.message)}</div>
      <div class="row" style="margin-top:12px"><button class="btn" id="onb-reload">刷新</button></div>`;
    page.querySelector('#onb-reload')?.addEventListener('click', () => location.reload());
    return { title: '首次配置', crumb: [] };
  }
  if (!page.isConnected) return null;

  const force = query.get('force') === '1';
  let step = 0;
  let preset = data.llm?.preset || data.presets?.[0]?.key || '';
  let qrTimer = null;
  let qrToken = 0;
  let busy = false;

  function stopQr() {
    if (qrTimer) clearInterval(qrTimer);
    qrTimer = null;
    qrToken += 1;
  }

  function setText(sel, text, ok = null) {
    const el = page.querySelector(sel);
    if (!el) return;
    el.textContent = text;
    el.style.color = ok === true ? 'var(--success)' : ok === false ? 'var(--danger)' : '';
  }

  function render() {
    stopQr();
    if (data.done && !force) {
      page.innerHTML = `<div class="welcome-page">${doneHtml()}</div>`;
      return;
    }
    page.innerHTML = `<div class="welcome-page">
      <div class="page-head"><div><h1>${force ? '重新检查配置' : '开始使用 transNote'}</h1><div class="sub">三步完成首次配置；每一步都可以先跳过。</div></div>
        <div class="actions"><button class="btn small subtle" id="onb-skip">跳过向导</button></div></div>
      ${progressHtml(step)}
      <div class="welcome-content">${step === 0 ? environmentHtml(data) : step === 1 ? credentialsHtml(data, preset) : trialHtml(data)}</div>
    </div>`;
    enhanceSelects(page);
    wire();
  }

  async function refresh() {
    try {
      data = await api.get('/api/onboarding', { timeout: 60_000 });
      if (!page.isConnected) return;
      preset = data.llm?.preset || preset || data.presets?.[0]?.key || '';
      render();
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function finish(dest = '/') {
    if (busy) return;
    busy = true;
    try {
      await api.post('/api/onboarding/complete');
      document.dispatchEvent(new CustomEvent('tn:meta-changed'));
      toast('配置完成');
      navigate(dest, { replace: true });
    } catch (e) {
      busy = false;
      toast(e.message, 'error');
    }
  }

  async function startQr() {
    stopQr();
    const token = qrToken;
    const box = page.querySelector('#onb-qr-box');
    const code = page.querySelector('#onb-qr-code');
    const refreshBtn = page.querySelector('#onb-qr-refresh');
    if (!box || !code) return;
    box.hidden = false;
    refreshBtn.hidden = true;
    code.innerHTML = '';
    setText('#onb-qr-status', '正在生成二维码…');
    try {
      const r = await api.post('/api/settings/cookie/qr', undefined, { timeout: 30_000 });
      if (token !== qrToken) return;
      if (!window.qrcode) throw new Error('二维码组件未加载，请刷新页面');
      const qr = window.qrcode(0, 'M');
      qr.addData(r.url);
      qr.make();
      code.innerHTML = qr.createSvgTag(4, 2);
      refreshBtn.hidden = false;
      setText('#onb-qr-status', '等待扫码…');
      let attempts = 0;
      qrTimer = setInterval(async () => {
        if (token !== qrToken) return;
        attempts += 1;
        if (attempts > 100) {
          stopQr();
          const again = page.querySelector('#onb-qr-refresh');
          if (again) again.hidden = false;
          setText('#onb-qr-status', '二维码已过期，请换一张', false);
          return;
        }
        try {
          const p = await api.post('/api/settings/cookie/qr/poll', { qrcode_key: r.qrcode_key }, { timeout: 20_000 });
          if (token !== qrToken) return;
          if (p.state === 'waiting') return setText('#onb-qr-status', '等待扫码…');
          if (p.state === 'scanned') return setText('#onb-qr-status', '已扫码，请在手机上确认');
          if (p.state === 'expired') {
            stopQr();
            const again = page.querySelector('#onb-qr-refresh');
            if (again) again.hidden = false;
            return setText('#onb-qr-status', '二维码已过期，请换一张', false);
          }
          if (p.state === 'success') {
            stopQr();
            const name = p.verify?.uname;
            toast(name ? `B 站登录成功：${name}` : 'B 站登录成功');
            await refresh();
            return;
          }
          stopQr();
          const again = page.querySelector('#onb-qr-refresh');
          if (again) again.hidden = false;
          setText('#onb-qr-status', p.detail || '登录失败', false);
        } catch (e) {
          if (token === qrToken) setText('#onb-qr-status', e.message, false);
        }
      }, 2000);
    } catch (e) {
      setText('#onb-qr-status', e.message, false);
    }
  }

  async function verifyCookie() {
    const btn = page.querySelector('#onb-cookie-verify');
    if (btn) btn.disabled = true;
    try {
      const r = await api.post('/api/settings/cookie/verify', undefined, { timeout: 45_000 });
      const ok = !!r.verify?.ok;
      toast(ok ? `登录有效${r.verify?.uname ? `：${r.verify.uname}` : ''}` : `验证失败：${r.verify?.detail || '未知原因'}`, ok ? 'ok' : 'error');
      await refresh();
    } catch (e) {
      toast(e.message, 'error');
      if (btn) btn.disabled = false;
    }
  }

  async function saveKey() {
    const input = page.querySelector('#onb-key');
    const key = input?.value.trim() || '';
    if (!key) {
      setText('#onb-key-result', '请先填写 API Key', false);
      return;
    }
    const active = page.querySelector('#onb-preset')?.value ?? preset;
    const btn = page.querySelector('#onb-key-save');
    if (btn) btn.disabled = true;
    setText('#onb-key-result', '正在保存并测试…');
    try {
      const r = await api.post('/api/settings/llm', { api_key: key, preset: active }, { timeout: 60_000 });
      const ok = !!r.test?.ok;
      toast(ok ? 'API Key 已保存，连通正常' : `已保存，但测试失败：${r.test?.detail || ''}`, ok ? 'ok' : 'error');
      await refresh();
    } catch (e) {
      setText('#onb-key-result', e.message, false);
      if (btn) btn.disabled = false;
    }
  }

  async function runTrial() {
    const input = page.querySelector('#onb-url');
    const url = input?.value.trim() || '';
    if (!url) {
      setText('#onb-run-result', '请先粘贴课程链接', false);
      return;
    }
    const btn = page.querySelector('#onb-run');
    if (btn) btn.disabled = true;
    setText('#onb-run-result', '正在创建任务…');
    try {
      await api.post('/api/grab', { url, limit: 1, quality: 'balanced', jobs: 1 }, { timeout: 60_000 });
      await finish('/runs');
    } catch (e) {
      setText('#onb-run-result', e.message, false);
      if (btn) btn.disabled = false;
    }
  }

  function wire() {
    page.querySelector('#onb-skip')?.addEventListener('click', () => finish('/'));
    page.querySelector('#onb-recheck')?.addEventListener('click', refresh);
    page.querySelector('#onb-next')?.addEventListener('click', () => {
      if (step < 2) {
        step += 1;
        render();
      }
    });
    page.querySelector('#onb-back')?.addEventListener('click', () => {
      if (step > 0) {
        step -= 1;
        render();
      }
    });
    page.querySelector('#onb-skip-creds')?.addEventListener('click', () => {
      step = 2;
      render();
    });
    page.querySelector('#onb-preset')?.addEventListener('change', (e) => {
      preset = e.target.value;
    });
    page.querySelector('#onb-qr-start')?.addEventListener('click', startQr);
    page.querySelector('#onb-qr-refresh')?.addEventListener('click', startQr);
    page.querySelector('#onb-cookie-verify')?.addEventListener('click', verifyCookie);
    page.querySelector('#onb-key-save')?.addEventListener('click', saveKey);
    page.querySelector('#onb-run')?.addEventListener('click', runTrial);
    page.querySelector('#onb-skip-run')?.addEventListener('click', () => finish('/'));
  }

  render();
  return {
    title: '首次配置',
    crumb: [],
    unmount: stopQr,
  };
}
