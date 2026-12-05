"""本地 Web 界面（M3 第一批）。

刻意做成单进程：FastAPI 同时提供 API 与静态页，前端用原生 HTML/CSS/JS，
不需要 npm 构建。绑定 127.0.0.1，无鉴权——这是给自己用的本机工具；
因此用 Host/Origin 白名单挡住 DNS rebinding 和跨站写请求。

任务在后台线程跑；同一时刻只允许一个课程任务，课程内可按 worker 数并发处理分集。
前端靠轮询 /api/running 与 /api/status 看进度，比 SSE 简单且足够。
"""

from __future__ import annotations

import base64
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import statistics
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import httpx
import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from ..config import WEB_SETTINGS_FILE, Config, config_path
from ..errors import TransNoteError
from ..pipeline.progress import stage_priors
from ..pipeline.runner import STAGES, run_course
from ..pipeline.runner import status as course_status
from ..quality import delete_custom_tier, list_tiers, save_custom_tier
from ..summarize.author import STRICT_REVIEW_TYPES
from ..util.pages import EpisodeSpecError, parse_episode_spec
from .maintenance import (
    data_usage,
    move_to_trash,
    new_trash_dir,
    purge_trash_entry,
    restore_files,
    scan_orphans,
    trash_payload,
)
from .runtime import RunState, TaskBusy, TaskRuntime

_STATIC = Path(__file__).parent / "static"
_ONBOARDING_FILE = "onboarding.json"
# Web 端并发上限：实测 ASR 重负载下 2 个 worker 更稳；有字幕且开启取帧时
# 3 个 worker 能重叠取帧/视觉调用，速度更好。默认仍为 1，让用户按课程选择。
MAX_JOBS = 3


@asynccontextmanager
async def _lifespan(_app):
    """把旧 notes/docx 目录迁到带 hash 的新目录名；失败不阻断启动。"""
    cfg = _cfg()
    try:
        from ..render.markdown import migrate_note_folders

        migrate_note_folders(cfg)
    except Exception:
        pass
    try:
        from ..store.db import Database

        db = Database(cfg.data_dir / "transnote.db")
        try:
            db.fail_stale_runs()
        finally:
            db.close()
    except Exception:
        pass
    yield


app = FastAPI(
    title="transNote",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=_lifespan,
)
app.mount("/static", StaticFiles(directory=_STATIC), name="static")
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
if "pytest" in sys.modules:
    # TestClient 默认用 http://testserver；只在测试进程里放行，生产服务
    # 不会因为某个攻击者把 DNS 指向 127.0.0.1 的 "testserver" 域名而破防。
    _LOCAL_HOSTS.add("testserver")
# 课程 ID 只会是 bvid（BVxxx）或内部拼接 id。它会被拼进产物路径，
# 所以必须挡住 "/"、"\"、".."——否则 /api/note?course_id=../../ 就能读任意文件。
_COURSE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _safe_course_id(course_id: str) -> str:
    if not _COURSE_ID.match(course_id or ""):
        raise HTTPException(400, "课程 ID 不合法")
    return course_id


