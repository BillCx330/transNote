<div align="center">

# transNote

**把 B 站课程视频整理成可检索、可导出的结构化讲义。**

本地优先 · 证据可追溯 · 长课可断点续跑

[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
[![CI](https://github.com/BillCx330/transNote/actions/workflows/ci.yml/badge.svg)](https://github.com/BillCx330/transNote/actions/workflows/ci.yml)
[![Local-first](https://img.shields.io/badge/local--first-127.0.0.1-success.svg)](#隐私版权与合规)

</div>

> transNote 不是一个“把视频压成一段摘要”的工具。它会先规划知识点，再按知识点写作，最后做 claim 级事实核查；生成的是一份不依赖视频、可搜索、可导出、能回到原文的课程讲义。
>
> 当前为 alpha 阶段：核心链路和 Web UI 已可用，真实长合集的全量验收仍在进行中。

## 为什么是 transNote

普通“视频转文字”工具给你一篇按时间顺序排列的流水账。transNote 关注的是**半年后还能不能拿来复习**：

- **按知识依赖组织**：优先使用 B 站官方章节；没有官方章节时，按句子边界和时间轴切分。
- **讲义式写作**：先规划知识点，再分组撰写，避免模型从第一分钟开始一路“总结”到结尾。
- **事实核查**：只阻塞错误归属、虚构视频细节和可证伪事实；作者补充和纠错不会被要求“必须在原文出现”。
- **按需截图**：模型判断哪一段需要看画面时才取帧，把公式、代码、表格和界面 OCR 成可搜索文字。
- **长课可续跑**：阶段级 + 阶段内断点，3 小时课程和长合集不需要每次从头开始。
- **本地优先**：服务默认只监听 `127.0.0.1`；Cookie、API Key 和生成内容默认只保存在本机。

## 功能

| 能力 | 说明 |
|---|---|
| 字幕优先 | 支持 B 站人工字幕、AI 字幕；没有字幕时回退本地 ASR |
| 本地转写 | faster-whisper，GPU 优先，缺少 CUDA 自动回退 CPU |
| 知识点规划 | 模型根据转写规划 `##` 级知识点结构，而不是机械按时间切 |
| 分组写作 | 长课按源文预算分组；支持同知识点续写、覆盖补写和深度补写 |
| 事实核查 | claim 抽取 → 原文/画面检索 → 证据校验 → 定向修复 |
| 按需截图 | 模型可回看转写、抓取指定时刻画面；支持内联到正文或文末画面摘录 |
| 断点续传 | 按阶段产物和组级缓存恢复；改配置后下游自动失效 |
| Web UI | 新建任务、实时日志、课程库、阅读器、设置、诊断、回收站 |
| 导出 | 单集 Markdown、单集 docx、整课 docx、Obsidian 双链 |
| 质量指标 | 覆盖率、重复率、篇幅、缺口小节、事实核查结果 |

## 快速开始

### 0. 前置条件

| 依赖 | 要求 |
|---|---|
| Python | 3.11+ |
| ffmpeg | 需要在 `PATH` 中可用（音频转码、截图都依赖它） |
| 可选 GPU | NVIDIA 显卡 + CUDA 12 的 cuBLAS/cuDNN 9；没有也能用 CPU |

### 1. 安装

```bash
git clone https://github.com/BillCx330/transNote.git
cd transNote

python -m venv .venv

# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -e ".[asr-whisper,web,docx]"
```

### 2. 配置

```bash
cp config.example.yaml config.yaml        # Windows: copy config.example.yaml config.yaml
```

Windows 用户也可以直接双击项目根目录的 **`start.bat`**：它会优先使用 `.venv`，读取配置端口，启动服务并打开浏览器。

### 3. 启动

```bash
transnote serve
# 打开 http://127.0.0.1:8765
```

首次打开会自动进入配置向导：检查 ffmpeg、B 站登录和 LLM Key，并可以试跑一集。之后可以从「设置 → 诊断 → 首次向导」重新打开。

首次使用也可以先跑一次命令行环境自检：

```bash
transnote doctor
```

## 配置什么

| 项 | 是否必需 | 在哪里配置 | 说明 |
|---|---|---|---|
| B 站 Cookie | 强烈建议 | 网页右上角「设置」→ 扫码登录 | 扫码后自动保存并验证；AI 字幕通常可匿名获取，登录后人工 CC 和部分受限视频更稳 |
| LLM API Key | 建议 | 网页「设置」→ 大模型 | 不配也能跑，但会降级为抽取式摘要，质量明显弱一档 |
| 模型 / 供应商 | 可选 | 网页「设置」或 `config.yaml` | 支持 OpenAI 兼容端点；网页可自动拉取模型列表 |
| GPU | 可选 | `pip install -e ".[cuda]"` | 需要 CUDA 12 的 cuBLAS 与 cuDNN 9；不可用时自动回退 CPU |
| 导出目录 | 可选 | `config.yaml` 的 `render.export_dir` | 默认导出到 `./notes` |

Cookie、API Key 和生成内容都只保存在本机；`secrets/`、`data/`、`notes/` 和 `config.yaml` 已加入 `.gitignore`。

### Cookie

网页「设置」支持 B 站手机 App 扫码登录，也支持请求头、`cookies.txt` 或插件导出的 JSON。扫码是推荐方式，不需要手工复制 Cookie。

### 大模型

默认配置提供两套可切换的供应商 preset：

- `deepseek`：DeepSeek 直连，默认 `deepseek-flash`。
- `opencode`：OpenCode Go（OpenAI 兼容端点），默认 `deepseek-v4.1-flash`，支持图片、tools 和长上下文。

在网页「模型供应商」或 CLI `--llm-preset` 中临时切换；默认供应商改 `config.yaml` 的 `llm.active_preset`。

## 使用

```bash
transnote plan "<url>"                  # 只列分集，不下载
transnote grab "<url>"                  # 处理整个合集
transnote grab "<url>" --limit 3        # 先跑前 3 集试水
transnote grab "<url>" --p 1,2,5        # 只处理指定分集
transnote grab "<url>" -s note.srt      # 手动导入字幕
transnote status                        # 查看进度与失败项
transnote status --failed               # 只看失败项
transnote quality <课程>                 # 每集质检指标
transnote export <课程>                  # 合并导出 docx
```

常用参数：

| 参数 | 说明 |
|---|---|
| `-q, --quality` | `draft` / `fast` / `balanced` / `thorough` / `custom` |
| `-n, --limit` | 只处理前 N 个分集 |
| `-p, --p` | 指定分集号，逗号分隔，支持 `1-9,12` |
| `--all` | 处理整个合集 |
| `-s, --subtitle-file` | 手动导入 `.srt` / `.json` 字幕 |
| `--force` | 忽略已有产物，全部重跑 |
| `--from-stage` | 从某阶段重跑（如 `summarize`），上游仍走缓存 |
| `--no-llm` | 不用大模型，走抽取式摘要 |
| `-j, --jobs` | 并发分集数（默认 1；ASR 重负载建议 1–2；有字幕+取帧可用 3；网页最多 3） |
| `--timeout` | 单阶段超时秒数；`0` 表示按视频时长自适应 |

网页端也可以在「新建任务 → 高级选项」里设置 **1–3 集并发**；默认 1。实测 ASR 重负载建议 2，有字幕且开启取帧时 3 个 worker 更快。

## 技术栈

Python 3.11+ · FastAPI · Pydantic · SQLite · faster-whisper · yt-dlp · ffmpeg · 原生 JavaScript + KaTeX/marked/DOMPurify（离线内置，无前端构建步骤）。

## 工作流

```mermaid
flowchart LR
    A["B 站链接"] --> B["acquire<br/>字幕 / 音频 / 章节"]
    B --> C{"有可用字幕？"}
    C -->|是| D["字幕清洗"]
    C -->|否| E["faster-whisper<br/>本地转写"]
    D --> F["normalize<br/>繁简 / 标点 / 噪声标记"]
    E --> F
    F --> G["segment<br/>时间轴章节"]
    G --> H["frames<br/>按需取帧 + 视觉 OCR"]
    G --> I["outline<br/>知识点规划"]
    H --> I
    I --> J["summarize<br/>分组写作 + 覆盖/深度补写"]
    J --> K["factcheck<br/>claim 抽取 + 证据校验 + 定向修复"]
    K --> L["render<br/>Markdown / docx / Obsidian"]
```

每个阶段的产物都会原子落盘；幂等键由课程、分集、阶段、配置指纹和上游产物共同决定。改了下游配置，下游自动失效；中断后重跑会复用仍然有效的阶段和知识点组。

## 质量档位

| 档位 | 适合 | 字幕缺口 | 转写模型 | 章节长度 | 审校轮数 |
|---|---|---|---|---|---|
| `draft` 草稿 | 只求有字 | 不补 | tiny | 15 分钟 | 0 |
| `fast` 速览 | 先扫一遍 | 不补 | tiny | 15 分钟 | 1 |
| `balanced` 标准 | 日常默认 | 补 ≥90 秒 | small | 10 分钟 | 2 |
| `thorough` 精读 | 没字幕、口音重 | 补 ≥90 秒 | medium | 5 分钟 | 3 |

默认开启 claim 级事实核查；事实核查开启时，传统“审校轮数”只在旧审校路径中生效。自定义档位可在网页「设置 → 自定义质量档位」中配置。

## 产物

```text
notes/<课程>/
  00-目录.md
  001-<标题>.md
  assets/<分集>/*.jpg

data/courses/<bvid>/episodes/p001/
  acquire.json        采集决策
  segments.raw.jsonl  原始分段
  segments.jsonl      清洗后分段
  sections.json       时间轴章节
  summary.json        规划 + 笔记正文
  note.md             成品
```

生成的 Markdown 适合直接阅读，也可以同步到 Obsidian；`render.link_style: wiki` 会生成双链目录。docx 会保留标题、列表、表格、代码块、公式和截图。

## FAQ

<details>
<summary>需要 B 站 Cookie 吗？</summary>

不配也能跑：AI 字幕会依次尝试签名 wbi、未签名 wbi、`dm/view` 匿名通道，多数视频仍能取到；人工 CC 和部分受限视频登录后更稳。所有来源都拿不到时才走本地 ASR（慢很多）。Cookie 只保存在本机。
</details>

<details>
<summary>需要 GPU 吗？</summary>

不需要。默认 CPU 也能转写，只是慢；NVIDIA 显卡 + CUDA 12 可以明显加速。程序检测不到 CUDA 会自动回退 CPU。
</details>

<details>
<summary>支持哪些链接？</summary>

公开投稿的多 P 稿件、UGC 合集和 `b23.tv` 短链；支持 `?p=` 指定分集。付费课程、番剧、大会员专享、弹幕和直播回放不在支持范围。
</details>

<details>
<summary>生成的笔记可以直接公开发布吗？</summary>

不要默认这样认为。笔记可能包含原视频的口述、字幕、截图和公式，版权归原作者/权利人；公开、商用或再分发前请自行确认授权。
</details>

<details>
<summary>为什么服务默认只监听 127.0.0.1？</summary>

这是本地单用户工具，没有账号体系。默认不暴露公网可以避免 Cookie、API Key 和生成内容被未授权访问；需要局域网访问时请自行评估风险。
</details>

## 已知限制

- 没有官方章节时只能按固定窗口/句子边界切分，语义分段尚未实现。
- 字幕和转写文本统一转简体；专名仍可能被 ASR 听错，建议配置术语表或人工复核关键名词。
- `draft` / `fast` 档使用 tiny 模型，中文准确率一般，适合先判断“值不值得看”。
- 首次转写需要下载 Whisper 模型；国内网络会自动尝试镜像。
- 跨集暂无统一汇总，长合集目前每集独立成篇。
- 真实超大合集的全量验收仍在进行中；建议先用 `--limit` 或指定分集试跑。

## 隐私、版权与合规

**隐私**

- 服务默认只监听 `127.0.0.1`，没有鉴权；不要直接暴露到公网或不可信局域网。
- Cookie、API Key、转写、截图和生成笔记默认保存在本机。
- 使用在线 LLM 时，相关转写片段和画面文字会发送给你配置的模型供应商；请自行确认其隐私政策和数据处理条款。
- 仓库不包含遥测或用户追踪代码。

**版权与平台规则**

- 课程视频、字幕、截图和讲课内容版权归原作者/权利人所有。
- 生成笔记可能包含原视频的口述、字幕、截图和公式内容；公开发布、商用或再分发前请自行取得授权。
- 本项目不提供付费内容、DRM、弹幕或用户信息采集；请只处理你有权访问的公开内容。
- 哔哩哔哩用户协议对自动化访问/批量获取有明确限制；批量或自动化处理前请确认你已获得平台许可。本项目不构成平台授权，也不保证使用方式符合平台条款。
- 仓库不附带视频、字幕、截图或生成的课程笔记；`data/`、`notes/`、`secrets/`、`config.yaml` 已被 `.gitignore` 排除。

更完整的许可证、平台条款和同类项目对比见 [LEGAL.md](LEGAL.md)。这不是法律意见；如用于商业场景，请咨询专业律师。

## 开发

```bash
pip install -e ".[dev,asr-whisper,web,docx]"
pytest -q
node --check src/transnote/web/static/js/pages/reader.js
```

测试默认离线，网络和模型调用使用假客户端。提交前请确认没有带入 `data/`、`notes/`、`secrets/`、`config.yaml` 或生成产物。

## Roadmap

- [x] 字幕/ASR → 清洗 → 分段 → 知识点规划 → 分组写作 → claim 级事实核查
- [x] 按需截图与视觉 OCR、docx / Obsidian 导出、Web UI、断点续跑
- [ ] 真实长合集的全量验收（由使用者按自己的环境执行）
- [ ] Anki 卡片导出（需要先定义稳定的问答结构）
- [ ] SSE 实时推送（当前为轮询）

## 文档

- [LEGAL.md](LEGAL.md) — 许可证、平台条款与同类项目初步评估
- [CONTRIBUTING.md](CONTRIBUTING.md) — 贡献指南
- [SECURITY.md](SECURITY.md) — 安全问题报告

## 许可证

[MIT License](LICENSE)。内置的 marked、KaTeX、DOMPurify、qrcode-generator 等浏览器库的版权与许可证文本见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。Python 依赖、ffmpeg、Whisper 模型和 CUDA 运行库由用户自行安装，遵循各自的上游许可证。

MIT © 2026 transNote contributors.

## 参与贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md)。安全问题请按 [SECURITY.md](SECURITY.md) 私下报告，不要在公开 Issue 中粘贴 Cookie、API Key 或个人路径。
