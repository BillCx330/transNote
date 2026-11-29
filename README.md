# transNote

把 B 站公开课程视频（多 P 合集 / UGC 合集）转成结构化学习笔记。本地运行，默认只监听 `127.0.0.1`。

> **当前状态**：M0–M3 已完成；Anki 导出与真实 185P 全量验收尚未完成。登录支持 B 站扫码。

| 里程碑 | 内容 | 状态 |
|---|---|---|
| M0 | 采集 / 转写 / 清洗 / 分段 / 断点续传 | 完成 |
| M1 | 笔记生成：规划 → 撰写 → 事实核查 | 完成 |
| M2 | 阶段内断点、可操作 status、时长加权、并发/超时/AUTH 熔断、课程目录 | 完成 |
| M3 | **本地 Web 界面** | 完成 |
| M3+ | 按需截图、导出 docx/Obsidian 双链 | 已完成 |
| 待办 | Anki 导出、185P 全量验收 | Anki 未做；全量由用户自行执行 |

完整状态与规划见 [docs/00-current-status.md](docs/00-current-status.md)；
换 Agent 接手请先读 [docs/09-handover.md](docs/09-handover.md)。

## Web 界面

```bash
pip install -e ".[web]"       # 首次
transnote serve               # 打开 http://127.0.0.1:8765
```

新版界面按功能分成概览、新建任务、任务、课程、设置、诊断几个页面（路由见
`docs/12-web-ui.md`）。可以：填链接开任务、手动上传字幕、调高级参数、看实时日志、
按时长看进度、按错误码看失败项并重试（支持只重跑某一集）、点开任意分集阅读笔记。
课程库支持搜索/筛选/分页与删除，删除时可选是否同时清理 `data/` 产物和 `notes/` 成品。
进度按**阶段耗时**折算：显示"第几步/共几步、已用与预计、剩余集数与 ETA"，
没有百分比回调的阶段用流动条，不会长时间卡在一个数上；失败会在运行卡里直接给出
错误码、人话提示和「重试这一集」。预览区支持上一集/下一集（←/→）和跳转原视频。
所有下拉选择框都换成与页面一致的圆角控件，不再是浏览器默认的方形 select。
「高级选项」可临时调审校轮数、转写设备、字幕语言、时间戳等，只对本次任务生效；
支持「忽略缓存重跑」、按阶段重跑、只处理前 N 集、指定分集（`1-9,12` 区间与数字混用）、上传手动字幕，以及停止任务。
笔记预览区可下载单集 `.md`、导出本集 `.docx`；整门课的 `.docx` 在课程详情页导出；
「按需截图」（默认开，可在选项里关闭）交给模型自己判断：它按时间段读转写，觉得文字说不清（公式、代码、关系图、界面、产品名被听错）就取一帧，读完画面文字再决定要不要继续；图示/关系图/代码界面可以内联到正文相关段落，已内联的帧不会重复进文末画面摘录；「图片用法」里的两个开关可以分别关掉正文内联和文末画面摘录，都关掉就只保留画面文字。画面文字还会参与正文写作（纠正转写里听错的名字），图片随笔记和 docx 一起导出。默认开启事实核查：老师讲错时保留原说法并补充纠正，不会因为纠正内容不在原文而误判为编造。
右上角「设置」可用 B 站扫码登录（推荐）或粘贴 Cookie（保存后自动验证登录态），并可配置大模型 API Key
（保存后做连通性测试），不再需要手动编辑 secrets/ 下的文件。

只监听 `127.0.0.1`，不鉴权；同一时刻只允许一个任务（ASR 是 GPU 密集任务，并发没好处）。

## 它解决什么

普通"视频转文字"工具给你一篇流水账。这个工具要的是：

- **按章节组织** —— 优先用 B 站官方章节（`view_points`），没有就按句子边界切分
- **讲义式而非摘要** —— 模型先规划知识点结构，再写正文，最后做 claim 级事实核查：只阻塞错误归属、虚构视频细节和可证伪事实；作者补充/纠正不要求在原文出现
- **可批量、可中断** —— 200P 的合集跑到一半关掉，第二天接着跑，不重复劳动
- **可溯源** —— 结论能追到具体某句话

## 边界

| 支持 | 不支持 |
|---|---|
| 公开投稿（多 P 稿件、UGC 合集） | 付费课程、番剧、大会员专享 |
| 人工字幕 / AI 字幕 / 无字幕转写 | 弹幕、直播回放 |
| 本地单用户 | 多人共享、公网部署 |

## 快速开始

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows；macOS/Linux: source .venv/bin/activate
pip install -e ".[asr-whisper,web,docx]"

