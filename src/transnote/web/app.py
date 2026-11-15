"""本地 Web 界面（M3 第一批）。

刻意做成单进程：FastAPI 同时提供 API 与静态页，前端用原生 HTML/CSS/JS，
不需要 npm 构建。绑定 127.0.0.1，无鉴权——这是给自己用的本机工具。

任务在后台线程跑，同一时刻只允许一个（ASR 是 GPU 密集任务，并发没有好处）。
前端靠轮询 /api/running 与 /api/status 看进度，比 SSE 简单且足够。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..config import Config
from ..errors import TransNoteError
from ..pipeline.runner import STAGES, run_course, status as course_status
from ..quality import delete_custom_tier, list_tiers, resolve_profile, save_custom_tier

_STATIC = Path(__file__).parent / "static"
app = FastAPI(title="transNote", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=_STATIC), name="static")
_LOCAL_ORIGIN = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$")
# 课程 ID 只会是 bvid（BVxxx）或内部拼接 id。它会被拼进产物路径，
# 所以必须挡住 "/"、"\"、".."——否则 /api/note?course_id=../../ 就能读任意文件。
_COURSE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _safe_course_id(course_id: str) -> str:
    if not _COURSE_ID.match(course_id or ""):
        raise HTTPException(400, "课程 ID 不合法")
    return course_id


@app.middleware("http")
async def _reject_cross_origin_writes(request, call_next):
    """只接受本机页面的写请求。

    这个服务无鉴权，任何网页都能往 127.0.0.1:8765 发 POST：
    设置接口能改 Cookie/API Key，必须挡住跨站请求（含 DNS rebinding）。
    curl / 脚本不带 Origin 时照常放行。
    """
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        if origin and not _LOCAL_ORIGIN.match(origin):
            return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
    return await call_next(request)

STAGE_LABELS = {
    "acquire": "采集",
    "transcribe": "转写",
    "normalize": "清洗",
    "segment": "分章",
    "summarize": "整理",
    "frames": "取帧",
    "render": "渲染",
}
if list(STAGE_LABELS) != STAGES:
    # 以前这里是 `STAGES = list(STAGE_LABELS)`，把 runner 的定义覆盖掉，
    # 两处顺序只靠"巧合一致"。现在不一致就直接在导入时炸掉。
    raise RuntimeError(f"STAGE_LABELS 与 runner.STAGES 不一致：{list(STAGE_LABELS)} vs {STAGES}")

_lock = threading.Lock()
# 停止请求：只置标志，由 runner 在阶段/分集间隙收尾，避免硬杀线程留下半截文件
_cancel = threading.Event()
_state: dict[str, Any] = {
    "running": False,
    "job": "",
    "done": 0,
    "course_percent": 0,
    "course_title": "",
    "episode": None,          # {idx, title, index, total}
    "stages": {},             # stage -> pending/done
    "stage_percent": 0,
    "stage_label": "",
    "logs": deque(maxlen=300),
}


_cfg_lock = threading.Lock()
_cfg_cache: dict[str, Any] = {"key": None, "cfg": None}


def _cfg() -> Config:
    """读配置，按 (mtime, size) 缓存。

    前端 1.5 s 轮询一次 /api/running、4 s 一次 /api/status，每次都重新
    解析 YAML 是纯浪费（实测 3.65 ms/次）。Config 是 frozen 的，共享安全。
    """
    from ..config import config_path

    path = config_path()
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _cfg_lock:
        if _cfg_cache.get("key") != key:
            _cfg_cache["cfg"] = Config.load(path)
            _cfg_cache["key"] = key
        return _cfg_cache["cfg"]


# ------------------------------------------------------------------ 设置
# Cookie / API Key 之前只能手改文件，网页上没有入口——而它们恰好是
# "不设置就只能降级"的功能。这里统一提供读写 + 校验，绝不回显完整密钥。

_COOKIE_REQUIRED = "SESSDATA"
_COOKIE_VERIFY_CACHE: dict[str, Any] = {"mtime": 0.0, "result": None}


def _mask(value: str) -> str:
    if not value:
        return ""
    # 9–15 位的密钥如果只遮 4+4，等于把 8 位明文写进返回体。
    if len(value) < 16:
        return "****"
    return f"{value[:4]}…{value[-4:]}"


def parse_cookie_input(text: str) -> dict[str, str]:
    """把三种常见形式统一成 {name: value}。

    1. 浏览器 DevTools 里复制的请求头：`SESSDATA=x; bili_jct=y`
    2. 插件导出的 cookies.txt（Netscape，7 列 Tab 分隔）
    3. 插件导出的 JSON 数组（含 name/value/domain）
    """
    t = (text or "").strip()
    if not t:
        raise HTTPException(400, "Cookie 为空")

    if t.startswith("["):
        try:
            arr = json.loads(t)
        except json.JSONDecodeError as e:
            raise HTTPException(400, "JSON 格式的 Cookie 解析失败") from e
        out = {}
        for c in arr if isinstance(arr, list) else []:
            if not isinstance(c, dict):
                continue
            name, value = c.get("name"), c.get("value")
            domain = str(c.get("domain") or "")
            if name and value and ("bilibili" in domain or not domain):
                out[str(name)] = str(value)
        return out

    if "\t" in t:  # Netscape cookies.txt
        out = {}
        for raw in t.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and parts[5]:
                out[parts[5]] = parts[6]
        return out

    out = {}
    t = re.sub(r"^\s*cookie\s*:\s*", "", t, flags=re.I)  # 允许连 "Cookie:" 前缀一起粘
    for part in re.split(r"[;\n]", t):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip().strip('"')
        if k:
            out[k] = v
    return out


def to_netscape(cookies: dict[str, str]) -> str:
    """统一写成 BiliClient 认的 Netscape 格式（7 列 Tab 分隔）。"""
    expires = int(time.time()) + 180 * 86400
    lines = [
        "# Netscape HTTP Cookie File",
        "# 由 transNote 网页设置生成；仅保存在本机 secrets/cookies.txt",
    ]
    for name, value in cookies.items():
        lines.append(f".bilibili.com\tTRUE\t/\tTRUE\t{expires}\t{name}\t{value}")
    return "\n".join(lines) + "\n"


def write_secret(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass  # Windows 上权限位意义有限
    tmp.replace(path)


def verify_cookie(cfg: Config) -> dict:
    """调用 nav 接口确认 Cookie 是否真的登录了。"""
    from ..source.bili_api import BiliClient

    path = cfg.source.cookie.file
    if not path.is_file():
        return {"ok": False, "detail": "还没有保存 Cookie"}
    client = BiliClient(cookie_file=path, timeout=12)
    try:
        payload = client.get_json("https://api.bilibili.com/x/web-interface/nav")
    except TransNoteError as e:
        text = f"{e.message} {e}"
        if "-101" in text or "未登录" in text:
            return {"ok": False, "detail": "Cookie 未登录或已失效（请重新复制 SESSDATA）"}
        return {"ok": False, "detail": e.message}
    except Exception as e:  # 网络问题不该伪装成"Cookie 失效"
        return {"ok": False, "detail": f"{type(e).__name__}: {e}"}
    data = payload.get("data") or {}
    if data.get("isLogin"):
        return {"ok": True, "uname": data.get("uname") or "", "mid": data.get("mid")}
    return {"ok": False, "detail": "Cookie 未登录或已失效（请重新复制 SESSDATA）"}


def cookie_status(cfg: Config) -> dict:
    from ..source.bili_api import parse_netscape_cookies

    path = cfg.source.cookie.file
    if not path.is_file():
        return {"configured": False, "path": str(path), "names": [], "preview": "", "updated_at": None}
    cookies = parse_netscape_cookies(path)
    mtime = path.stat().st_mtime
    cached = _COOKIE_VERIFY_CACHE.get("result") if abs(_COOKIE_VERIFY_CACHE.get("mtime", 0) - mtime) < 0.01 else None
    return {
        "configured": bool(cookies),
        "path": str(path),
        "names": sorted(cookies),
        "preview": f"SESSDATA={_mask(cookies.get('SESSDATA', ''))}" if cookies.get("SESSDATA") else "",
        "updated_at": datetime.fromtimestamp(mtime).astimezone().strftime("%Y-%m-%d %H:%M"),
        "verify": cached,
    }


def llm_status(cfg: Config) -> dict:
    env_key = os.environ.get(cfg.llm.api_key_env)
    key = cfg.llm.api_key
    source = "env" if env_key and env_key.strip() else ("file" if key else None)
    return {
        "configured": bool(key),
        "source": source,
        "key_preview": _mask(key or ""),
        "model": cfg.llm.model,
        "base_url": cfg.llm.base_url,
        "path": str(cfg.llm.api_key_file) if cfg.llm.api_key_file else None,
        "env": cfg.llm.api_key_env,
    }


def verify_llm(base_url: str, key: str) -> dict:
    try:
        r = httpx.get(
            f"{base_url.rstrip('/')}/models",
            headers={"Authorization": f"Bearer {key}"},
            timeout=12,
        )
    except Exception as e:
        return {"ok": False, "detail": f"{type(e).__name__}: {e}"}
    if r.status_code == 200:
        items = (r.json() or {}).get("data") or []
        return {"ok": True, "detail": f"{len(items)} 个模型可用" if items else "密钥可用"}
    if r.status_code in (401, 403):
        return {"ok": False, "detail": f"密钥被拒绝（HTTP {r.status_code}）"}
    return {"ok": False, "detail": f"HTTP {r.status_code}: {r.text[:120]}"}


_EPISODE_LINE = re.compile(r"^\[(\d+)/(\d+)\] P(\d+)\s+(.+)$")
_COURSE_LINE = re.compile(r"^课程：(.+?)\s*｜")
_STAGE_DONE = re.compile(r"^\s*\[([a-z]+)\] 完成")
_PERCENT = re.compile(r"[（(](\d+)%[）)]")


def _log(msg: str) -> None:
    with _lock:
        _state["logs"].append(f"{datetime.now().strftime('%H:%M:%S')}  {msg}")
        line = msg.strip()

        m = _COURSE_LINE.match(line)
        if m:
            _state["course_title"] = m.group(1).strip()
            return

        m = _EPISODE_LINE.match(line)
        if m:
            _state["episode"] = {
                "index": int(m.group(1)),
                "total": int(m.group(2)),
                "idx": int(m.group(3)),
                "title": m.group(4).strip(),
            }
            _state["stages"] = {s: "pending" for s in STAGES}
            _state["stage_percent"] = 0
            _state["stage_label"] = ""
            return

        m = _STAGE_DONE.match(line)
        if m and m.group(1) in STAGE_LABELS:
            # 只标记完成，不再把进度拨到 100——那会让下一阶段刚开头就显示满格
            _state["stages"][m.group(1)] = "done"
            _state["stage_label"] = STAGE_LABELS[m.group(1)]


def _event(kind: str, payload: dict) -> None:
    """消费 runner 的结构化事件。

    以前界面状态完全靠正则解析日志（"^\\[1/185\\] P3 标题"），runner 改一句
    文案就静默失效。事件是主通道，_log 里的正则只作为兜底保留。
    """
    with _lock:
        if kind == "course":
            _state["course_title"] = str(payload.get("title") or "")
        elif kind == "episode_start":
            _state["episode"] = {
                "index": int(payload.get("index") or 0),
                "total": int(payload.get("total") or 0),
                "idx": int(payload.get("idx") or 0),
                "title": str(payload.get("title") or ""),
            }
            _state["stages"] = {s: "pending" for s in STAGES}
            _state["stage_percent"] = 0
            _state["stage_label"] = ""
        elif kind == "stage_done":
            stage = str(payload.get("stage") or "")
            if stage in STAGE_LABELS:
                _state["stages"][stage] = "done"
                _state["stage_label"] = STAGE_LABELS[stage]


def _progress(frac: float, msg: str) -> None:
    """把"课程级进度"反算成"单集进度"。

    runner 传上来的是 (第 i 集前的完成量 + 本集内比例) / 总集数，
    所以本集比例 = frac * total - (i-1)。
    这样只有一集时两条进度条天然一致，多集时也不会出现"刚开始就 100%"。
    """
    with _lock:
        _state["done"] = round(frac * 100)
        _state["course_percent"] = round(frac * 100)
        ep = _state["episode"]
        if ep and ep.get("total"):
            local = frac * ep["total"] - (ep["index"] - 1)
            _state["stage_percent"] = round(max(0.0, min(1.0, local)) * 100)
        else:
            _state["stage_percent"] = round(frac * 100)
        if not msg:
            return
        _state["logs"].append(f"{datetime.now().strftime('%H:%M:%S')}  · {msg}")
        if "已转写" in msg:
            _state["stage_label"] = "转写"
        elif any(k in msg for k in ("整理第", "审校", "规划", "撰写", "撰写第", "合并各段", "审校第")):
            _state["stage_label"] = "整理"
        elif msg.startswith("完成 ") and "/" in msg:
            _state["stages"] = {s: "done" for s in STAGES}


def _start(job: str, fn) -> None:
    with _lock:
        if _state["running"]:
            raise RuntimeError("已有任务在跑")
        _cancel.clear()
        _state["running"] = True
        _state["job"] = job
        _state["done"] = 0
        _state["course_percent"] = 0
        _state["course_title"] = ""
        _state["episode"] = None
        _state["stages"] = {s: "pending" for s in STAGES}
        _state["stage_percent"] = 0
        _state["stage_label"] = ""
        _state["logs"].clear()

    def runner() -> None:
        try:
            fn()
            _log("任务结束")
        except Exception as e:
            _log(f"✗ {type(e).__name__}: {e}")
        finally:
            with _lock:
                _state["running"] = False
                _state["done"] = 100
                _cancel.clear()

    threading.Thread(target=runner, daemon=True).start()


class GrabReq(BaseModel):
    url: str
    quality: str | None = None
    all_pages: bool = False
    p: str | None = None
    limit: int | None = None          # 只处理前 N 集
    from_stage: str | None = None     # 从某阶段起重跑（上游仍走缓存）
    subtitle_file: str | None = None  # 已上传字幕的服务端路径
    model: str | None = None
    jobs: int = 1
    timeout_s: float = 0
    force: bool = False               # 忽略缓存，全部阶段重跑
    # 高级选项：None = 沿用 config.yaml，非 None = 本次任务覆盖
    no_llm: bool | None = None          # 不用大模型（抽取式摘要）
    review_rounds: int | None = None    # 审校轮数 0–4（覆盖档位默认值）
    asr_device: str | None = None       # auto / cpu / cuda
    subtitle_lang: str | None = None    # zh / en / ja
    keep_audio: bool | None = None      # 保留 wav
    frames: bool | None = None          # 按需截图 + 视觉转文字
    timestamps: bool | None = None      # 笔记正文标时间
    raw_subtitle: bool | None = None    # 末尾附原始转写
    t2s: bool | None = None             # 繁转简


# 字幕语言预设：与 config.yaml 的 source.prefer_lang 优先级保持一致
LANG_PRESETS: dict[str, list[str]] = {
    "zh": ["zh-CN", "zh-Hans", "zh", "ai-zh"],
    "en": ["en-US", "en", "ai-en"],
    "ja": ["ja", "ai-ja"],
}


def _cfg_with_overrides(cfg: Config, req: GrabReq) -> Config:
    """把本次任务的选项叠加到配置上。未指定的项沿用配置文件。"""
    data = cfg.model_dump()
    data["base_dir"] = str(cfg.base_dir)

    def put(section: str, **fields: Any) -> None:
        data[section] = {**data[section], **fields}

    if req.quality:
        put("quality", profile=req.quality)
    if req.model:
        put("llm", model=req.model)
    if req.no_llm is not None:
        put("llm", enabled=not req.no_llm)
    if req.review_rounds is not None:
        # 审校轮数由档位提供默认值；这里的显式选择作为本次任务的覆盖
        q = dict(data["quality"])
        ov = dict(q.get("overrides") or {})
        ov["review_rounds"] = max(0, min(4, req.review_rounds))
        q["overrides"] = ov
        data["quality"] = q
    if req.asr_device:
        if req.asr_device not in {"auto", "cpu", "cuda"}:
            raise HTTPException(400, "asr_device 只能是 auto/cpu/cuda")
        put("asr", device=req.asr_device)
    if req.subtitle_lang:
        preset = LANG_PRESETS.get(req.subtitle_lang)
        if preset is None:
            raise HTTPException(400, "subtitle_lang 只能是 zh/en/ja")
        put("source", prefer_lang=preset)
    if req.keep_audio is not None:
        put("asr", keep_audio=req.keep_audio)
    if req.frames is not None:
        put("frames", enabled=req.frames)
    if req.timestamps is not None:
        put("render", timestamps=req.timestamps)
    if req.raw_subtitle is not None:
        put("render", include_raw_subtitle=req.raw_subtitle)
    if req.t2s is not None:
        put("normalize", t2s=req.t2s)

    try:
        new_cfg = Config(**data)
        _ = new_cfg.quality_spec  # 提前校验档位名/自定义档位/覆盖字段
        return new_cfg
    except Exception as e:  # 选项组合不合法时给出可读错误，而不是 500
        raise HTTPException(400, f"选项无效：{e}") from e


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return (_STATIC / "index.html").read_text(encoding="utf-8")


def _tier_payload(tier) -> dict:
    return {
        "key": tier.key,
        "label": tier.label,
        "tagline": tier.tagline,
        "builtin": tier.builtin,
        **tier.params,
    }


@app.get("/api/meta")
def meta() -> dict:
    cfg = _cfg()
    spec = cfg.quality_spec
    return {
        "tiers": [_tier_payload(t) for t in list_tiers(cfg.data_dir)],
        "model": cfg.llm.model,
        "host": cfg.app.host,
        "port": cfg.app.port,
        # 高级选项的默认值：前端用它初始化 + 「恢复默认」
        "defaults": {
            "quality": cfg.quality.profile,
            "no_llm": not cfg.llm.enabled,
            "review_rounds": spec.review_rounds,
            "asr_device": cfg.asr.device,
            "subtitle_lang": "zh",
            "keep_audio": cfg.asr.keep_audio,
            "frames": cfg.frames.enabled,
            "timestamps": cfg.render.timestamps,
            "raw_subtitle": cfg.render.include_raw_subtitle,
            "t2s": cfg.normalize.t2s,
            "jobs": 1,
            "timeout_s": 0,
        },
        "stages": STAGES,
    }


@app.get("/api/settings")
def get_settings() -> dict:
    cfg = _cfg()
    return {
        "cookie": cookie_status(cfg),
        "llm": llm_status(cfg),
        "paths": {
            "data_dir": str(cfg.data_dir),
            "export_dir": str(cfg.render.export_dir) if cfg.render.export_dir else None,
        },
    }


class CookieReq(BaseModel):
    cookie: str


@app.post("/api/settings/cookie")
def save_cookie(req: CookieReq) -> dict:
    """保存 Cookie 并立刻验证登录态。只接受 B 站相关 cookie。"""
    cfg = _cfg()
    cookies = parse_cookie_input(req.cookie)
    if not cookies.get(_COOKIE_REQUIRED):
        raise HTTPException(400, "缺少 SESSDATA：请复制完整的 Cookie（至少包含 SESSDATA）")
    if len(cookies.get(_COOKIE_REQUIRED, "")) < 8:
        raise HTTPException(400, "SESSDATA 看起来不完整，请重新复制")
    write_secret(cfg.source.cookie.file, to_netscape(cookies))
    result = verify_cookie(cfg)
    path = cfg.source.cookie.file
    _COOKIE_VERIFY_CACHE.update({"mtime": path.stat().st_mtime, "result": result})
    return {
        "ok": True,
        "saved": len(cookies),
        "verify": result,
        "status": cookie_status(cfg),
    }


@app.post("/api/settings/cookie/verify")
def check_cookie() -> dict:
    cfg = _cfg()
    result = verify_cookie(cfg)
    path = cfg.source.cookie.file
    if path.is_file():
        _COOKIE_VERIFY_CACHE.update({"mtime": path.stat().st_mtime, "result": result})
    return {"ok": True, "verify": result, "status": cookie_status(cfg)}


@app.delete("/api/settings/cookie")
def clear_cookie() -> dict:
    cfg = _cfg()
    cfg.source.cookie.file.unlink(missing_ok=True)
    _COOKIE_VERIFY_CACHE.update({"mtime": 0.0, "result": None})
    return {"ok": True, "status": cookie_status(cfg)}


class LlmKeyReq(BaseModel):
    api_key: str


@app.post("/api/settings/llm")
def save_llm_key(req: LlmKeyReq) -> dict:
    """保存 API Key，并做一次连通性测试（失败也会保存，由用户决定是否保留）。"""
    cfg = _cfg()
    key = (req.api_key or "").strip()
    if len(key) < 8:
        raise HTTPException(400, "API Key 看起来不完整")
    if not cfg.llm.api_key_file:
        raise HTTPException(400, "配置文件没有设置 llm.api_key_file，无法保存")
    write_secret(cfg.llm.api_key_file, key)
    test = verify_llm(cfg.llm.base_url, key)
    warning = None
    if os.environ.get(cfg.llm.api_key_env, "").strip():
        warning = f"环境变量 {cfg.llm.api_key_env} 优先于文件，本次仍会使用环境变量里的 Key"
    return {"ok": True, "test": test, "warning": warning, "status": llm_status(cfg)}


@app.post("/api/settings/llm/test")
def test_llm_key() -> dict:
    cfg = _cfg()
    key = cfg.llm.api_key
    if not key:
        return {"ok": False, "detail": "还没有配置 API Key"}
    return {"ok": True, "test": verify_llm(cfg.llm.base_url, key)}


@app.delete("/api/settings/llm")
def clear_llm_key() -> dict:
    cfg = _cfg()
    if cfg.llm.api_key_file:
        cfg.llm.api_key_file.unlink(missing_ok=True)
    warning = None
    if os.environ.get(cfg.llm.api_key_env, "").strip():
        warning = f"环境变量 {cfg.llm.api_key_env} 仍在生效，清除文件不会关闭大模型"
    return {"ok": True, "warning": warning, "status": llm_status(cfg)}


class TierReq(BaseModel):
    label: str = "自定义"
    asr_model: str = "small"
    fill_gaps: bool = True
    window_ms: int = 600_000
    review_rounds: int = 2
    review_threshold: int = 80


@app.post("/api/tiers/custom")
def save_tier(req: TierReq) -> dict:
    """保存自定义档位。参数会逐项校验，保存后可直接在滑块里使用。"""
    cfg = _cfg()
    try:
        tier = save_custom_tier(cfg.data_dir, req.model_dump())
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "tier": _tier_payload(tier)}


@app.delete("/api/tiers/custom")
def remove_tier() -> dict:
    delete_custom_tier(_cfg().data_dir)
    return {"ok": True}


class SubtitleUpload(BaseModel):
    name: str
    text: str


@app.post("/api/subtitle")
def upload_subtitle(req: SubtitleUpload) -> dict:
    """接收网页选的字幕文件内容，落到 data/uploads 供本次任务使用。"""
    cfg = _cfg()
    if len(req.text) > 5_000_000:
        raise HTTPException(400, "字幕文件过大（上限 5MB）")
    suffix = Path(req.name).suffix.lower()
    if suffix not in {".srt", ".json"}:
        raise HTTPException(400, "只支持 .srt / .json 字幕")
    stem = re.sub(r"[^\w\-.\u4e00-\u9fff]", "_", Path(req.name).stem)[:40] or "subtitle"
    dest = cfg.data_dir / "uploads" / f"{int(time.time())}_{stem}{suffix}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(req.text, encoding="utf-8")
    return {"ok": True, "path": str(dest), "name": Path(req.name).name}


def _upload_path(cfg: Config, raw: str | None) -> Path | None:
    if not raw:
        return None
    p = Path(raw).resolve()
    root = (cfg.data_dir / "uploads").resolve()
    if not p.is_file() or not p.is_relative_to(root):
        raise HTTPException(400, "字幕文件无效，请重新上传")
    return p


@app.get("/api/status")
def api_status() -> list[dict]:
    return course_status(_cfg())


@app.get("/api/running")
def running() -> dict:
    with _lock:
        return {
            "running": _state["running"],
            "cancelling": _cancel.is_set(),
            "job": _state["job"],
            "done": _state["done"],
            "course_percent": _state["course_percent"],
            "course_title": _state["course_title"],
            "episode": _state["episode"],
            "stages": dict(_state["stages"]),
            "stage_percent": _state["stage_percent"],
            "stage_label": _state["stage_label"],
            "stage_labels": STAGE_LABELS,
            "logs": list(_state["logs"])[-80:],
        }


@app.post("/api/grab")
def grab(req: GrabReq) -> dict:
    cfg = _cfg_with_overrides(_cfg(), req)

    only = None
    if req.p:
        try:
            only = [int(x) for x in req.p.replace("，", ",").split(",") if x.strip()]
        except ValueError as e:
            raise HTTPException(400, "--p 格式错误") from e
        if any(i < 1 for i in only):
            raise HTTPException(400, "--p 必须是从 1 开始的集数")

    if req.from_stage and req.from_stage not in STAGES:
        raise HTTPException(400, f"未知阶段：{req.from_stage}")
    sub_file = _upload_path(cfg, req.subtitle_file)
    limit = max(1, req.limit) if req.limit else None

    cfg_final = cfg
    jobs = max(1, min(4, req.jobs or 1))
    timeout_s = max(0.0, req.timeout_s or 0.0)

    def job() -> None:
        _log(f"开始：{req.url}")
        _log(
            f"选项：{cfg_final.quality.profile} · {cfg_final.llm.model}"
            f" · 审校 {cfg_final.quality_spec.review_rounds} 轮"
            f" · 设备 {cfg_final.asr.device}"
            f" · 时间戳 {'开' if cfg_final.render.timestamps else '关'}"
            + (" · 抽取式（不用大模型）" if not cfg_final.llm.enabled else "")
            + (" · 忽略缓存重跑" if req.force else "")
            + (f" · 前 {limit} 集" if limit else "")
            + (f" · 从 {req.from_stage} 起重跑" if req.from_stage else "")
            + (f" · 手动字幕 {sub_file.name}" if sub_file else "")
        )
        report = run_course(
            cfg_final,
            req.url,
            only=only,
            limit=limit,
            subtitle_file=sub_file,
            from_stage=req.from_stage,
            all_pages=req.all_pages,
            jobs=jobs,
            timeout_s=timeout_s,
            force=req.force,
            should_stop=_cancel.is_set,
            on_event=_event,
            log=_log,
            progress=_progress,
        )
        stopped = sum(1 for r in report.results if r.status == "cancelled")
        if stopped:
            _log(f"已停止：{stopped} 集中断（旧笔记/进度保留），本次完成 {report.done}/{len(report.results)}")
        else:
            _log(f"完成 {report.done}/{len(report.results)}")
        for r in report.failed:
            _log(f"✗ P{r.idx} {r.error}")

    try:
        _start(req.url, job)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True}


@app.post("/api/cancel")
def cancel() -> dict:
    """请求停止：当前阶段/单集收尾后不再继续，已完成的产物保留。"""
    with _lock:
        if not _state["running"]:
            return {"ok": False, "detail": "没有在跑的任务"}
        _cancel.set()
    _log("已请求停止：当前单集收尾后不再继续（产物保留，可续跑）")
    return {"ok": True}


class RetryReq(BaseModel):
    course_id: str
    idxs: list[int] | None = None   # 指定要重跑的单集；None = 全部失败项


@app.post("/api/retry")
def retry(req: RetryReq) -> dict:
    cfg = _cfg()
    rows = course_status(cfg)
    row = next((r for r in rows if r["course_id"] == req.course_id), None)
    if row is None:
        raise HTTPException(404, "课程不存在")
    failed = {f["idx"] for f in row["failed"]}
    if req.idxs:
        idxs = sorted(set(req.idxs))
        unknown = [i for i in idxs if i not in failed]
        if unknown:
            raise HTTPException(400, f"这些单集不在失败列表里：{unknown}")
    else:
        if not failed:
            raise HTTPException(400, "没有失败项")
        idxs = sorted(failed)
    url = row["source_url"]

    def job() -> None:
        _log(f"重试 {len(idxs)} 个分集：{idxs}")
        run_course(
            cfg, url, only=idxs, should_stop=_cancel.is_set,
            on_event=_event, log=_log, progress=_progress,
        )

    try:
        _start("重试", job)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True, "count": len(idxs)}


@app.get("/api/peek")
def peek(url: str) -> dict:
    """解析链接，告诉用户这个链接是什么、不指定单集时会处理几集。"""
    from ..source.bili_api import BiliClient
    from ..source.resolve import build_course, parse_target, resolve_cid_from_web

    try:
        target = parse_target(url)
        client = BiliClient(timeout=10)
        course = build_course(client, url, target)
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}
    n = len(course.pages)
    from_history = None
    if target.page:
        scope = f"链接指定了第 {target.page} 集，只处理这一集"
        count = 1
    elif target.cid:
        hit = [p.page for p in course.pages if p.cid == target.cid]
        if hit:
            scope = f"链接的 cid={target.cid} 对应第 {hit[0]} 集，只处理这一集"
            count = 1
        else:
            scope = f"⚠ 链接的 cid={target.cid} 不在分集列表中，将处理全部 {n} 集"
            count = n
    else:
        # 链接不带集数：先读网页服务端渲染的当前集（分享链接也能解析出来，无需登录）
        cid, _ = resolve_cid_from_web(url)
        hit = [p.page for p in course.pages if cid and p.cid == cid]
        if hit:
            from_history = hit[0]
            scope = f"链接未带分集参数，从网页定位到第 {hit[0]} 集"
            count = 1
        else:
            hist = client.history_for_bvid(course.bvid) if client.has_cookie else None
            hit2 = [p.page for p in course.pages if hist and p.cid == hist.get("cid")]
            if hit2:
                from_history = hit2[0]
                scope = f"链接未带分集参数，按你的观看历史定位到第 {hit2[0]} 集"
                count = 1
            else:
                scope = f"⚠ 链接未带分集参数（?p= / ?cid=），将处理全部 {n} 集"
                if n > 1:
                    scope += "；只想要某一集：在下方「指定单集」填集数"
                count = n
    return {
        "ok": True,
        "title": course.title,
        "up": course.up_name,
        "structure": course.structure,
        "total": n,
        "scope": scope,
        "count": count,
        "from_history": from_history,
    }


@app.get("/api/episodes")
def episodes(course_id: str) -> list[dict]:
    """列出某个合集的全部单集，供界面点选预览。"""
    from ..store.db import Database

    course_id = _safe_course_id(course_id)
    cfg = _cfg()
    db = Database(cfg.data_dir / "transnote.db")
    try:
        rows = db.list_episodes(course_id)
    finally:
        db.close()
    out = []
    for e in rows:
        note = cfg.data_dir / "courses" / course_id / "episodes" / f"p{e['idx']:03d}" / "note.md"
        out.append(
            {
                "idx": e["idx"],
                "title": e["title"],
                "page_url": e["page_url"],
                "done": e["status"] == "done",
                "has_note": note.is_file(),
            }
        )
    return out


@app.get("/api/note", response_class=PlainTextResponse)
def note(course_id: str, idx: int) -> str:
    course_id = _safe_course_id(course_id)
    cfg = _cfg()
    p = cfg.data_dir / "courses" / course_id / "episodes" / f"p{idx:03d}" / "note.md"
    if not p.is_file():
        raise HTTPException(404, "笔记不存在")
    return p.read_text(encoding="utf-8")


@app.get("/api/export/docx")
def export_docx(course_id: str) -> FileResponse:
    """把整个课程的笔记合并成一份 docx 下载。"""
    from ..render.markdown import course_folder_name

    course_id = _safe_course_id(course_id)
    cfg = _cfg()
    rows = course_status(cfg)
    row = next((r for r in rows if r["course_id"] == course_id), None)
    if row is None:
        raise HTTPException(404, "课程不存在")
    if not cfg.render.export_dir:
        raise HTTPException(400, "配置里没有 render.export_dir")
    folder = course_folder_name(row["title"], row["course_id"])
    base = Path(cfg.render.export_dir) / folder
    files = sorted(base.glob("[0-9][0-9][0-9]-*.md"))
    if not files:
        raise HTTPException(404, "这门课还没有生成笔记")
    items = [(f.stem.split("-", 1)[-1], f.read_text(encoding="utf-8"), f.parent) for f in files]
    out = cfg.data_dir / "exports" / f"{folder}.docx"
    try:
        from ..export.docx import merge_to_docx

        merge_to_docx(items, out, course_title=row["title"])
    except RuntimeError as e:
        raise HTTPException(400, str(e)) from e
    return FileResponse(
        out,
        filename=f"{folder}.docx",
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


@app.get("/api/frame")
def frame(course_id: str, idx: int, name: str) -> FileResponse:
    """笔记预览用：返回某一集的截图，拒绝路径穿越。"""
    course_id = _safe_course_id(course_id)
    cfg = _cfg()
    if Path(name).name != name:
        raise HTTPException(400, "非法文件名")
    p = (
        cfg.data_dir / "courses" / course_id / "episodes"
        / f"p{idx:03d}" / "frames" / name
    )
    if not p.is_file():
        raise HTTPException(404, "截图不存在")
    return FileResponse(p, media_type="image/jpeg")


@app.get("/api/models")
def list_models() -> dict:
    """从当前 API Key 自动拉取可用模型，供网页下拉选择。"""
    cfg = _cfg()
    key = cfg.llm.api_key
    if not key:
        return {"ok": False, "error": "未配置 API Key（设置里可粘贴）"}
    try:
        r = httpx.get(
            f"{cfg.llm.base_url.rstrip('/')}/models",
            headers={"Authorization": f"Bearer {key}"},
            timeout=15,
        )
        r.raise_for_status()
        items = (r.json() or {}).get("data") or []
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}
    models = []
    for m in items:
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        mods = list(m.get("input_modalities") or [])
        models.append(
            {
                "id": mid,
                "name": str(m.get("name") or mid),
                "input_modalities": mods,
                "context_window": int(m.get("context_window") or 0),
                "max_output_tokens": int(m.get("max_output_tokens") or 0),
            }
        )
    return {"ok": True, "models": models, "current": cfg.llm.model}


@app.get("/api/health")
def health() -> JSONResponse:
    return JSONResponse({"ok": True})
