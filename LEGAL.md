# 许可证、版权与平台条款：初步评估

> 更新时间：2026-11-30  
> 这是一份工程视角的初步梳理，**不是法律意见**。涉及商业使用、公开分发、批量处理或平台投诉时，请咨询有资质的律师。

## 1. 项目代码许可证

transNote 采用 **MIT License**（见根目录 `LICENSE`）。MIT 允许使用、复制、修改、合并、发布、分发、再许可和销售，只要求保留版权与许可声明。

代码侧目前没有发现直接复制自 GPL/AGPL 项目的源码片段。主要依赖是 MIT/BSD/Apache-2.0/Unlicense 等宽松许可证；可选的 CUDA 运行库是 NVIDIA 的专有分发，未随仓库打包。

内置浏览器库的许可证：

| 组件 | 许可证 | 处理 |
|---|---|---|
| marked | MIT | `THIRD_PARTY_NOTICES.md` |
| KaTeX（含字体） | MIT | `THIRD_PARTY_NOTICES.md` |
| DOMPurify | MPL-2.0 OR Apache-2.0 | 按 Apache-2.0 使用，附 `LICENSES/Apache-2.0.txt` |
| qrcode-generator | MIT | `THIRD_PARTY_NOTICES.md`，保留 QR Code 商标声明 |

Python 依赖（typer、rich、pydantic、httpx、tenacity、PyYAML、yt-dlp、faster-whisper、python-docx、FastAPI、uvicorn 等）由用户通过 pip 安装，不随仓库分发源码；其许可证以对应包为准。`ffmpeg` 以独立进程调用，构建可能是 LGPL 或 GPL，用户需自行确认所安装构建的许可证。

**初步结论：代码和内置前端库的许可证风险低**，前提是保留 `LICENSE`、`THIRD_PARTY_NOTICES.md` 和 `LICENSES/Apache-2.0.txt`。

## 2. B 站内容与用户协议

### 2.1 内容版权

B 站课程的视频、音频、字幕、封面、截图和讲课内容，版权通常归原 UP 主或相关权利人所有。transNote 会：

- 读取公开视频的字幕/音频；
- 在本地生成转写、截图和笔记；
- 可能把转写片段和画面文字发送给用户配置的 LLM。

生成笔记不是“无版权”的。它可能包含原视频的口述、字幕、公式、截图和例子，属于对原内容的整理/改编；是否构成合理使用、是否需要授权，取决于使用目的、引用比例、是否替代原作品、是否公开传播等具体事实。

**风险等级：中。** 个人本地学习通常风险较低，但公开上传生成笔记、打包示例、商用或批量分发时风险明显上升。

**当前缓解措施：**

- 仓库不包含视频、字幕、截图或生成笔记；
- `data/`、`notes/`、`secrets/`、`config.yaml` 已 gitignore；
- README 明确提示生成内容可能包含第三方版权，公开发布/商用前需自行取得授权；
- 测试字幕是合成 fixture，不来自真实课程；
- Git 历史中的真实课程笔记已移除。

### 2.2 平台自动化访问条款

哔哩哔哩用户协议包含对自动化访问/批量获取的限制。公开检索到的条款（以官方最新文本为准）包括：

- 《哔哩哔哩弹幕网用户使用协议》4.2.11：未经哔哩哔哩事先明确书面许可，不得以机器人、蜘蛛、爬虫等自动程序/脚本获取平台服务、内容、数据。
- 官方服务条款页面也提到禁止使用自动化工具批量抓取内容。

参考：

- <https://www.bilibili.com/protocal/licence.html>
- <https://www.bilibili.com/blackboard/activity-daPlcyvqd2.html>
- <https://www.bilibili.com/blackboard/activity-qKrC5olzgg.html>

这对 transNote 的**批量/自动化处理**是一个实际风险点。工具本身不授予任何平台许可；用户需要自行判断是否有权这样访问。单集、手动导入字幕、个人学习，与“对整站/大量合集自动抓取”在事实层面不同，但协议文本并不因“个人使用”自动豁免。

**风险等级：中到高（取决于使用方式）。**

**当前缓解措施：**

- 默认 `jobs=1`，不做高并发抓取；
- 有请求间隔和重试，避免高频访问；
- 不绕过付费、会员、DRM 或登录限制；
- 不采集弹幕、用户信息；
- README 明确提示平台条款和批量处理风险；
- 服务默认只监听本机，不作为公开 API/爬虫服务。

**建议：**

- 对公开仓库，避免把“批量抓取/长合集全量”作为核心卖点；
- 在 README 和 Release 说明中保留“仅处理有权访问的内容、遵守平台条款”的提示；
- 如果要商业化或对外提供托管服务，先取得平台/版权方授权并做法律评估；
- 不要提供绕过登录、付费或风控的功能。

## 3. 隐私与数据处理

- 默认只监听 `127.0.0.1`，没有鉴权；不要暴露到公网。
- Cookie、API Key、转写、截图和生成笔记默认保存在本机。
- 使用在线 LLM 时，转写片段、画面文字和提示词会发送给用户配置的模型供应商；供应商可能记录请求。用户应自行确认其隐私政策、数据保留和跨境传输条款。
- 仓库没有遥测/用户追踪代码。
- B 站 Cookie 等同于登录凭证；README、`SECURITY.md` 和界面都提示不要外泄。

**风险等级：低到中。** 主要风险来自用户误配公网监听、把 `secrets/` 或 `data/` 提交到仓库、或在 Issue 中粘贴日志/截图。