cp config.example.yaml config.yaml    # Windows: copy config.example.yaml config.yaml
```

装好依赖后，Windows 可以直接双击项目根目录的 **`start.bat`**：

- 自动优先使用 `.venv`，没有则回退到系统 Python；
- 读取 `config.yaml` 里的 `app.port`，启动 Web 界面并自动打开浏览器；
- 关闭启动窗口即停止服务；
- 首次运行如果缺少 `config.yaml`，会自动从 `config.example.yaml` 复制一份；
- 如果启动失败，窗口会停在错误信息上，不会一闪而过。

macOS / Linux 继续用 `transnote serve`，或 `python -m transnote.cli serve`。

**Cookie（强烈建议配）**：双击 `start.bat`（或运行 `transnote serve`）打开页面，点右上角「设置」，
用 B 站手机 App 扫描「B 站登录」二维码即可，扫码确认后自动保存并验证；不需要复制 Cookie。
手动粘贴仍保留为备用（支持请求头 / cookies.txt / 插件 JSON）。也可以手工放 `secrets/cookies.txt`。
不配也能跑，但绝大多数视频拿不到字幕，会全部走转写（慢很多）。

```bash
transnote doctor        # 环境自检
```

**大模型（可选但强烈建议）**：在网页「设置」里粘贴 Key（保存后做连通性测试），
也可以按 preset 放 `secrets/llm_key.opencode.txt` / `secrets/llm_key.deepseek.txt`（已 gitignore；旧 `secrets/llm_key.txt` 仍兼容扁平配置）或设对应环境变量。
默认配置提供两套可切换的供应商 preset：`deepseek` 直连与 `opencode`（OpenCode Go，
OpenAI 兼容端点）。切默认改 `config.yaml` 的 `llm.active_preset`；单次任务在网页
「模型供应商」或 CLI `--llm-preset` 临时切换。

不配也能用，会自动降级成**抽取式摘要**——仍然有章节和要点，但质量明显弱一档。

模型不写死：网页「模型」下拉会**自动从当前 API Key 拉取可用模型**（显示名称、是否支持图片、上下文长度），
可直接选择；`transnote models` 看列表，`grab --model` 临时换，或改 `config.yaml` 的 `llm.model`。
`opencode` preset 默认用 `deepseek-v4.1-flash`（支持图片、tools、1M 上下文）；
`deepseek` preset 默认 `deepseek-flash`（开思考，笔记更细，tokens 约 2.5 倍）。

**课程类型预设**：网页「课程类型」或 `--profile auto` 会按标题识别编程/数学/语言/通识。
`balanced` 档下，编程/数学课自动升级为 `medium` 转写 + 自动术语表 + `high` 思考强度；
手选的转写模型/术语表/思考强度优先于预设。`draft`/`fast` 仍保持 tiny，不会被悄悄拖慢。

**术语表**：自动术语表来自课程/分集标题；如果这一集有字幕，还会从字幕补充课程专名。
`asr.glossary_mode` 可选 `off/title/subtitle/title+subtitle`；最终作为 faster-whisper 的
`hotwords` 传入（不会被后续音频很快冲掉）。ASR 噪声词会被过滤，手填「术语表」优先。

## 命令

```bash
transnote plan <url>                  # 只列分集清单，不下载。200P 合集先跑这个
transnote estimate <url> -q balanced --profile auto  # 估算耗时（含课程类型预设）
transnote grab <url>                  # 处理整个合集
transnote grab <url> --limit 3        # 先跑前 3 个试水
transnote grab <url> --p 1,2,5        # 只处理指定分集
transnote grab <url> -s note.srt      # 手动导入字幕（跳过采集）
transnote models                      # 列出当前 Key 可用的模型
transnote models --llm-preset opencode # 查询另一套供应商的模型
transnote grab <url> --llm-preset deepseek  # 单次任务临时换供应商
transnote status                      # 查看进度与失败项
transnote quality <课程>               # 每集笔记质检指标（覆盖/重复/篇幅）
transnote quality <课程> --json        # 改版前后对比用
transnote eval-asr <分集链接> --models tiny,small --glossary "术语"  # 转写模型对比
transnote export <课程>               # 合并导出 docx（先 pip install -e ".[docx]"）
transnote grab <url> --p 3 --frames  # 只跑第 3 集，并按需截取画面
```

常用参数：

| 参数 | 说明 |
|---|---|
| `-q, --quality` | `draft` / `fast` / `balanced` / `thorough` / `custom`，见下表 |
| `-n, --limit` | 只处理前 N 个分集 |
| `-p, --p` | 指定分集号，逗号分隔 |
| `--all` | 处理整个合集（默认只处理链接里 `?p=` 指定的那一集） |
| `-s, --subtitle-file` | 手动导入 .srt/.json，只作用于第 1 个处理的分集 |
| `--force` | 忽略已有产物，全部重跑 |
| `--from-stage` | 从某阶段重跑（如 `summarize`），上游仍走缓存 |
| `--no-llm` | 不用大模型，走抽取式摘要 |
| `-j, --jobs` | 并发分集数（默认 1，ASR 是 GPU 密集任务，建议 1–2） |
| `--timeout` | 单阶段超时秒数（默认 0 = 按视频时长自适应），超时跳过不阻塞队列 |
| `-m, --model` | 临时换模型，如 `deepseek-flash`（开思考） |

## 质量档位

| 档位 | 适合 | 字幕缺口 | 转写模型 | 章节长度 | 审校轮数 |
|---|---|---|---|---|---|
| `draft` 草稿 | 只求有字 | 不补 | tiny | 15 分钟 | 0（不审） |
| `fast` 速览 | 先扫一遍 | 不补 | tiny | 15 分钟 | 1 |
| `balanced` 标准 | 日常默认 | 补 ≥90 秒 | small | 10 分钟 | 2 |
| `thorough` 精读 | 没字幕、口音重 | 补 ≥90 秒 | medium | 5 分钟 | 3 |

默认开启事实核查（claim 级），质量档位里的「审校轮数」只在关闭事实核查或使用旧审校路径时生效。
自定义档位在网页「设置 → 自定义质量档位」里配置。完整参数与阈值说明见
[docs/08-runbook.md](docs/08-runbook.md)。

## GPU 加速

装了 NVIDIA 显卡的话，转写能快数倍（模型越大差距越明显；本机 `small` 实测约 3 倍）。需要 CUDA 12 的 cuBLAS 与 cuDNN 9：

```bash
pip install -e ".[cuda]"
transnote doctor          # GPU 那行应显示"可用"
```

程序会自动把 pip 装的 CUDA 库加进 DLL 搜索路径，不需要改系统环境变量。
没有 CUDA 库时会自动退回 CPU，不会报错中断。

档位决定"愿意花多少时间"，可以在 `config.yaml` 的 `quality.overrides` 里单点微调，
比如 `{ asr_model: medium, window_ms: 300000 }`。

## 产物

成品另存一份到 `notes/<课程>/<序号>-<标题>.md`，方便直接打开或同步到 Obsidian。
`transnote export <课程>` 或网页预览区的「整课 docx」可导出 Word；
`render.link_style: wiki` 会生成 Obsidian 双链目录。

```
data/courses/{bvid}/episodes/p001/
  acquire.json        采集决策：字幕来源 / 是否需要转写 / 章节
  audio/full.wav      仅无字幕时存在，转写完成后可删
  segments.raw.jsonl  原始分段
  segments.jsonl      清洗后分段（时间轴连续，噪声只标记不删除）
  sections.json       章节划分
  summary.json        规划结果 + 笔记正文（Markdown）
  note.md             成品