def _host_name(host_header: str) -> str:
    """取 Host/Origin 里的主机名（去掉端口、IPv6 方括号，统一小写）。"""
    raw = (host_header or "").strip()
    if not raw:
        return ""
    try:
        return (urlsplit(f"//{raw}").hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


def _host_allowed(host_header: str, cfg_getter) -> bool:
    """Host 白名单：挡住 DNS rebinding 读取本地数据。

    默认只认回环地址和测试客户端。`allow_lan: true` 时额外放行 IP 字面量
    （局域网直接用 192.168.x.x 访问），但仍拒绝任意域名——那正是 rebinding
    的入口。配置里显式写的 host 也放行，便于绑定机器名/IP。
    """
    name = _host_name(host_header)
    if not name:
        return False
    if name in _LOCAL_HOSTS:
        return True
    try:
        cfg = cfg_getter()
        configured = _host_name(getattr(cfg.app, "host", "") or "")
    except Exception:
        return False
    if configured and configured not in {"0.0.0.0", "::"} and name == configured:
        return True
    if getattr(cfg.app, "allow_lan", False):
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            pass
    return False


def _origin_allowed(origin: str, host_header: str) -> bool:
    """写请求的 Origin 必须与当前 Host 同源（含端口）。"""
    if not origin:
        return True
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    host_raw = (host_header or "").strip().lower()
    if not host_raw:
        return False
    if parsed.netloc.lower() == host_raw:
        return True
    host_name = _host_name(host_raw)
    try:
        host_parsed = urlsplit(f"//{host_raw}")
        host_port = host_parsed.port or (443 if parsed.scheme == "https" else 80)
        origin_port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False
    return bool(host_name) and parsed.hostname == host_name and origin_port == host_port


@app.middleware("http")
async def _reject_cross_origin_writes(request, call_next):
    """只接受本机页面的写请求。

    这个服务无鉴权，任何网页都能往 127.0.0.1:8765 发 POST：
    设置接口能改 Cookie/API Key，必须挡住跨站请求（含 DNS rebinding）。
    curl / 脚本不带 Origin 时照常放行。
    """
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        site = (request.headers.get("sec-fetch-site") or "").lower()
        if site == "cross-site":
            return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
        if origin and not _origin_allowed(origin, request.headers.get("host", "")):
            return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def _check_host(request, call_next):
    """校验 Host，挡住 DNS rebinding 的 GET 读取（写请求另有 Origin 检查）。

    后定义 → Starlette 里更靠外层，Host 检查对静态页和 API 都生效。
    """
    host = request.headers.get("host", "")
    is_test_client = bool(request.client and request.client.host == "testclient")
    if not _host_allowed(host, _cfg) and not (is_test_client and _host_name(host) == "testserver"):
        return JSONResponse({"detail": "Host 不被允许"}, status_code=403)
    return await call_next(request)


_state = RunState()
_lock = _state.lock
# 同一时间只允许一个 docx 合并：写的是同一个目标文件，并发会互相写坏。
_export_lock = threading.Lock()
# 停止请求：只置标志，由 runner 在阶段/分集间隙收尾，避免硬杀线程留下半截文件
_cancel = _state.cancel


_cfg_lock = threading.Lock()
_write_lock = threading.Lock()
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


_BILI_COOKIE_DOMAINS = ("bilibili.com", "bilibili.tv", "b23.tv")


def _is_bili_cookie_domain(domain: str) -> bool:
    """只接受 B 站域及其子域，避免外站 Cookie 被保存后发给 B 站。"""
    d = (domain or "").strip().lower().lstrip(".")
    return any(d == root or d.endswith("." + root) for root in _BILI_COOKIE_DOMAINS)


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
            if name and value and (_is_bili_cookie_domain(domain) or not domain):
                out[str(name)] = str(value)
        return out

    if "\t" in t:  # Netscape cookies.txt
        out = {}
        for raw in t.splitlines():
            line = raw.strip()
            if line.startswith("#HttpOnly_"):
                # 这是格式的一部分，不是注释；B 站的 SESSDATA 常带 HttpOnly。
                line = line[len("#HttpOnly_") :]
            elif not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            domain, name, value = parts[0].strip(), parts[5].strip(), parts[6].strip()
            if name and _is_bili_cookie_domain(domain):
                out[name] = value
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


def _atomic_write_text(path: Path, text: str) -> None:
    """同一目录内用唯一临时文件原子替换，双击保存不会写同一个 .tmp。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _write_lock:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def write_secret(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(path, text)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass  # Windows 上权限位意义有限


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
            return {"ok": False, "detail": "Cookie 未登录或已失效（推荐在设置页扫码重新登录）"}
        return {"ok": False, "detail": e.message}
    except Exception as e:  # 网络问题不该伪装成"Cookie 失效"
        return {"ok": False, "detail": f"{type(e).__name__}: {e}"}
    data = payload.get("data") or {}
    if data.get("isLogin"):
        return {"ok": True, "uname": data.get("uname") or "", "mid": data.get("mid")}
    return {"ok": False, "detail": "Cookie 未登录或已失效（推荐在设置页扫码重新登录）"}


def cookie_status(cfg: Config) -> dict:
    from ..source.bili_api import parse_netscape_cookies

    path = cfg.source.cookie.file
    if not path.is_file():
        return {
            "configured": False,
            "path": str(path),
            "names": [],
            "preview": "",
            "updated_at": None,
            "verify": None,
        }
    cookies = parse_netscape_cookies(path)
    mtime = path.stat().st_mtime
    cached = (
        _COOKIE_VERIFY_CACHE.get("result")
        if abs(_COOKIE_VERIFY_CACHE.get("mtime", 0) - mtime) < 0.01
        else None
    )
    return {
        "configured": bool(cookies),
        "path": str(path),
        "names": sorted(cookies),
        "preview": f"SESSDATA={_mask(cookies.get('SESSDATA', ''))}" if cookies.get("SESSDATA") else "",
        "updated_at": datetime.fromtimestamp(mtime).astimezone().strftime("%Y-%m-%d %H:%M"),
        "verify": cached,
    }


def _with_preset(cfg: Config, preset: str | None) -> Config:
    """按请求切换 LLM preset；非法名字返回 400，而不是 500。"""
    if not preset:
        return cfg
    try:
        return cfg.with_llm_preset(preset)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


def llm_status(cfg: Config, preset: str | None = None) -> dict:
    resolved = _with_preset(cfg, preset or cfg.llm.active_preset)
    env_key = os.environ.get(resolved.llm.api_key_env)
    key = resolved.llm.api_key
    source = "env" if env_key and env_key.strip() else ("file" if key else None)
    active = resolved.llm.active_preset or ""
    label = ""
    if active and active in resolved.llm.presets:
        label = resolved.llm.presets[active].label or active
    return {
        "configured": bool(key),
        "source": source,
        "key_preview": _mask(key or ""),
        "preset": active,
        "label": label,
        "model": resolved.llm.model,
        "base_url": resolved.llm.base_url,
        "path": str(resolved.llm.api_key_file) if resolved.llm.api_key_file else None,
        "env": resolved.llm.api_key_env,
    }


def verify_llm(base_url: str, key: str) -> dict:
    try:
        r = httpx.get(
            f"{base_url.rstrip('/')}/models",
            headers={
                "Authorization": f"Bearer {key}",
                "User-Agent": "transNote/0.1",
            },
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


def _cuda_ok() -> bool:
    try:
        from ..asr.faster_whisper import cuda_status

        return bool(cuda_status()[0])
    except Exception:
        return False


def _asr_speed(cfg: Config, model: str | None = None) -> float:
    """本机实测的转写速度（音频秒 / 耗时秒），**按当前设备取**。

    以前取所有设备里的最大值：在 GPU 上跑过 20× 之后，改用 CPU 跑也会按 20× 估，
    转写阶段的先验耗时直接差 8 倍。现在先按 device 精确匹配，匹配不到取中位数。
    """
    try:
        from ..store.db import Database

        prefix = f"asr_speed:{cfg.asr.provider}:{model or cfg.quality_spec.asr_model}:"
        db = Database(cfg.data_dir / "transnote.db")
        try:
            rows = db.conn.execute(
                "SELECT key, value FROM metrics WHERE key LIKE ?", (prefix + "%",)
            ).fetchall()
        finally:
            db.close()
        by_device = {str(r["key"]).rsplit(":", 1)[-1]: float(r["value"]) for r in rows if r["value"]}
        if not by_device:
            return 8.0
        device = cfg.asr.device
        if device == "auto":
            device = "cuda" if _cuda_ok() else "cpu"
        if device in by_device:
            return by_device[device]
        return statistics.median(by_device.values())
    except Exception:
        return 8.0


def _priors_for(duration_ms: int) -> dict[str, float]:
    """按**本次任务生效的配置**给七个阶段估耗时。

    注意不能直接用 `_cfg()`：高级选项（--frames / 换模型 / 关大模型）只作用于
    这一次任务，写回不了配置文件。实跑开启按需截图时，先验仍按 frames=0.2s 算，
    结果 frames 阶段一起跑就显示 97% 并停住 14 秒。
    """
    try:
        cfg = _state.run_cfg or _cfg()
        return stage_priors(
            duration_ms,
            asr_speed=_asr_speed(cfg, _state.profile_asr_model),
            frames=cfg.frames.enabled,
            llm=cfg.llm.enabled and bool(cfg.llm.api_key),
        )
    except Exception:
        return stage_priors(duration_ms)


_runtime = TaskRuntime(
    state=_state,
    cfg_loader=_cfg,
    # 用 lambda 而不是直接绑定函数：测试会 monkeypatch `_priors_for`，
    # 取实时引用才能让测试固定先验真正生效。
    priors_for=lambda ms: _priors_for(ms),
)
_log = _runtime.log
_event = _runtime.event
_progress = _runtime.progress
_episode_progress = _runtime.episode_progress
_start = _runtime.start


class GrabReq(BaseModel):
    url: str
    quality: str | None = None
    all_pages: bool = False
    p: str | None = None
    limit: int | None = None  # 只处理前 N 集
    from_stage: str | None = None  # 从某阶段起重跑（上游仍走缓存）
    subtitle_file: str | None = None  # 已上传字幕的服务端路径
    model: str | None = None
    llm_preset: str | None = None  # opencode / deepseek；None = 配置里的 active
    course_profile: str = "auto"  # auto/programming/math/language/general/none
    jobs: int = 1
    timeout_s: float = 0
    force: bool = False  # 忽略缓存，全部阶段重跑
    # 高级选项：None = 沿用 config.yaml，非 None = 本次任务覆盖
    no_llm: bool | None = None  # 不用大模型（抽取式摘要）
    review_rounds: int | None = None  # 审校轮数 0–4（覆盖档位默认值）
    asr_device: str | None = None  # auto / cpu / cuda
    subtitle_lang: str | None = None  # zh / en / ja
    keep_audio: bool | None = None  # 保留 wav
    frames: bool | None = None  # 按需截图 + 视觉转文字
    factcheck: bool | None = None  # claim 级事实核查
    frames_max: int | None = None  # 单集最多取几帧
    frames_steps: int | None = None  # 取帧循环最多几轮
    vision_concurrency: int | None = None  # 视觉转文字并发数 1–4
    frame_appendix: bool | None = None  # 文末是否附「画面摘录」
    inline_frames: bool | None = None  # 是否允许正文内联截图
    emoji: bool | None = None  # 标题前是否带 emoji
    reasoning_effort: str | None = None  # 思考强度 low/medium/high
    asr_model: str | None = None  # 转写模型（覆盖档位默认）
    glossary: str | None = None  # 手动术语表：进 asr.initial_prompt
    glossary_mode: str | None = None  # off/title/subtitle/title+subtitle
    timestamps: bool | None = None  # 笔记正文标时间
    raw_subtitle: bool | None = None  # 末尾附原始转写
    t2s: bool | None = None  # 繁转简


# 字幕语言预设：与 config.yaml 的 source.prefer_lang 优先级保持一致
LANG_PRESETS: dict[str, list[str]] = {
    "zh": ["zh-CN", "zh-Hans", "zh", "ai-zh"],
    "en": ["en-US", "en", "ai-en"],
    "ja": ["ja", "ai-ja"],
}


def _cfg_with_overrides(cfg: Config, req: GrabReq) -> Config:
    """把本次任务的选项叠加到配置上。未指定的项沿用配置文件。"""
    # 先切供应商 preset，再叠显式选项：用户手改的模型/术语表必须赢过预设。
    cfg = _with_preset(cfg, req.llm_preset)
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
    if req.frames_max is not None:
        put("frames", max_per_episode=max(1, min(60, req.frames_max)))
    if req.frames_steps is not None:
        put("frames", agent_max_steps=max(1, min(24, req.frames_steps)))
    if req.vision_concurrency is not None:
        put("frames", vision_concurrency=max(1, min(4, req.vision_concurrency)))
    if req.factcheck is not None:
        put("factcheck", enabled=req.factcheck)
    if req.frame_appendix is not None:
        put("render", frame_appendix=req.frame_appendix)
    if req.inline_frames is not None:
        put("render", inline_frames=req.inline_frames)
    if req.emoji is not None:
        put("render", emoji_headings=req.emoji)
    if req.reasoning_effort:
        if req.reasoning_effort not in {"low", "medium", "high"}:
            raise HTTPException(400, "reasoning_effort 只能是 low/medium/high")
        put("llm", reasoning_effort=req.reasoning_effort)
    if req.asr_model:
        if req.asr_model not in {"tiny", "base", "small", "medium", "large-v3"}:
            raise HTTPException(400, "asr_model 只能是 tiny/base/small/medium/large-v3")
        q = dict(data["quality"])
        ov = dict(q.get("overrides") or {})
        ov["asr_model"] = req.asr_model
        q["overrides"] = ov
        data["quality"] = q
    if req.glossary:
        put("asr", initial_prompt=req.glossary.strip()[:500])
    if req.glossary_mode:
        if req.glossary_mode not in {"off", "title", "subtitle", "title+subtitle"}:
            raise HTTPException(400, "glossary_mode 只能是 off/title/subtitle/title+subtitle")
        put("asr", glossary_mode=req.glossary_mode)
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


def _asr_meta() -> dict:
    """报告本机转写环境：引擎、CUDA、已缓存模型，供网页标注选项。"""
    from importlib.util import find_spec

    info: dict[str, Any] = {
        "engine": "faster-whisper",
        "engine_available": find_spec("faster_whisper") is not None,
        "cuda": {"ok": False, "detail": "尚未检测"},
        "models": [],
        "cache_dir": "",
        "cache_dirs": [],
    }
    try:
        from ..asr.faster_whisper import cuda_status

        ok, detail = cuda_status()
        info["cuda"] = {"ok": bool(ok), "detail": detail}
    except Exception as e:  # 缺少 ctranslate2 等
        info["cuda"] = {"ok": False, "detail": f"检测失败：{type(e).__name__}: {e}"}
    try:
        from ..asr.faster_whisper import model_cache_status

        info.update(model_cache_status())
    except Exception as e:
        info["cache_error"] = f"{type(e).__name__}: {e}"
    return info


@app.get("/api/meta")
def meta() -> dict:
    cfg = _cfg()
    spec = cfg.quality_spec
    presets = [
        {
            "key": name,
            "label": preset.label or name,
            "model": preset.model,
            "base_url": preset.base_url,
        }
        for name, preset in cfg.llm.presets.items()
    ]
    from ..course_profile import PROFILES

    course_profiles = [
        {
            "key": key,
            "label": p.label,
            "asr_model": p.asr_model,
            "reasoning_effort": p.reasoning_effort,
        }
        for key, p in PROFILES.items()
    ]
    return {
        "tiers": [_tier_payload(t) for t in list_tiers(cfg.data_dir)],
        "model": cfg.llm.model,
        "llm_preset": cfg.llm.active_preset or "",
        "glossary": cfg.asr.initial_prompt or "",
        "llm_presets": presets,
        "course_profiles": course_profiles,
        "asr": _asr_meta(),
        "cookie": cookie_status(cfg),
        "host": cfg.app.host,
        "port": cfg.app.port,
        "max_jobs": MAX_JOBS,
        "onboarding_done": _onboarding_state(cfg)["done"],
        # 高级选项的默认值：前端用它初始化 + 「恢复默认」
        "defaults": {
            "quality": cfg.quality.profile,
            "llm_preset": cfg.llm.active_preset or "",
            "glossary": cfg.asr.initial_prompt or "",
            "course_profile": "auto",
            "no_llm": not cfg.llm.enabled,
            "review_rounds": spec.review_rounds,
            "asr_device": cfg.asr.device,
            "subtitle_lang": "zh",
            "keep_audio": cfg.asr.keep_audio,
            "frames": cfg.frames.enabled,
            "factcheck": cfg.factcheck.enabled,
            "frames_max": cfg.frames.max_per_episode,
            "frames_steps": cfg.frames.agent_max_steps,
            "vision_concurrency": cfg.frames.vision_concurrency,
            "frame_appendix": cfg.render.frame_appendix,
            "inline_frames": cfg.render.inline_frames,
            "emoji": cfg.render.emoji_headings,
            "reasoning_effort": cfg.llm.reasoning_effort or "",
            "asr_model": "",
            "glossary_mode": cfg.asr.glossary_mode,
            "timestamps": cfg.render.timestamps,
            "raw_subtitle": cfg.render.include_raw_subtitle,
            "t2s": cfg.normalize.t2s,
            "jobs": 1,
            "timeout_s": 0,
        },
        "stages": STAGES,
    }


def _web_settings_path(cfg: Config) -> Path:
    return Path(cfg.data_dir) / WEB_SETTINGS_FILE


def _onboarding_path(cfg: Config) -> Path:
    return Path(cfg.data_dir) / _ONBOARDING_FILE


def _onboarding_state(cfg: Config) -> dict:
    """读取首次启动向导状态；坏文件按未完成处理，不影响主流程。"""
    path = _onboarding_path(cfg)
    if not path.is_file():
        return {"done": False, "completed_at": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"done": False, "completed_at": None}
    if not isinstance(data, dict):
        return {"done": False, "completed_at": None}
    return {
        "done": bool(data.get("done")),
        "completed_at": data.get("completed_at") or None,
    }


def _write_onboarding(cfg: Config, state: dict) -> None:
    _atomic_write_text(
        _onboarding_path(cfg),
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
    )


def _read_web_settings(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise HTTPException(400, f"网页设置文件不是合法 YAML：{e}") from e
    if not isinstance(data, dict):
        raise HTTPException(400, "网页设置文件顶层必须是映射")
    return data


def _processing_payload(cfg: Config) -> dict:
    path = _web_settings_path(cfg)
    return {
        "overridden": path.is_file(),
        "llm_preset": cfg.llm.active_preset or "",
        "glossary": cfg.asr.initial_prompt or "",
        "frames_enabled": cfg.frames.enabled,
        "frames_max": cfg.frames.max_per_episode,
        "frames_steps": cfg.frames.agent_max_steps,
        "vision_concurrency": cfg.frames.vision_concurrency,
        "inline_frames": cfg.render.inline_frames,
        "frame_appendix": cfg.render.frame_appendix,
        "emoji_headings": cfg.render.emoji_headings,
        "timestamps": cfg.render.timestamps,
        "raw_subtitle": cfg.render.include_raw_subtitle,
        "factcheck_enabled": cfg.factcheck.enabled,
        "factcheck_max_claims": cfg.factcheck.max_claims,
        "max_transcript_chars": cfg.llm.max_transcript_chars,
        "write_tools": cfg.llm.write_tools,
        "asr_device": cfg.asr.device,
        "keep_audio": cfg.asr.keep_audio,
        "glossary_mode": cfg.asr.glossary_mode,
        "rate_min_interval_ms": cfg.source.rate_limit.min_interval_ms,
    }


class ProcessingReq(BaseModel):
    frames_enabled: bool | None = None
    frames_max: int | None = Field(None, ge=1, le=60)
    frames_steps: int | None = Field(None, ge=1, le=24)
    vision_concurrency: int | None = Field(None, ge=1, le=4)
    inline_frames: bool | None = None
    frame_appendix: bool | None = None
    emoji_headings: bool | None = None
    timestamps: bool | None = None
    raw_subtitle: bool | None = None
    factcheck_enabled: bool | None = None
    factcheck_max_claims: int | None = Field(None, ge=1, le=120)
    max_transcript_chars: int | None = Field(None, ge=4000, le=200000)
    write_tools: bool | None = None
    asr_device: Literal["auto", "cpu", "cuda"] | None = None
    keep_audio: bool | None = None
    glossary_mode: Literal["off", "title", "subtitle", "title+subtitle"] | None = None
    rate_min_interval_ms: int | None = Field(None, ge=0, le=10000)
    llm_preset: str | None = None
    glossary: str | None = Field(None, max_length=500)


_PROCESSING_MAP: dict[str, tuple[str, str]] = {
    "frames_enabled": ("frames", "enabled"),
    "frames_max": ("frames", "max_per_episode"),
    "frames_steps": ("frames", "agent_max_steps"),
    "vision_concurrency": ("frames", "vision_concurrency"),
    "inline_frames": ("render", "inline_frames"),
    "frame_appendix": ("render", "frame_appendix"),
    "emoji_headings": ("render", "emoji_headings"),
    "timestamps": ("render", "timestamps"),
    "raw_subtitle": ("render", "include_raw_subtitle"),
    "factcheck_enabled": ("factcheck", "enabled"),
    "factcheck_max_claims": ("factcheck", "max_claims"),
    "max_transcript_chars": ("llm", "max_transcript_chars"),
    "write_tools": ("llm", "write_tools"),
    "asr_device": ("asr", "device"),
    "keep_audio": ("asr", "keep_audio"),
    "glossary_mode": ("asr", "glossary_mode"),
    "rate_min_interval_ms": ("source", "rate_limit"),
    "llm_preset": ("llm", "active_preset"),
    "glossary": ("asr", "initial_prompt"),
}


@app.get("/api/settings/processing")
def get_processing() -> dict:
    return {"ok": True, "processing": _processing_payload(_cfg())}


@app.post("/api/settings/processing")
def save_processing(req: ProcessingReq) -> dict:
    cfg = _cfg()
    path = _web_settings_path(cfg)
    data = _read_web_settings(path)
    values = req.model_dump(exclude_none=True)
    for field, (section, key) in _PROCESSING_MAP.items():
        if field not in values:
            continue
        value = values[field]
        block = data.setdefault(section, {})
        if not isinstance(block, dict):
            block = {}
            data[section] = block
        if field == "rate_min_interval_ms":
            rl = block.setdefault("rate_limit", {})
            if not isinstance(rl, dict):
                rl = {}
                block["rate_limit"] = rl
            rl["min_interval_ms"] = value
        else:
            block[key] = value

    path.parent.mkdir(parents=True, exist_ok=True)
    backup = path.read_bytes() if path.is_file() else None
    _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    try:
        fresh = Config.load(config_path())
        _ = fresh.quality_spec
    except Exception as e:
        if backup is not None:
            path.write_bytes(backup)
        else:
            path.unlink(missing_ok=True)
        raise HTTPException(400, f"设置未保存：{e}") from e
    with _cfg_lock:
        _cfg_cache["key"] = None
        _cfg_cache["cfg"] = None
    return {"ok": True, "processing": _processing_payload(fresh)}


@app.delete("/api/settings/processing")
def reset_processing() -> dict:
    path = _web_settings_path(_cfg())
    path.unlink(missing_ok=True)
    with _cfg_lock:
        _cfg_cache["key"] = None
        _cfg_cache["cfg"] = None
    return {"ok": True, "processing": _processing_payload(_cfg())}


@app.get("/api/settings")
def get_settings() -> dict:
    cfg = _cfg()
    return {
        "cookie": cookie_status(cfg),
        "llm": llm_status(cfg, cfg.llm.active_preset),
        "llm_presets": [llm_status(cfg, name) for name in cfg.llm.presets],
        "processing": _processing_payload(cfg),
        "paths": {
            "data_dir": str(cfg.data_dir),
            "export_dir": str(cfg.render.export_dir) if cfg.render.export_dir else None,
        },
    }


@app.get("/api/onboarding")
def get_onboarding() -> dict:
    cfg = _cfg()
    state = _onboarding_state(cfg)
    checks = _doctor_checks(cfg)
    presets = [
        {
            "key": name,
            "label": preset.label or name,
            "model": preset.model,
            "configured": llm_status(cfg, name)["configured"],
        }
        for name, preset in cfg.llm.presets.items()
    ]
    if not presets:
        presets = [
            {
                "key": "",
                "label": "当前配置",
                "model": cfg.llm.model,
                "configured": bool(cfg.llm.api_key),
            }
        ]
    return {
        "ok": True,
        **state,
        "doctor": {"ok": not any(c["status"] == "fail" for c in checks), "checks": checks},
        "cookie": cookie_status(cfg),
        "llm": llm_status(cfg, cfg.llm.active_preset),
        "presets": presets,
    }


@app.post("/api/onboarding/complete")
def complete_onboarding() -> dict:
    cfg = _cfg()
    state = _onboarding_state(cfg)
    completed_at = state.get("completed_at") or datetime.now(UTC).isoformat()
    state = {"done": True, "completed_at": completed_at}
    _write_onboarding(cfg, state)
    return {"ok": True, **state}


@app.delete("/api/onboarding")
def reset_onboarding() -> dict:
    _onboarding_path(_cfg()).unlink(missing_ok=True)
    return {"ok": True, "done": False, "completed_at": None}


class CookieReq(BaseModel):
    cookie: str


class QrPollReq(BaseModel):
    qrcode_key: str


@app.post("/api/settings/cookie/qr")
def start_cookie_qr() -> dict:
    """生成 B 站扫码登录二维码；前端只拿 url/key，不接触任何 Cookie。"""
    from .bili_login import generate

    result = generate()
    if not result.get("ok"):
        raise HTTPException(502, result.get("detail") or "生成登录二维码失败")
    return result


@app.post("/api/settings/cookie/qr/poll")
def poll_cookie_qr(req: QrPollReq) -> dict:
    """轮询扫码结果；确认后把 Cookie 写入本机 secrets，绝不回显明文。"""
    from .bili_login import poll

    result = poll(req.qrcode_key)
    if result.get("state") != "success":
        return result

    cookies = result.get("cookies") or {}
    sessdata = str(cookies.get(_COOKIE_REQUIRED) or "")
    if len(sessdata) < 8:
        return {"ok": False, "state": "error", "detail": "登录成功但 SESSDATA 不完整，请刷新二维码重试"}

    cfg = _cfg()
    write_secret(cfg.source.cookie.file, to_netscape(cookies))
    verify = verify_cookie(cfg)
    path = cfg.source.cookie.file
    if path.is_file():
        _COOKIE_VERIFY_CACHE.update({"mtime": path.stat().st_mtime, "result": verify})
    # result 里的 cookies 只给后端落盘，不进入响应体。
    return {
        "ok": True,
        "state": "success",
        "saved": len(cookies),
        "verify": verify,
        "status": cookie_status(cfg),
    }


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
    preset: str | None = None


@app.post("/api/settings/llm")
def save_llm_key(req: LlmKeyReq) -> dict:
    """保存 API Key，并做一次连通性测试（失败也会保存，由用户决定是否保留）。

    `preset` 为空时写当前 active preset；传具体名字则写那一套。
    """
    cfg = _with_preset(_cfg(), req.preset)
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
    return {
        "ok": True,
        "test": test,
        "warning": warning,
        "status": llm_status(cfg, cfg.llm.active_preset),
    }


@app.post("/api/settings/llm/test")
def test_llm_key(preset: str | None = None) -> dict:
    cfg = _with_preset(_cfg(), preset)
    key = cfg.llm.api_key
    if not key:
        return {"ok": False, "detail": "还没有配置 API Key"}
    return {
        "ok": True,
        "test": verify_llm(cfg.llm.base_url, key),
        "status": llm_status(cfg, cfg.llm.active_preset),
    }


@app.delete("/api/settings/llm")
def clear_llm_key(preset: str | None = None) -> dict:
    cfg = _with_preset(_cfg(), preset)
    if cfg.llm.api_key_file:
        cfg.llm.api_key_file.unlink(missing_ok=True)
    warning = None
    if os.environ.get(cfg.llm.api_key_env, "").strip():
        warning = f"环境变量 {cfg.llm.api_key_env} 仍在生效，清除文件不会关闭大模型"
    return {
        "ok": True,
        "warning": warning,
        "status": llm_status(cfg, cfg.llm.active_preset),
    }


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


def _course_cards(cfg: Config) -> list[dict]:
    """课程列表的富信息：进度 + 封面 + 笔记数。"""
    from ..store.db import Database

    rows = course_status(cfg)
    db = Database(cfg.data_dir / "transnote.db")
    try:
        courses = {c["id"]: c for c in db.list_courses()}
    finally:
        db.close()
    out: list[dict] = []
    for row in rows:
        c = courses.get(row["course_id"])
        ep_dir = cfg.data_dir / "courses" / row["course_id"] / "episodes"
        notes = len(list(ep_dir.glob("p*/note.md"))) if ep_dir.is_dir() else 0
        cover = (c["cover_url"] if c else "") or ""
        if cover.startswith("http://"):
            cover = "https://" + cover[len("http://") :]
        failed = len(row.get("failed") or [])
        total = int(row.get("total") or 0)
        done = int(row.get("done") or 0)
        state = (
            "failed" if failed else ("done" if total and done >= total else ("active" if done else "pending"))
        )
        out.append(
            {
                **row,
                "cover_url": cover,
                "up_name": (c["up_name"] if c else "") or "",
                "source_url": (c["source_url"] if c else row.get("source_url", "")),
                "notes": notes,
                "failed_count": failed,
                "state": state,
            }
        )
    return out


def _filter_courses(
    items: list[dict],
    *,
    q: str = "",
    status: str = "all",
    sort: str = "recent",
    page: int = 1,
    limit: int = 20,
) -> dict:
    text = (q or "").strip().casefold()
    if text:
        items = [
            x
            for x in items
            if text in (x.get("title") or "").casefold()
            or text in (x.get("up_name") or "").casefold()
            or text in (x.get("course_id") or "").casefold()
        ]
    if status in {"active", "done", "failed", "pending"}:
        items = [x for x in items if x.get("state") == status]
    if sort == "progress":
        items = sorted(items, key=lambda x: (-float(x.get("percent") or 0), x["title"]))
    elif sort == "title":
        items = sorted(items, key=lambda x: x["title"])
    page = max(1, int(page or 1))
    limit = max(5, min(100, int(limit or 20)))
    total = len(items)
    start = (page - 1) * limit
    return {
        "items": items[start : start + limit],
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": max(1, (total + limit - 1) // limit),
    }


@app.get("/api/overview")
def overview() -> dict:
    cfg = _cfg()
    items = _course_cards(cfg)
    episodes = sum(int(x.get("total") or 0) for x in items)
    done = sum(int(x.get("done") or 0) for x in items)
    failed = sum(int(x.get("failed_count") or 0) for x in items)
    notes = sum(int(x.get("notes") or 0) for x in items)
    return {
        "stats": {
            "courses": len(items),
            "episodes": episodes,
            "done": done,
            "failed": failed,
            "pending": max(0, episodes - done - failed),
            "notes": notes,
        },
        "recent": items[:6],
        "failed_items": [
            {"course_id": x["course_id"], "title": x["title"], **f}
            for x in items
            for f in (x.get("failed") or [])
        ][:8],
        "running": running(),
        "model": cfg.llm.model,
        "preset": cfg.llm.active_preset or "",
        "llm_configured": bool(cfg.llm.api_key),
    }


@app.get("/api/courses")
def list_courses(
    q: str = "",
    status: str = "all",
    sort: str = "recent",
    page: int = 1,
    limit: int = 20,
) -> dict:
    return _filter_courses(_course_cards(_cfg()), q=q, status=status, sort=sort, page=page, limit=limit)


def _run_payload(row) -> dict:
    data = dict(row)
    raw = data.pop("config_json", "{}")
    try:
        data["config"] = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        data["config"] = {}
    if data.get("log_path"):
        data["log_url"] = f"/api/runs/{data['id']}/log"
    else:
        data["log_url"] = None
    return data


@app.get("/api/runs")
def api_runs(course_id: str | None = None, limit: int = 50) -> dict:
    from ..store.db import Database

    cfg = _cfg()
    db = Database(cfg.data_dir / "transnote.db")
    try:
        items = [_run_payload(r) for r in db.list_runs(course_id, limit=limit)]
    finally:
        db.close()
    return {"items": items, "total": len(items)}


@app.get("/api/runs/{run_id}")
def api_run(run_id: int) -> dict:
    from ..store.db import Database

    cfg = _cfg()
    db = Database(cfg.data_dir / "transnote.db")
    try:
        row = db.get_run(run_id)
        if row is None:
            raise HTTPException(404, "任务不存在")
        return _run_payload(row)
    finally:
        db.close()


@app.get("/api/runs/{run_id}/log", response_class=PlainTextResponse)
def api_run_log(run_id: int) -> str:
    from ..store.db import Database

    cfg = _cfg()
    db = Database(cfg.data_dir / "transnote.db")
    try:
        row = db.get_run(run_id)
        if row is None:
            raise HTTPException(404, "任务不存在")
        raw = row["log_path"]
    finally:
        db.close()
    if not raw:
        return ""
    path = Path(raw)
    root = (cfg.data_dir / "runs").resolve()
    try:
        if not path.resolve().is_relative_to(root) or not path.is_file():
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


@lru_cache(maxsize=512)
def _note_search_text(path_str: str, _mtime_ns: int, _ctime_ns: int, _size: int) -> tuple[str, str]:
    """读一次笔记并缓存「原文 + casefold 文本」，按 (mtime, ctime, size) 失效。

    搜索以前每次都线性重读所有 note.md；大库（几百集）一次搜索要读几十 MB。
    缓存只保留 512 篇，文件一改 key 就变，不会返回旧正文。
    """
    body = Path(path_str).read_text(encoding="utf-8", errors="replace")
    if body.startswith("---"):
        front = re.match(r"^---\r?\n.*?\r?\n---\r?\n?", body, re.S)
        if front:
            body = body[front.end() :]
    return body, body.casefold()


def _folded_to_original_index(text: str, folded_index: int) -> int:
    """把 casefold 后的下标映射回原文下标。

    `casefold()` 并不是逐字符等长：ß→ss、İ→i̇。以前直接拿 casefold 的
    `find()` 结果去切原串，前面有这类字符时 snippet 会整体错位甚至切空。
    """
    if folded_index <= 0:
        return 0
    acc = 0
    for i, ch in enumerate(text):
        acc += len(ch.casefold())
        if acc >= folded_index:
            return i + 1 if acc == folded_index else i
    return len(text)


@app.get("/api/search")
def search(q: str = "", limit: int = 20) -> dict:
    """课程、分集、笔记正文的轻量全文搜索。"""
    from ..store.db import Database

    text = (q or "").strip()
    if not text:
        return {"items": []}
    term = text.casefold()
    limit = max(1, min(50, int(limit or 20)))
    cfg = _cfg()
    db = Database(cfg.data_dir / "transnote.db")
    items: list[dict] = []
    try:
        courses = {c["id"]: dict(c) for c in db.list_courses()}
        for c in courses.values():
            title = str(c.get("title") or "")
            if term in title.casefold():
                items.append(
                    {
                        "type": "course",
                        "course_id": c["id"],
                        "title": title,
                        "subtitle": str(c.get("up_name") or ""),
                        "snippet": "",
                        "href": f"/courses/{c['id']}",
                        "score": 3,
                    }
                )
        for cid, c in courses.items():
            for ep in db.list_episodes(cid):
                title = str(ep["title"] or "")
                note_path = cfg.data_dir / "courses" / cid / "episodes" / f"p{ep['idx']:03d}" / "note.md"
                has_note = note_path.is_file()
                title_hit = term in title.casefold()
                found = title_hit
                snippet = ""
                if has_note and not title_hit:
                    try:
                        st = note_path.stat()
                        body, folded = _note_search_text(
                            str(note_path), st.st_mtime_ns, st.st_ctime_ns, st.st_size
                        )
                        pos = folded.find(term)
                        if pos >= 0:
                            found = True
                            start = _folded_to_original_index(body, max(0, pos - 40))
                            end = _folded_to_original_index(body, pos + len(term))
                            snippet = " ".join(body[start : end + 120].split())
                    except OSError:
                        pass
                if found:
                    items.append(
                        {
                            "type": "episode",
                            "course_id": cid,
                            "idx": int(ep["idx"]),
                            "title": title,
                            "subtitle": str(c.get("title") or ""),
                            "snippet": snippet,
                            "has_note": has_note,
                            "href": f"/courses/{cid}/episodes/{ep['idx']}?q={quote(text, safe='')}"
                            if has_note
                            else f"/courses/{cid}?tab=episodes",
                            "score": (4 if title_hit else 1) if has_note else 0,
                        }
                    )
    finally:
        db.close()
    items.sort(key=lambda x: (-float(x["score"]), x["title"].casefold()))
    return {"items": items[:limit], "total": len(items)}


@app.get("/api/courses/{course_id}")
def course_detail(course_id: str) -> dict:
    course_id = _safe_course_id(course_id)
    cfg = _cfg()
    from ..store.db import Database

    cards = _course_cards(cfg)
    card = next((x for x in cards if x["course_id"] == course_id), None)
    if card is None:
        raise HTTPException(404, "课程不存在")
    db = Database(cfg.data_dir / "transnote.db")
    try:
        eps = db.list_episodes(course_id)
        last_run = db.latest_run(course_id)
    finally:
        db.close()
    episodes = []
    for e in eps:
        note = cfg.data_dir / "courses" / course_id / "episodes" / f"p{e['idx']:03d}" / "note.md"
        episodes.append(
            {
                "idx": e["idx"],
                "title": e["title"],
                "page_url": e["page_url"],
                "status": e["status"],
                "duration_ms": e["duration_ms"],
                "subtitle_source": e["subtitle_source"],
                "coverage": e["coverage"],
                "has_note": note.is_file(),
            }
        )
    return {
        "course": card,
        "episodes": episodes,
        "last_run": _run_payload(last_run) if last_run else None,
    }


class DeleteCourseReq(BaseModel):
    records: bool = True
    data: bool = False
    notes: bool = False


class DeleteEpisodeReq(BaseModel):
    records: bool = True
    data: bool = False
    notes: bool = False


@contextmanager
def _maintenance_guard(label: str):
    """把运行时的 `TaskBusy` 翻译成路由层能返回的 409。

    互斥本身在 `TaskRuntime` 里完成；这个包装只负责 HTTP 语义。
    """
    cm = _runtime.maintenance_guard(label)
    try:
        cm.__enter__()
    except TaskBusy as e:
        raise HTTPException(409, str(e)) from e
    try:
        yield
    finally:
        cm.__exit__(None, None, None)


def _make_trash_entry(
    cfg: Config,
    db,
    *,
    kind: str,
    course_id: str,
    episode_idx: int | None,
    title: str,
    records: dict,
    paths: list[tuple[Path, str]],
) -> int:
    """先移文件、备份库，再把回收站条目落库；返回 trash id。"""
    trash_dir = new_trash_dir(cfg, kind, course_id, episode_idx)
    files: list[dict] = []
    for src, rel in paths:
        moved = move_to_trash(src, trash_dir, rel)
        if moved:
            files.append(moved)
    backup_path = None
    if records:
        backup = trash_dir / "transnote.db"
        try:
            db.backup_to(backup)
            backup_path = str(backup)
        except Exception:
            backup_path = None
    return db.add_trash(
        kind=kind,
        course_id=course_id,
        episode_idx=episode_idx,
        title=title,
        trash_dir=str(trash_dir),
        records=records,
        files=files,
        backup_path=backup_path,
    )


@app.delete("/api/courses/{course_id}")
def delete_course(course_id: str, req: DeleteCourseReq) -> dict:
    from ..render.markdown import course_folder_name
    from ..store.db import Database

    course_id = _safe_course_id(course_id)
    if not (req.records or req.data or req.notes):
        raise HTTPException(400, "至少选择一项删除范围")
    cfg = _cfg()
    trash_id = None
    with _maintenance_guard("删除合集"):
        db = Database(cfg.data_dir / "transnote.db")
        try:
            course = db.get_course(course_id)
            if course is None:
                raise HTTPException(404, "课程不存在")
            folder = course_folder_name(course["title"], course_id)
            if req.notes:
                same = [
                    c
                    for c in db.list_courses()
                    if c["id"] != course_id and course_folder_name(c["title"], c["id"]) == folder
                ]
                if same:
                    raise HTTPException(409, "另一个合集使用同名导出目录，已拒绝删除 notes，请先手动处理")
            records = db.export_course_records(course_id) if req.records else {}
            paths: list[tuple[Path, str]] = []
            if req.data:
                paths.append((cfg.data_dir / "courses" / course_id, f"data/courses/{course_id}"))
            if req.notes and cfg.render.export_dir:
                base = Path(cfg.render.export_dir)
                paths.append((base / folder, f"notes/{folder}"))
                exports = cfg.data_dir / "exports"
                paths.append((exports / f"{folder}.docx", f"exports/{folder}.docx"))
                if exports.is_dir():
                    # 标题里可能有 [ ] 等 glob 元字符，不能拼模式匹配。
                    for docx in sorted(exports.iterdir()):
                        if docx.is_file() and docx.name.startswith(f"{folder}-p"):
                            paths.append((docx, f"exports/{docx.name}"))
            trash_id = _make_trash_entry(
                cfg,
                db,
                kind="course",
                course_id=course_id,
                episode_idx=None,
                title=course["title"],
                records=records,
                paths=paths,
            )
            if req.records:
                db.delete_course(course_id)
        finally:
            db.close()
    return {
        "ok": True,
        "course_id": course_id,
        "records": req.records,
        "data": req.data,
        "notes": req.notes,
        "trash_id": trash_id,
    }


@app.delete("/api/courses/{course_id}/episodes/{idx}")
def delete_episode(course_id: str, idx: int, req: DeleteEpisodeReq) -> dict:
    from types import SimpleNamespace

    from ..render.markdown import course_folder_name, note_basename
    from ..store.db import Database

    course_id = _safe_course_id(course_id)
    if not (req.records or req.data or req.notes):
        raise HTTPException(400, "至少选择一项删除范围")
    cfg = _cfg()
    trash_id = None
    with _maintenance_guard("删除分集"):
        db = Database(cfg.data_dir / "transnote.db")
        try:
            course = db.get_course(course_id)
            ep = db.get_episode(course_id, idx)
            if course is None or ep is None:
                raise HTTPException(404, "单集不存在")
            records = db.export_episode_records(course_id, idx) if req.records else {}
            paths: list[tuple[Path, str]] = []
            if req.data:
                paths.append(
                    (
                        cfg.data_dir / "courses" / course_id / "episodes" / f"p{idx:03d}",
                        f"data/courses/{course_id}/episodes/p{idx:03d}",
                    )
                )
            if req.notes and cfg.render.export_dir:
                folder = course_folder_name(course["title"], course_id)
                base = Path(cfg.render.export_dir) / folder
                fake = SimpleNamespace(idx=idx, title=ep["title"])
                note_name = note_basename(fake)
                paths.append((base / note_name, f"notes/{folder}/{note_name}"))
                paths.append((base / "assets" / ep["id"], f"notes/{folder}/assets/{ep['id']}"))
                paths.append(
                    (
                        cfg.data_dir / "exports" / f"{folder}-p{int(idx):03d}.docx",
                        f"exports/{folder}-p{int(idx):03d}.docx",
                    )
                )
                # 整课 docx 是全部单集派生出来的缓存，不属于被删的某一集；
                # 直接失效即可，不能放进回收站（恢复时会和重新导出的整课冲突）。
                try:
                    (cfg.data_dir / "exports" / f"{folder}.docx").unlink(missing_ok=True)
                except OSError:
                    pass
            # 阅读页读的是 data/.../note.md，不是 notes/ 导出副本；
            # 只删 notes 时也要把这份删掉，否则刷新后笔记又出现。
            if req.notes and not req.data:
                note_md = cfg.data_dir / "courses" / course_id / "episodes" / f"p{idx:03d}" / "note.md"
                paths.append(
                    (
                        note_md,
                        f"data/courses/{course_id}/episodes/p{idx:03d}/note.md",
                    )
                )
            trash_id = _make_trash_entry(
                cfg,
                db,
                kind="episode",
                course_id=course_id,
                episode_idx=idx,
                title=ep["title"],
                records=records,
                paths=paths,
            )
            if req.records:
                db.delete_episode(ep["id"])
        finally:
            db.close()
    return {
        "ok": True,
        "course_id": course_id,
        "idx": idx,
        "records": req.records,
        "data": req.data,
        "notes": req.notes,
        "trash_id": trash_id,
    }


@app.get("/api/trash")
def list_trash(limit: int = 100) -> dict:
    from ..store.db import Database

    cfg = _cfg()
    db = Database(cfg.data_dir / "transnote.db")
    try:
        rows = db.list_trash(limit=limit)
        items = [trash_payload(r) for r in rows]
    finally:
        db.close()
    return {"items": items, "total": len(items), "bytes": sum(int(x["bytes"]) for x in items)}


@app.post("/api/trash/{trash_id}/restore")
def restore_trash(trash_id: int) -> dict:
    import json

    from ..store.db import Database

    cfg = _cfg()
    with _maintenance_guard("恢复回收站"):
        db = Database(cfg.data_dir / "transnote.db")
        try:
            row = db.get_trash(trash_id)
            if row is None or row["restored_at"]:
                raise HTTPException(404, "回收站条目不存在")
            try:
                records = json.loads(row["records_json"] or "{}")
                files = json.loads(row["files_json"] or "[]")
            except ValueError as e:
                raise HTTPException(400, "回收站记录损坏") from e
            try:
                if records.get("course"):
                    db.restore_course_records(records, commit=False)
                elif records.get("episode"):
                    course_id = records["episode"].get("course_id")
                    if not course_id or db.get_course(course_id) is None:
                        raise HTTPException(409, "合集记录已不存在，无法单独恢复该分集")
                    db.restore_episode_records(records, commit=False)
                skipped = restore_files(files)
            except HTTPException:
                db.conn.rollback()
                raise
            except Exception as e:
                # 文件被占用/权限不足时不能把数据库留在"记录已回插、文件没回来"
                # 的半状态；回滚后回收站条目原样保留，可稍后重试。
                db.conn.rollback()
                raise HTTPException(409, f"恢复失败，数据库已回滚：{e}") from e
            if skipped:
                # 有原位置冲突：已移回的文件不能再回滚（会覆盖用户新文件），
                # 但**绝不能**把剩下的回收站副本连条目一起 purge。
                db.conn.commit()
                return {
                    "ok": True,
                    "restored": False,
                    "partial": True,
                    "pending": True,
                    "skipped": skipped,
                    "detail": "部分文件因原位置已存在被跳过；回收站条目和剩余文件已保留",
                }
            db.mark_trash_restored(trash_id)
            purge_trash_entry(cfg, db, row)
        finally:
            db.close()
    return {"ok": True, "restored": True, "skipped": []}


@app.delete("/api/trash/{trash_id}")
def delete_trash(trash_id: int) -> dict:
    from ..store.db import Database

    cfg = _cfg()
    with _maintenance_guard("清理回收站"):
        db = Database(cfg.data_dir / "transnote.db")
        try:
            row = db.get_trash(trash_id)
            if row is None:
                raise HTTPException(404, "回收站条目不存在")
            purge_trash_entry(cfg, db, row)
        finally:
            db.close()
    return {"ok": True}


class CleanupReq(BaseModel):
    orphans: bool = False
    uploads_days: int | None = None
    trash_days: int | None = None


@app.get("/api/data/usage")
def api_data_usage() -> dict:
    from ..store.db import Database

    cfg = _cfg()
    usage = data_usage(cfg)
    db = Database(cfg.data_dir / "transnote.db")
    try:
        orphans = scan_orphans(cfg, db)
    finally:
        db.close()
    usage["orphans"] = {
        "count": len(orphans),
        "bytes": sum(int(x["bytes"]) for x in orphans),
        "items": orphans[:50],
    }
    return usage


@app.post("/api/data/cleanup")
def cleanup_data(req: CleanupReq) -> dict:
    from ..store.db import Database

    cfg = _cfg()
    result = {
        "uploads_removed": 0,
        "uploads_bytes": 0,
        "trash_purged": 0,
        "orphans_moved": 0,
        "orphans_bytes": 0,
    }
    now = datetime.now(UTC)
    with _maintenance_guard("清理数据"):
        db = Database(cfg.data_dir / "transnote.db")
        try:
            if req.uploads_days is not None:
                cutoff = now - timedelta(days=max(0, req.uploads_days))
                uploads = cfg.data_dir / "uploads"
                if uploads.is_dir():
                    for path in uploads.iterdir():
                        if not path.is_file():
                            continue
                        try:
                            if datetime.fromtimestamp(path.stat().st_mtime, UTC) < cutoff:
                                size = path.stat().st_size
                                path.unlink(missing_ok=True)
                                result["uploads_removed"] += 1
                                result["uploads_bytes"] += size
                        except OSError:
                            pass
            if req.trash_days is not None:
                cutoff = (now - timedelta(days=max(0, req.trash_days))).strftime("%Y-%m-%dT%H:%M:%S")
                # 以前只看最新 500 条，超过 500 的旧条目永远清不到。按过期条件
                # 分页取，直到没有可清理项。
                while True:
                    rows = db.list_expired_trash(cutoff, limit=500)
                    if not rows:
                        break
                    for row in rows:
                        purge_trash_entry(cfg, db, row)
                        result["trash_purged"] += 1
            if req.orphans:
                orphans = scan_orphans(cfg, db)
                if orphans:
                    trash_dir = new_trash_dir(cfg, "orphans")
                    files: list[dict] = []
                    for item in orphans:
                        src = Path(item["path"])
                        try:
                            if cfg.render.export_dir and src.is_relative_to(Path(cfg.render.export_dir)):
                                rel = Path("notes") / src.relative_to(Path(cfg.render.export_dir))
                            elif src.is_relative_to(cfg.data_dir):
                                rel = Path("data") / src.relative_to(cfg.data_dir)
                            else:
                                rel = Path("other") / src.name
                        except ValueError:
                            rel = Path("other") / src.name
                        moved = move_to_trash(src, trash_dir, str(rel))
                        if moved:
                            files.append(moved)
                            result["orphans_moved"] += 1
                            result["orphans_bytes"] += int(item["bytes"])
                    if files:
                        db.add_trash(
                            kind="orphans",
                            title="孤儿产物清理",
                            trash_dir=str(trash_dir),
                            records={},
                            files=files,
                        )
        finally:
            db.close()
    return {"ok": True, **result}


@app.get("/api/running")
def running() -> dict:
    """运行状态 + 进度快照（口径见 `TaskRuntime.running_payload`）。"""
    return _runtime.running_payload()


@app.post("/api/grab")
def grab(req: GrabReq) -> dict:
    cfg = _cfg_with_overrides(_cfg(), req)

    only = None
    if req.p:
        try:
            only = parse_episode_spec(req.p) or None
        except EpisodeSpecError as e:
            raise HTTPException(400, f"分集格式错误：{e}") from e

    if req.from_stage and req.from_stage not in STAGES:
        raise HTTPException(400, f"未知阶段：{req.from_stage}")
    if req.course_profile not in {"auto", "programming", "math", "language", "general", "none"}:
        raise HTTPException(400, "course_profile 只能是 auto/programming/math/language/general/none")
    sub_file = _upload_path(cfg, req.subtitle_file)
    limit = max(1, req.limit) if req.limit else None

    cfg_final = cfg
    jobs = max(1, min(MAX_JOBS, req.jobs or 1))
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
            course_profile=req.course_profile,
            all_pages=req.all_pages,
            jobs=jobs,
            timeout_s=timeout_s,
            force=req.force,
            should_stop=_cancel.is_set,
            on_event=_event,
            log=_log,
            progress=_progress,
            on_episode_progress=_episode_progress,
        )
        stopped = sum(1 for r in report.results if r.status == "cancelled")
        if stopped:
            _log(f"已停止：{stopped} 集中断（旧笔记/进度保留），本次完成 {report.done}/{len(report.results)}")
        else:
            _log(f"完成 {report.done}/{len(report.results)}")
        for r in report.failed:
            _log(f"✗ P{r.idx} {r.error}")
        return report

    run_meta = {
        "kind": "grab",
        "source_url": req.url,
        "quality": cfg_final.quality.profile,
        "course_profile": req.course_profile,
        "config": req.model_dump(),
    }
    try:
        run_id = _start(req.url, job, cfg_final, run_meta=run_meta)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True, "run_id": run_id}


@app.post("/api/cancel")
def cancel() -> dict:
    """请求停止：当前阶段/单集收尾后不再继续，已完成的产物保留。"""
    with _lock:
        if not _state.running:
            return {"ok": False, "detail": "没有在跑的任务"}
        _cancel.set()
    _log("已请求停止：当前单集收尾后不再继续（产物保留，可续跑）")
    return {"ok": True}


class RetryReq(BaseModel):
    course_id: str
    idxs: list[int] | None = None  # 指定要重跑的单集；None = 全部失败项
    config: dict | None = None  # 上次任务的选项；不传则用当前配置
    course_profile: str | None = None
    glossary_mode: str | None = None


@app.post("/api/retry")
def retry(req: RetryReq) -> dict:
    if req.course_profile and req.course_profile not in {
        "auto",
        "programming",
        "math",
        "language",
        "general",
        "none",
    }:
        raise HTTPException(400, "course_profile 只能是 auto/programming/math/language/general/none")
    if req.glossary_mode and req.glossary_mode not in {"off", "title", "subtitle", "title+subtitle"}:
        raise HTTPException(400, "glossary_mode 只能是 off/title/subtitle/title+subtitle")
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

    # 重试默认沿用上次任务的选项；显式传入的 profile/glossary 仍然优先。
    saved = dict(req.config or {})
    saved.pop("url", None)
    saved["url"] = url
    saved["p"] = None
    saved["all_pages"] = False
    saved["limit"] = None
    saved["from_stage"] = None
    saved["subtitle_file"] = None
    saved["force"] = False
    if req.course_profile:
        saved["course_profile"] = req.course_profile
    if req.glossary_mode:
        saved["glossary_mode"] = req.glossary_mode
    allowed = set(GrabReq.model_fields)
    saved = {k: v for k, v in saved.items() if k in allowed}
    try:
        gr = GrabReq(**saved)
    except Exception as e:
        raise HTTPException(400, f"重试配置无效：{e}") from e
    cfg = _cfg_with_overrides(cfg, gr)
    course_profile = gr.course_profile
    jobs = max(1, min(MAX_JOBS, gr.jobs or 1))

    def job():
        _log(f"重试 {len(idxs)} 个分集：{idxs}")
        report = run_course(
            cfg,
            url,
            only=idxs,
            course_profile=course_profile,
            jobs=jobs,
            should_stop=_cancel.is_set,
            on_event=_event,
            log=_log,
            progress=_progress,
            on_episode_progress=_episode_progress,
        )
        return report

    run_meta = {
        "kind": "retry",
        "source_url": url,
        "quality": cfg.quality.profile,
        "course_profile": course_profile,
        "config": gr.model_dump(),
    }
    try:
        run_id = _start("重试", job, cfg, run_meta=run_meta)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True, "count": len(idxs), "run_id": run_id}


@app.get("/api/peek")
def peek(url: str) -> dict:
    """解析链接，告诉用户这个链接是什么、不指定单集时会处理几集。"""
    from ..source.bili_api import BiliClient
    from ..source.resolve import build_course, parse_target, resolve_cid_from_web

    cfg = _cfg()
    try:
        target = parse_target(url)
        # 不传 cookie 时 BiliClient 永远是未登录状态，下面的观看历史定位分支
        # 就永远不会生效（has_cookie=False），只能退回「处理全部」。
        client = BiliClient(cookie_file=cfg.source.cookie.file, timeout=10)
        course = build_course(client, url, target)
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}
    n = len(course.pages)
    from_history = None
    selected = None
    if target.page:
        selected = target.page
        page = next((p for p in course.pages if p.page == selected), None)
        suffix = f"「{page.title}」" if page else ""
        scope = f"链接指定了第 {target.page} 集{suffix}，只处理这一集"
        count = 1
    elif target.cid:
        hit = [p.page for p in course.pages if p.cid == target.cid]
        if hit:
            selected = hit[0]
            page = next((p for p in course.pages if p.page == selected), None)
            suffix = f"「{page.title}」" if page else ""
            scope = f"链接的 cid={target.cid} 对应第 {hit[0]} 集{suffix}，只处理这一集"
            count = 1
        else:
            scope = f"⚠ 链接的 cid={target.cid} 不在分集列表中，将处理全部 {n} 集"
            count = n
    else:
        # 链接不带集数：先读网页服务端渲染的当前集（分享链接也能解析出来，无需登录）
        cid, _ = resolve_cid_from_web(url)
        hit = [p.page for p in course.pages if cid and p.cid == cid]
        if hit:
            selected = hit[0]
            from_history = hit[0]
            page = next((p for p in course.pages if p.page == selected), None)
            suffix = f"「{page.title}」" if page else ""
            scope = f"链接未带分集参数，从网页定位到第 {hit[0]} 集{suffix}"
            count = 1
        else:
            hist = client.history_for_bvid(course.bvid) if client.has_cookie else None
            hit2 = [p.page for p in course.pages if hist and p.cid == hist.get("cid")]
            if hit2:
                selected = hit2[0]
                from_history = hit2[0]
                page = next((p for p in course.pages if p.page == selected), None)
                suffix = f"「{page.title}」" if page else ""
                scope = f"链接未带分集参数，按你的观看历史定位到第 {hit2[0]} 集{suffix}"
                count = 1
            else:
                scope = f"⚠ 链接未带分集参数（?p= / ?cid=），将处理全部 {n} 集"
                if n > 1:
                    scope += "；只想要某一集：在下方「指定单集」填集数"
                count = n
    from ..course_profile import PROFILES, infer_profile

    profile_key = infer_profile(course.title, [p.title for p in course.pages])
    profile = PROFILES.get(profile_key, PROFILES["general"])
    selected_page = next((p for p in course.pages if p.page == selected), None)
    return {
        "ok": True,
        "title": course.title,
        "up": course.up_name,
        "structure": course.structure,
        "total": n,
        "scope": scope,
        "count": count,
        "from_history": from_history,
        "episode_index": selected,
        "episode_title": selected_page.title if selected_page else None,
        "profile": profile_key,
        "profile_label": profile.label,
        "profile_asr": profile.asr_model,
        "profile_reasoning": profile.reasoning_effort,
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


_HEADING_EMOJI = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+")
_NOTE_IMAGE = re.compile(r"!\[([^\]]*)\]\((frames/[^)\s]+)\)")


def _inline_note_frames(text: str, episode_dir: Path) -> str:
    """下载 .md 时把 frames/*.jpg 内联成 data URI，单文件也能显示截图。"""

    def repl(match: re.Match) -> str:
        src = episode_dir / "frames" / Path(match.group(2)).name
        if not src.is_file():
            return match.group(0)
        mime = mimetypes.guess_type(src.name)[0] or "image/jpeg"
        payload = base64.b64encode(src.read_bytes()).decode("ascii")
        return f"![{match.group(1)}](data:{mime};base64,{payload})"

    return _NOTE_IMAGE.sub(repl, text)


def _strip_heading_emoji(text: str) -> str:
    """下载的 Markdown 里去掉标题上的 emoji；正文里的图标保持不动。"""
    lines = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            line = re.sub(r"[ \t]{2,}", " ", _HEADING_EMOJI.sub("", line)).rstrip()
        lines.append(line)
    return "\n".join(lines)


_EMOJI_FRONTMATTER = re.compile(r"(?m)^emoji_headings:\s*(true|false)\s*$")


def _emoji_headings_disabled(text: str) -> bool:
    """旧笔记没有该字段时沿用旧下载行为（去掉标题 emoji）。"""
    if not text.startswith("---"):
        return True
    parts = text.split("---", 2)
    if len(parts) < 3:
        return True
    match = _EMOJI_FRONTMATTER.search(parts[1])
    return not (match and match.group(1) == "true")


@app.get("/api/note/audit")
def note_audit(course_id: str, idx: int) -> dict:
    """阅读页的审校详情：具体是哪条事实/归属/结构问题。"""
    course_id = _safe_course_id(course_id)
    cfg = _cfg()
    ep_dir = cfg.data_dir / "courses" / course_id / "episodes" / f"p{idx:03d}"
    note_path = ep_dir / "note.md"
    summary_path = ep_dir / "summary.json"
    if not note_path.is_file():
        raise HTTPException(404, "笔记不存在")

    # 旧笔记只有 frontmatter 里的数量，没有 detail；先留一个兜底数量。
    front_count = 0
    try:
        note_text = note_path.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"^fabrication_issues:\s*(\d+)", note_text, re.M)
        front_count = int(m.group(1)) if m else 0
    except OSError:
        pass

    if not summary_path.is_file():
        return {
            "ok": True,
            "exists": False,
            "fabrication": [],
            "fabrication_count": front_count,
            "issues": [],
            "hard_warnings": [],
            "score": 0,
            "rounds": 0,
        }
    try:
        data = json.loads(summary_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        data = None
    if not isinstance(data, dict):
        return {
            "ok": True,
            "exists": False,
            "fabrication": [],
            "fabrication_count": front_count,
            "issues": [],
            "hard_warnings": [],
            "score": 0,
            "rounds": 0,
        }

    usage = data.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    quality = usage.get("quality")
    if not isinstance(quality, dict):
        quality = {}
    # 机械检查规则会随版本变化：展示时按当前规则重算硬告警，避免旧笔记
    # 一直挂着已经修掉的假告警（例如行内代码里的 ${VAR} 被当成公式）。
    from ..summarize.quality import hard_warnings_for_note

    hard_warnings = hard_warnings_for_note(
        str(data.get("markdown") or ""),
        content_type=str(data.get("content_type") or ""),
        fallback=list(quality.get("hard_warnings") or []),
    )
    review = usage.get("review")
    if not isinstance(review, dict):
        review = {}
    try:
        score = int(float(usage.get("quality_score") or 0))
    except (TypeError, ValueError):
        score = 0
    try:
        rounds = int(float(usage.get("review_rounds") or 0))
    except (TypeError, ValueError):
        rounds = 0
    fact = usage.get("factcheck")
    final: list[dict] = []
    if isinstance(fact, dict):
        for item in (fact.get("audit_issues") or [])[:20]:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or "问题").strip()
            detail = str(item.get("detail") or "").strip()
            if not detail:
                continue
            final.append(
                {
                    "type": kind,
                    "detail": detail[:1200],
                    "blocking": bool(item.get("blocking")),
                    "source_quote": str(item.get("source_quote") or "")[:1200],
                    "round": 0,
                }
            )
    else:
        # 旧笔记：继续读 review.final_issues，保证历史数据还能展示。
        for item in (review.get("final_issues") or [])[:12]:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or "问题").strip()
            detail = str(item.get("detail") or "").strip()
            if not detail:
                continue
            final.append({"type": kind, "detail": detail[:1200], "round": item.get("round") or 0})
    fabrication = [x for x in final if x["type"] in STRICT_REVIEW_TYPES and x.get("blocking", True)]
    blocking_count = len(fabrication)
    if isinstance(fact, dict):
        try:
            blocking_count = max(blocking_count, int(fact.get("blocking_count") or 0))
        except (TypeError, ValueError):
            pass
    return {
        "ok": True,
        "exists": True,
        "fabrication": fabrication,
        "fabrication_count": max(front_count, blocking_count),
        "issues": final,
        "hard_warnings": hard_warnings[:8],
        "factcheck_error": str(fact.get("error") or "")[:300] if isinstance(fact, dict) else "",
        "score": score,
        "rounds": rounds,
    }


@app.get("/api/note", response_class=PlainTextResponse)
def note(course_id: str, idx: int, download: bool = False) -> str:
    course_id = _safe_course_id(course_id)
    cfg = _cfg()
    p = cfg.data_dir / "courses" / course_id / "episodes" / f"p{idx:03d}" / "note.md"
    if not p.is_file():
        raise HTTPException(404, "笔记不存在")
    text = p.read_text(encoding="utf-8", errors="replace")
    if not download:
        return text
    text = _inline_note_frames(text, p.parent)
    if _emoji_headings_disabled(text):
        text = _strip_heading_emoji(text)
    return PlainTextResponse(
        text,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="p{idx:03d}.md"'},
    )


@app.get("/api/export/docx")
def export_docx(course_id: str, request: Request, idx: int | None = None) -> FileResponse:
    """导出 docx：不带 idx 导出整课，带 idx 只导出该集。"""
    from ..render.markdown import course_folder_name

    # GET 会写盘并合并整课；拒绝被外站 <img>/<iframe> 当作资源加载。
    site = (request.headers.get("sec-fetch-site") or "").lower()
    dest = (request.headers.get("sec-fetch-dest") or "").lower()
    if site and site not in {"same-origin", "none"}:
        raise HTTPException(403, "不允许从其他站点触发导出")
    if dest in {"image", "script", "style", "font"}:
        raise HTTPException(403, "不允许以页面资源方式触发导出")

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
    files = sorted(base.glob("[0-9][0-9][0-9]*-*.md"))
    if not files:
        raise HTTPException(404, "这门课还没有生成笔记")
    # 改过标题的集可能残留多份同 idx 的 .md；整课导出也只保留最新一份。
    # 用 int 键排序：千集课程的 "1000" 不能排到 "200" 前面。
    by_idx: dict[int, Path] = {}
    for f in files:
        prefix = f.name.split("-", 1)[0]
        if not prefix.isdigit():
            continue
        ep_idx = int(prefix)
        if ep_idx not in by_idx or f.stat().st_mtime > by_idx[ep_idx].stat().st_mtime:
            by_idx[ep_idx] = f
    files = [by_idx[key] for key in sorted(by_idx)]
    single = idx is not None
    if single:
        if idx <= 0:
            raise HTTPException(400, "分集编号不合法")
        matches = [f for f in files if int(f.name.split("-", 1)[0]) == idx]
        if not matches:
            raise HTTPException(404, "这一集还没有生成笔记")
        # 同一集可能残留旧标题文件；只取最新一份，不能把两份合并。
        files = [max(matches, key=lambda p: p.stat().st_mtime)]
        out_name = f"{folder}-p{idx:03d}.docx"
    else:
        out_name = f"{folder}.docx"
    items = [
        (f.stem.split("-", 1)[-1], f.read_text(encoding="utf-8", errors="replace"), f.parent) for f in files
    ]
    out = cfg.data_dir / "exports" / out_name
    out.parent.mkdir(parents=True, exist_ok=True)
    # merge_to_docx 直接 doc.save(out)，两个请求同时导出会互相写坏。
    # 进程内串行 + 先写同目录临时文件再原子 replace：失败时旧文件仍可用。
    resp_path: Path | None = None
    with _export_lock:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{out.stem}.", suffix=".docx", dir=out.parent)
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            from ..export.docx import merge_to_docx

            merge_to_docx(
                items,
                tmp,
                course_title="" if single else row["title"],
            )
            # 每次下载用独立文件，避免 Windows 上 A 还在流式读取时，
            # B 的 os.replace 覆盖同一个 out 触发 PermissionError。
            rfd, resp_name = tempfile.mkstemp(prefix="transnote-docx-download-", suffix=".docx")
            os.close(rfd)
            resp_path = Path(resp_name)
            shutil.copyfile(tmp, resp_path)
            try:
                os.replace(tmp, out)
            except PermissionError:
                # Windows 上用户正用 Word 打开 out：保留旧缓存副本，
                # 本次下载仍使用已经复制好的 resp_path。
                pass
        except RuntimeError as e:
            if resp_path is not None:
                resp_path.unlink(missing_ok=True)
            raise HTTPException(400, str(e)) from e
        except Exception:
            if resp_path is not None:
                resp_path.unlink(missing_ok=True)
            raise
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    assert resp_path is not None
    return FileResponse(
        resp_path,
        filename=out_name,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        background=BackgroundTask(lambda: resp_path.unlink(missing_ok=True)),
    )


@app.get("/api/frame")
def frame(course_id: str, idx: int, name: str) -> FileResponse:
    """笔记预览用：返回某一集的截图，拒绝路径穿越。"""
    course_id = _safe_course_id(course_id)
    cfg = _cfg()
    if Path(name).name != name:
        raise HTTPException(400, "非法文件名")
    p = cfg.data_dir / "courses" / course_id / "episodes" / f"p{idx:03d}" / "frames" / name
    if not p.is_file():
        raise HTTPException(404, "截图不存在")
    return FileResponse(p, media_type="image/jpeg")


@app.get("/api/models")
def list_models(preset: str | None = None) -> dict:
    """从当前 API Key 自动拉取可用模型，供网页下拉选择。

    兼容两种元数据格式：
    - 常见 OpenAI 代理：input_modalities / context_window / max_output_tokens
    - OpenCode Go：modalities.input / limit.context / limit.output
    """
    cfg = _with_preset(_cfg(), preset)
    key = cfg.llm.api_key
    if not key:
        return {"ok": False, "error": "未配置 API Key（设置里可粘贴）"}
    try:
        r = httpx.get(
            f"{cfg.llm.base_url.rstrip('/')}/models",
            headers={
                "Authorization": f"Bearer {key}",
                "User-Agent": "transNote/0.1",
            },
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
        limit = m.get("limit") if isinstance(m.get("limit"), dict) else {}
        modalities = m.get("modalities") if isinstance(m.get("modalities"), dict) else {}
        caps = m.get("capabilities") if isinstance(m.get("capabilities"), dict) else {}
        tools = caps.get("tools") if isinstance(caps.get("tools"), dict) else {}
        reasoning = caps.get("reasoning") if isinstance(caps.get("reasoning"), dict) else {}
        mods = list(m.get("input_modalities") or modalities.get("input") or [])
        models.append(
            {
                "id": mid,
                "name": str(m.get("name") or mid),
                "input_modalities": mods,
                "context_window": int(m.get("context_window") or limit.get("context") or 0),
                "max_output_tokens": int(m.get("max_output_tokens") or limit.get("output") or 0),
                "supports_tools": bool(tools.get("supported")),
                "supports_reasoning": bool(reasoning.get("supported")),
            }
        )
    return {
        "ok": True,
        "models": models,
        "current": cfg.llm.model,
        "preset": getattr(cfg.llm, "active_preset", "") or "",
        "base_url": cfg.llm.base_url,
    }


def _doctor_checks(cfg: Config) -> list[dict]:
    checks: list[dict] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    add("Python", "ok", sys.version.split()[0])
    try:
        from ..source.media import find_ffmpeg

        add("ffmpeg", "ok", find_ffmpeg())
    except TransNoteError as e:
        add("ffmpeg", "fail", e.hint or e.message)
    try:
        import yt_dlp

        add("yt-dlp", "ok", yt_dlp.version.__version__)
    except ImportError:
        add("yt-dlp", "fail", "未安装：pip install yt-dlp")
    cookie = cfg.source.cookie.file
    if cfg.source.cookie.mode == "none":
        add("Cookie", "warn", "已配置为不使用 Cookie；AI 字幕仍会尝试匿名通道，人工 CC 可能受限")
    elif not cookie.is_file():
        add("Cookie", "warn", f"未配置：{cookie}")
    else:
        from ..source.bili_api import parse_netscape_cookies

        values = parse_netscape_cookies(cookie)
        add(
            "Cookie",
            "ok" if "SESSDATA" in values else "warn",
            f"{len(values)} 项" + ("" if "SESSDATA" in values else "，但没有 SESSDATA"),
        )
    if not cfg.llm.enabled:
        add("大模型", "warn", "已关闭，将使用抽取式摘要")
    elif cfg.llm.api_key:
        key = cfg.llm.api_key
        masked = f"{key[:5]}…{key[-4:]}" if len(key) > 12 else "已配置"
        add("大模型", "ok", f"{cfg.llm.active_preset or '扁平配置'} · {cfg.llm.model}（{masked}）")
    else:
        add("大模型", "warn", "没有 API Key，将使用抽取式摘要")
    try:
        import faster_whisper

        add("转写引擎", "ok", f"faster-whisper {faster_whisper.__version__}")
    except ImportError:
        add("转写引擎", "warn", "未安装：pip install -e '.[asr-whisper]'")
    try:
        from ..asr.faster_whisper import cuda_status

        gpu_ok, gpu_msg = cuda_status()
        add("GPU", "ok" if gpu_ok else "warn", gpu_msg)
    except Exception as e:
        add("GPU", "warn", f"{type(e).__name__}: {e}"[:160])
    try:
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        probe = cfg.data_dir / ".web_write_test"
        probe.write_text("1", encoding="utf-8")
        probe.unlink()
        add("数据目录", "ok", str(cfg.data_dir))
    except OSError as e:
        add("数据目录", "fail", str(e))
    spec = cfg.quality_spec
    add("质量档位", "ok", f"{spec.label} · ASR {spec.asr_model}")
    return checks


@app.get("/api/doctor")
def doctor() -> dict:
    checks = _doctor_checks(_cfg())
    return {"ok": not any(c["status"] == "fail" for c in checks), "checks": checks}


@app.get("/api/health")
def health() -> JSONResponse:
    return JSONResponse({"ok": True})


@app.get("/{path:path}", response_class=HTMLResponse)
def spa(path: str) -> str:
    """History API 前端路由：非 API 路径都回 SPA shell。"""
    if path.startswith("api/") or path.startswith("static/"):
        raise HTTPException(404)
    return (_STATIC / "index.html").read_text(encoding="utf-8")