**当前缓解措施：**

- 默认 localhost；
- 写请求有 Origin / `Sec-Fetch-Site` 检查；
- 密钥、Cookie、配置、数据、笔记均在 `.gitignore`；
- `SECURITY.md` 明确禁止在公开 Issue 中粘贴密钥；
- 视觉请求不继承文本侧思考强度，减少不必要的数据外发与成本。

## 4. 与同类项目的对比

以下只比较公开 README/许可证层面的做法，不代表对其合规性的法律判断。

| 项目 | 许可证 | README/合规定位 | 对本项目的参考 |
|---|---|---|---|
| [BiliNote](https://github.com/JefferyHcool/BiliNote) | MIT | 多平台视频笔记，功能/部署/商业在线版为主；MIT 许可证 | 功能展示和快速开始值得参考；商业在线版不是本项目目标 |
| [BiNote](https://github.com/yyyzl/bilinote) | MIT | 明确写“仅供个人学习研究，请勿侵权、批量爬取或商业用途”；Cookie 仅本地 | 个人使用免责声明和本地 Cookie 表述值得借鉴 |
| [bilibili-video-summary](https://github.com/Willson-Huang/bilibili-video-summary) | MIT | 有独立版权说明、示例归属、禁止付费/会员绕过、隐私数据流向表 | 版权/隐私章节和“示例需授权”的做法最接近本项目应采用的姿态 |
| [jackwener/bilibili-summary](https://github.com/jackwener/bilibili-summary) | MIT | 功能/技术栈/快速开始较简洁，许可证简单 | 说明 README 可以更短，把细节留给文档 |

共同模式：

1. **MIT 是主流选择**，但 MIT 只解决代码许可证，不解决视频/字幕版权和平台条款。
2. 多数项目都会写“仅供个人学习/研究，不要侵权、批量抓取或商用”。
3. 本地保存 Cookie、不提供账号上传、不采集用户信息，是常见隐私基线。
4. 很少有项目能证明“批量自动抓取”获得平台许可；这类功能通常依赖用户自担风险。

## 5. 风险矩阵

| 风险 | 等级 | 说明 | 建议 |
|---|---|---|---|
| 代码/前端库许可证 | 低 | MIT + 明确 notices | 保留 LICENSE、 notices、Apache 文本 |
| B 站内容版权 | 中 | 生成笔记可能包含原视频表达/截图 | 不附带示例；公开/商用前取得授权 |
| 平台自动化条款 | 中–高 | 协议限制自动/批量获取 | 默认低频；不宣传批量抓取；商用前取得许可 |
| Cookie/API Key 泄露 | 低–中 | 本地文件、日志、截图可能带凭证 | gitignore、掩码、SECURITY、Issue 模板 |
| LLM 数据外发 | 低–中 | 转写/画面会发给供应商 | 明确数据流向；让用户选择供应商 |
| 商标/关联误认 | 低 | B 站、Bilibili、QR Code 等商标 | 加“无关联/归权利人”声明 |
| AI 生成内容版权 | 中 | 中国法院对 AI 辅助作品有保护案例，但侵权/训练数据风险仍在 | 不声称生成内容完全无版权；公开前审查 |

## 6. 结论与建议

**初步结论：**

- 以 MIT 公开**代码**是可行的；当前仓库的代码和内置前端库许可证没有明显阻塞。
- 主要风险不在 MIT，而在 **B 站内容版权、平台自动化条款、LLM 数据外发**。
- “个人学习”声明有价值，但不能替代平台许可或版权授权。
- 只要仓库不附带视频/字幕/笔记，不宣传批量抓取，不提供付费/DRM 绕过，并保留清晰免责声明，公开项目的风险是可控的；商业托管/批量服务则需要进一步授权和法律意见。

**发布前建议：**

1. 保持 `LICENSE`、`THIRD_PARTY_NOTICES.md`、`LICENSES/Apache-2.0.txt` 完整。
2. README 保留“仅处理有权访问的内容、遵守平台条款、不要公开传播他人课程内容”的提示。
3. 不要提交 `data/`、`notes/`、`secrets/`、`config.yaml` 或任何示例笔记/截图。
4. 不在公开 Issue 中接受/展示 Cookie、API Key、完整日志；用 `SECURITY.md` 的私下渠道。
5. 如果要商业化、做在线托管或批量服务，先取得平台/版权方授权，并请律师审阅。
6. 如权利人认为仓库中的文档/示例侵权，提供 Issue 或仓库所有者联系方式，及时删除/调整。

## 7. 参考资料

- MIT License：<https://opensource.org/license/mit>
- Apache License 2.0：<https://www.apache.org/licenses/LICENSE-2.0>
- 哔哩哔哩用户使用协议：<https://www.bilibili.com/protocal/licence.html>
- 哔哩哔哩服务条款：<https://www.bilibili.com/blackboard/activity-daPlcyvqd2.html>
- BiliNote：<https://github.com/JefferyHcool/BiliNote>
- BiNote：<https://github.com/yyyzl/bilinote>
- bilibili-video-summary：<https://github.com/Willson-Huang/bilibili-video-summary>
- jackwener/bilibili-summary：<https://github.com/jackwener/bilibili-summary>
- RAND, *Artificial Intelligence Impacts on Copyright Law*：<https://www.rand.org/pubs/perspectives/PEA3243-1.html>
- Thomson Reuters Practical Law, *AI-Generated Content and Copyright (China)*：<https://ca.practicallaw.thomsonreuters.com/w-042-2994>