```

**断点续传的原理**：产物即状态。每个阶段的产物原子落盘，幂等键由
`(bvid, cid, stage, 配置指纹, 上游产物键)` 决定。重启后重新判断"哪些已经做完了"，
而不是重跑。改了上游配置，下游会自动失效——不需要手动清缓存。

## 已知限制

- 无官方章节时只能按固定窗口切分（语义分段未做，章节标题由模型给）
- 字幕/转写文本统一转简体（Whisper 会在长音频中途切成繁体，靠 opencc 兜底）
- `fast` 档位的 tiny 模型中文准确率一般，只适合判断"值不值得看"
- 首次转写需要下载模型；国内网络会自动尝试 `hf-mirror.com`
- 跨集没有汇总，200P 合集目前每集独立成篇

## 设计文档

| 文档 | 内容 |
|---|---|
| [00-current-status.md](docs/00-current-status.md) | **当前状态与规划（权威）** |
| [02-decisions.md](docs/02-decisions.md) | ADR：关键决策与后果 |
| [08-runbook.md](docs/08-runbook.md) | 处理流程、选项与场景手册 |
| [09-handover.md](docs/09-handover.md) | **交接文档（含未完成清单）** |
| [11-progress-and-quality.md](docs/11-progress-and-quality.md) | 改动说明、验证方案、实测数据 |
| [12-web-ui.md](docs/12-web-ui.md) | 新版 Web UI 路由、设计方向与进度 |

> 历史文档（调研稿、M0/M1 方案、验收记录）已删。

## 许可证

本项目使用 [MIT License](LICENSE)。

浏览器端内置了 marked、KaTeX、DOMPurify、qrcode-generator 等库，完整版权与许可证文本见
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。Python 依赖、ffmpeg、Whisper 模型和
CUDA 运行库由用户自行安装，遵循各自的上游许可证。

## 使用边界与版权

- 本项目只处理用户有权访问的公开视频/字幕；请遵守哔哩哔哩的服务条款和内容授权范围。
- 不提供视频下载、付费内容绕过、DRM 绕过、弹幕采集或用户信息采集功能。
- 生成的笔记可能包含原视频作者的口述、字幕、截图和公式内容；公开发布或商用前请自行确认授权。
- 仓库不附带任何下载的视频、字幕、截图或生成的课程笔记。`data/`、`notes/`、`secrets/` 和
  `config.yaml` 已在 `.gitignore` 中排除。
- transNote 与哔哩哔哩及其关联公司无隶属或背书关系；相关商标归各自权利人所有。

## 安全

请勿在 Issue、截图或日志中粘贴 API Key、Cookie、SESSDATA 或完整的本地路径。安全问题请按
[SECURITY.md](SECURITY.md) 私下报告。

## 参与贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md)。提交前请确认没有把 `data/`、`notes/`、`secrets/`、
`config.yaml` 或生成产物带进仓库。

