# Agent 素材采集器

一个在本地运行的采集工具，从 GitHub、LINUX DO、V2EX、掘金、CSDN 五个社区里，按你指定的时间范围挖出 AI Agent 方向的帖子和项目，附带各平台的热度数据，导出为 Markdown 和 Excel，也可以在本地网页里启动和浏览。

它的用途是给内容创作找选题素材，而不是做全站热榜。

## 历史记录与动态标签

项目根目录的 `history.db`（SQLite，已加入 `.gitignore`）记录每条素材首次出现的时间和每次运行时的热度快照。每次采集结束后，每条素材会带一个「动态」标签：

| 标签 | 含义 |
|---|---|
| 🆕 新上榜 | 历史里从没出现过 |
| 📈 热度飙升 | 见过，但相对上一次涨幅达到阈值 |
| 老面孔 | 变化不大。Excel 里整行灰字，网页默认隐藏（可取消“隐藏老面孔”） |

对比基线是至少 12 小时之前的快照，同一天重复跑不会把刚看过的全标成老面孔。飙升阈值在 `config.yaml` 的 `history.surge` 里按来源配置：

| 来源 | 默认阈值 |
|---|---|
| GitHub | 增量不少于 100 星且增幅不少于 10%，或折算日增量不少于 800（防止几十万星的老库每天都触发） |
| LINUX DO | 回复 +10 或点赞 +10 |
| V2EX | 回复 +6 |
| 掘金、CSDN | 点赞加收藏 +15 或评论 +5 |

**首次使用**：历史库是空的，第一次运行所有素材都显示“无对比基线”。可以用已有的输出打底：

```bash
python collect.py --seed-history output/2026*
```

注意旧运行里排名靠后、当时没有展示给你的素材也会被记成“见过”。

**试运行**：`--no-record`（网页里勾选“试运行”）仍会对比历史打标签，但不把这次结果写进历史库，也不更新评论缓存。

**评论名额**：新上榜和飙升的素材优先抓评论；名额没用完时，再用没有缓存、评论数不少于 3（GitHub 不限）的老面孔补，不够就不硬凑。已经抓过评论的老面孔直接复用历史缓存（默认 14 天有效），不发请求也不占名额。CSDN 永久不采集评论。

**V2EX 同作者去重**：同一作者发的标题高度相似的帖子（相似度不低于 0.5）只保留评论最多的一条，备注里标明重发次数。

## GitHub 英文翻译

GitHub 的英文摘要和代表评论会用免费的谷歌翻译接口（`translate.googleapis.com`，不消耗 Token）翻成中文，Excel 里直接显示译文，备注列标明“已翻译”；网页里摘要和每条评论下面有可折叠的英文原文。

- 中文占比超过 20%、或几乎没有英文的文本不翻
- 译文按原文哈希缓存在 `history.db`，同一段文字只翻一次；试运行也会写翻译缓存
- 翻译失败或超时时保留原文，不阻塞流程，并记入「问题日志」；连续失败 4 次就停止翻译，避免被限流后还一条条等超时
- 复用 `.env` 里的 `PROXY_URL`。这个接口在国内通常需要代理；沙箱里没有代理时实测会返回 429
- `config.yaml` 的 `translate.enabled` 是总开关，命令行加 `--no-translate` 可临时关闭

## Excel 的汇总页和问题日志页

Excel 现在是：**汇总**（第 1 页）、全部、各来源、**问题日志**（最后 1 页）。

汇总页有四块：本次运行信息（时间范围、正式或试运行、耗时、各来源的对比基线时间、翻译情况）；各社区统计（总收录、🆕📈老面孔数、过滤和去重数、评论成功复用跳过失败数，带合计）；本期涨星 Top 5；本期飙升清单。

涨星 Top 5 只看 GitHub，每一行都标明数字口径：对比历史快照的实测增量，或 Trending 榜单里的涨星；只有近 30 天新建的仓库才允许用“总星数除以年龄”的估算，并排在实测之后。老仓库的估算值只是历史均值，不参与排名。

问题日志记录列表抓取、评论抓取、回复数校准、翻译环节的所有失败、跳过和警告：时间、来源、阶段、目标标题和链接、错误分类、状态码、响应摘要（`cf-mitigated`、`retry-after`、响应片段）。用 `--resume` 重试成功的条目会从日志里消失。同一目标的多次相同失败合并成一行。原始数据也存在每次运行目录下的 `issues.json`。

## V2EX 回复数

sov2ex 返回的回复数是索引快照，常常偏低甚至为 0。现在筛选后会用官方接口 `topics/show.json?id=` 逐条校准（上限由 `refresh_replies_max` 控制），校准失败的记入问题日志。历史库里的 V2EX 旧数据回复数不精确，不会当作对比基线；对比时数值变少一律按没有增长处理，不再出现“-15 回复”。

## 耗时与并行

第一阶段（抓列表）里各来源访问的是不同站点，所以默认并行采集（`config.yaml` 的 `parallel_sources`，设成 1 恢复逐个采集）：总耗时取决于最慢的来源，而不是所有来源相加。评论阶段仍是逐个来源进行。

终端和 Excel「汇总」页的第 ⑤ 块会列出每个来源、每个阶段的耗时，并拆成：请求之间的礼貌间隔、失败后的重试退避、真正等网络的时间、重试和异常次数。哪个阶段最慢、慢在哪，一眼能看出。

遇到 Cloudflare 人机验证页（`cf-mitigated`）时只短等 10 秒重试一次，不再像限流那样退避几分钟。

LINUX DO 默认每次请求间隔 5 到 8 秒，三个板块在 3 天窗口里大约要翻 50 页，所以它通常是最慢的来源。

## 历史库备份

每次正式运行前会把 `history.db` 复制成 `history.db.bak`（滚动覆盖）。历史库是“新上榜/飙升”对比的唯一依据，误删后把 `.bak` 改回 `history.db` 即可；也可以用 `--seed-history output/2026*` 重新打底。

## CSDN 摘要与发布时间

CSDN 搜索接口对发布超过一天的文章只返回日期（00:00），摘要为空。入选之后会逐篇读文章页的 `meta description` 和 `datePublished` 补全（`enrich_max` 控制篇数）。文章页有 JavaScript 防护，可能返回 521：连续失败 2 次就停止，原因记入问题日志，这时摘要和精确时间会缺失。

## 跨平台共振（第一档）

同一个 GitHub 项目同时出现在多个平台，往往就是本期最值得写的选题。纯规则，不用 AI，只用两类**强信号**把帖子和仓库连起来，再用并查集成组：

1. 主帖或摘要里的 `github.com/owner/repo` 链接（V2EX 从完整正文取，LINUX DO 在评论阶段从主帖 HTML 的链接取，不增加请求）
2. 标题里连续 1 到 3 个词拼起来，归一化后等于某个仓库名（`T3 Code` 对上 `t3code`，`Magpie` 对上 `yetone/magpie`）

**评论区里的链接绝不参与合并**：有人在评论里提一嘴竞品，不能让两个无关的帖子粘成一组。

不同平台数不少于 2 才算共振，会打上 `跨N站共振` 标记。防误撞的规则：

- 仓库名短于 5 个字符不做标题匹配；通用词（agent、skills、claudecode、codex 等）不匹配；名字能完全拆成通用词的也不匹配（`agent_skills`、`claude-desktop`）
- 一篇帖子提到超过 3 个不同仓库，当作合集或周刊，不参与合并，原因记在 `extra.resonance_skip`
- 两个作者有同名仓库，分不清是哪个，不连
- 帖子已经明确链接到别的仓库，标题里的同名词不再连
- GitHub 仓库自己 README 摘要里的链接不算

共振在两处生效：Excel 多了「共振」列和「共振话题」页（一行一篇，按话题分组，写明依据），「全部」页按共振、飙升、新上榜、老面孔的顺序排；评论名额把共振的素材和新上榜、飙升同等优先；Markdown 开头有话题清单，网页有紫色徽标和「共振」标签页（共振的老面孔不会被“隐藏老面孔”藏掉）。`config.yaml` 的 `resonance` 可调。

**能力边界**：论坛帖子的完整正文只有 V2EX 全量可取，LINUX DO 只有评论名额内的帖子能取到主帖链接，掘金和 CSDN 基本拿不到链接、只能靠标题匹配。没有仓库的产品（只在论坛里被讨论的闭源软件）这一档找不到，那是第二档（标题专有名词重合），目前没做。

## 代理开关

`config.yaml` 里每个来源各有一个 `use_proxy`，默认沿用 `.env` 里的 `PROXY_URL`。LINUX DO 的列表和评论都读它自己的开关。代理出口被 Cloudflare 盯上时，可以改成 `false`，或运行时临时加 `--direct linux_do`（逗号分隔可指定多个来源）。每次运行开头会打印各来源实际走代理还是直连。

## LINUX DO 的 Cloudflare 浏览器兜底

LINUX DO 偶尔对纯 HTTP 客户端返回 `403 cf-mitigated=challenge`。这是隐形 JS 质询，不是 IP 被封（你的 Chrome 能直接打开），curl_cffi 这类客户端过不去。

做法（`config.yaml` 里 LINUX DO 的 `cf_browser_fallback`，默认开，网页和命令行都读它）：

1. 平时照常走轻量 HTTP，只有检测到 `cf-mitigated` 质询才启动本机 Chrome
2. 隔离：独立随机端口、全新的临时 `user_data_dir`、不读 DrissionPage 自带的配置，所以不会碰你正在用的 Chrome 窗口和登录态；走和 LINUX DO 一致的代理或直连设置；结束时关闭并删除临时目录
3. 用浏览器**顶层导航直接打开被质询的 `.json` 地址**过盾（质询挂在 `.json` 接口上，打开首页不会触发，也拿不到 `cf_clearance`），页面内容解析成合法 JSON 才算通过。之后列表和评论优先在页面里用 `fetch` 取（带 Discourse 前端的请求头）；`fetch` 被拒就自动改用同一标签页导航读 JSON。保持原来的 5 到 8 秒请求间隔；列表和评论共用同一个浏览器，只过一次盾
4. 默认直接弹可视窗口，最多等你手动点 120 秒；`cf_browser_headless: true` 时先无头 30 秒再弹窗口。中途凭证过期会自动重新过盾，这时只等 20 秒

相关配置：`cf_browser_headless`（默认 false，直接弹可视 Chrome，实测约 2 秒过盾；true 则先无头）、`cf_browser_wait_sec`、`cf_browser_manual_wait_sec`（首次过盾等人工点击，默认 120 秒）、`cf_browser_recheck_wait_sec`（浏览器已启用后中途再遇质询的等待，默认 20 秒）、`cf_browser_chrome_path`（Chrome 装在非默认位置时填）。命令行加 `--no-cf-browser` 临时关闭。兜底是否启用、过盾花了多久、失败原因都会写进「问题日志」；过盾超时会写明“未通过”，并带上当时的页面标题、网址、有没有拿到 `cf_clearance` Cookie（只报有无，不打印值），以及 `readyState`、Cookie 个数、Chrome 版本、走代理还是直连，耗时表里会标出有几次请求走了 Chrome。

**持久 profile（`cf_browser_profile_dir`，默认 `.cache/chrome-linux-do`）**：以前每次运行都开一个全新的临时 profile，等于每次都要从零过一次盾；Cloudflare 偶尔会卡在「Just a moment…」直到超时，这一轮 LINUX DO 就整源为空。现在复用一份独立的 profile，Cookie 留到下次运行，过一次之后通常几秒就能直接读到 JSON。它仍然是你平时那个 Chrome 之外的独立目录，不碰登录态、扩展和标签页；`.cache/` 已在 `.gitignore` 里。Cookie 失效或一直过不了盾时，加 `--cf-reset` 清空它重来。

**`cf_browser_follow_system_proxy`（默认 false）**：Chrome 默认会自己读系统代理，而 Python 客户端是直连时就等于两边出口 IP 不一致——Cloudflare 看在眼里，一边过盾一边继续质询。所以直连时会给 Chrome 加 `--no-proxy-server`，让两边走同一条路。只有你确实希望浏览器单独走系统代理时才改 true。

质询页还有个小毛病：JS 跑到一半会话断了，页面就永远停在「Just a moment…」。所以 20 秒还没过、又一个 Cookie 都没拿到时会自动重新导航一次，让它重跑。

需要安装 DrissionPage：`pip install -r requirements.txt`。没装也能跑，只是兜底不可用，问题日志里会提示。浏览器兜底每次启动 Chrome 要几秒到几十秒，所以只在被质询时才用。

## 主题（换一个方向采）

默认采集 AI Agent。想采别的方向，不用改 `config.yaml`，加一份主题档案就行：把 `topics/xxx.yaml` 写好后用 `--topic xxx` 选取，主题里没写的部分（评论配额、翻译、共振、历史库结构）都继承主配置。

```bash
python collect.py --list-topics
python collect.py --topic seo_agent --days 30 --sources juejin,github --no-record
```

网页左侧有主题下拉，选中后直接开始采集；来源勾选会跟着主题的 `default_sources` 自动调整，想临时多采一两个来源自己再勾上就行。

已内置 `seo_agent`（SEO Agent：传统 SEO、GEO/AEO 等 AI 搜索优化、工具与 Agent 化实践，不含黑帽与代运营）、`ai_agent_core`（AI Agent 核心概念），以及 Agent Harness、AI 编程选型、AI 办公自动化、MCP/Skills、个人知识库/RAG、AI 搜索/信息收集、Skill 接入、仓库改代码 Skill、去 AI 味改写 Skill、前端 UI/UX 设计 Skill、个人 AI 助理等主题；这些主题默认采集最近 30 天的五个来源。选择一个主题运行，例如：

```bash
python collect.py --topic ai_agent_core
python collect.py --topic agent_harness
python collect.py --topic ai_coding_tools
python collect.py --topic ai_office_automation
python collect.py --topic mcp_skills
python collect.py --topic personal_rag
python collect.py --topic ai_research_intel
python collect.py --topic skill_integration
python collect.py --topic repo_code_skill
python collect.py --topic humanize_writing_skill
python collect.py --topic frontend_uiux_skill
python collect.py --topic personal_ai_assistant
```

各主题用平台检索短语发现素材，再用主题关键词筛选；配置里的 P0/P1/P2 是目标内容偏好，目前不会改变采集器的排序顺序。

`seo_agent` 演示了主题档案能做的几件事：

- `keywords` 覆盖全局词表；`keyword_regex` 支持需要上下文的词，比如英文 `GEO` 必须和 SEO/AI/LLM/perplexity 等词在同一段里才算，避免 `geo location` 这类地理词误撞
- `exclude_title_regex` 是标题黑名单，这个主题用它挡掉代做 SEO、包上首页、站群、蜘蛛池这类广告
- `exclude_text_regex` 连摘要/正文片段一起查：有些软广标题写得很正经（「GEO 优化公司怎么选」），服务商名和招商话术只在摘要里。这个主题给掘金单独配了一份
- `exclude_*` 这类黑名单是**继承父配置再追加**的，主题里少写一条不会把 `config.yaml` 里的招聘/广告黑名单冲掉
- `default_sources` 限定这个主题默认跑哪几个来源：`seo_agent` 只有 GitHub、V2EX、掘金。CSDN 的搜索结果几乎全是同一天群发的 AI 洗稿，LINUX DO 要过 84 次 Cloudflare 才能换回几条卖课贴，都不划算；需要时仍可用 `--sources` 显式打开
- 每个来源可以覆盖检索词：掘金同时走 `SEO` 标签和关键词检索（GEO、SEO Agent 的文章多半不打 SEO 标签），并用 `max_per_author` 限制同作者篇数（代理商矩阵号会一天连发好几篇）
- `require_title_match: true`：只认标题命中，且只对这个来源生效。V2EX 帖子里大量是简历和项目介绍，正文顺带写一句 SEO 也会被收进来；打开这个开关后实测从 53 条噪声变成 4 条真内容

表格里的「命中关键词」已去重：英文 `GEO` 有正反两条上下文正则，同一段文本可能同时命中，以前会显示成 `GEO, GEO`。

历史库按主题分开：`history.db` 是默认主题，`history.seo_agent.db` 是 SEO 主题，互不干扰（都已在 `.gitignore` 里）。输出文件名会带上主题，如 `11-04~12-04 SEO Agent 技术素材采集.xlsx`。

## 当前进度

- 已完成：五个来源的列表采集、关键词筛选、热度指标、网页启动与浏览、Markdown 和 Excel 导出；GitHub、LINUX DO、V2EX、掘金四个来源的代表评论采集（含断点续跑）
- 尚未实现：CSDN 评论采集、SQLite 存储、评分排序、LLM 提炼观点

## 评论采集（第二阶段）

列表阶段结束后，只对每个来源热度靠前的少量帖子抓代表评论（默认 GitHub 12、LINUX DO 10、V2EX 10、掘金 8，共约 40 条，可在 `config.yaml` 的 `comments.quota` 调整）。

| 来源 | 每条素材的请求数 | 取法 |
|---|---|---|
| LINUX DO | 1 | 回复不超过 20 楼取全部；更多时用 `filter=summary` 取精选热门回复。解析前先剥离引用块，避免“引用长文加两字回复”混过过滤 |
| V2EX | 1 | 接口没有点赞数，用“该楼层作者在后续楼层被 @ 的次数”加字数、转折词排序 |
| 掘金 | 1 | 取点赞最高的评论 |
| GitHub | 3 | README 摘要写进 `summary`；`top_comments` 只放高互动 Issues（排除 PR）和 Release，并标明类型。最新 Release 距今超过 60 天时，优先展示近 30 天内有更新的高互动 Issue，没有再退回展示 Release |

筛选规则：去掉引用、链接、标点后少于 15 字的评论，以及“感谢分享、+1、分母、前排”这类水评；按点赞取前 5 条，另外保留回复最多的一条，以及含“但是、踩坑、不建议、翻车”等转折词的评论，因为选题价值常在分歧里。

每处理完一条就写入 `comments_state.json`，状态为 `done`、`skipped`（没有符合条件的评论）或 `failed`。同一来源连续失败 3 次会停止该来源。中断或失败后用 `--resume` 只补做未完成的部分：

```bash
python collect.py --resume 20261130_153000
```

不想抓评论时加 `--no-comments`。Excel 的“代表评论”列只放前 3 条、单条约 120 字，完整评论在网页展开区和 Markdown 里。

## 各来源的采集方式

| 来源 | 方式 | 需要的凭证 | 说明 |
|---|---|---|---|
| GitHub | Search API 双轨加 Trending 日榜、周榜 | Token（建议配置） | 新项目轨道：近 30 天创建、窗口内有推送、star 不低于 50；活跃大项目轨道：窗口内有推送、star 不低于 500；Trending 榜单按 Agent 关键词过滤。内置反刷星黑名单，排序按日均涨星而不是总星数 |
| LINUX DO | 读取板块 JSON 列表，用 curl_cffi 模拟浏览器 | 视网络而定 | 有 Cloudflare 防护，可能需要代理或浏览器 Cookie |
| V2EX | 第三方搜索服务 sov2ex 加官方节点接口 | Token（可选） | 没有浏览量数据；不配 Token 时每个节点只能取最新 10 条 |
| 掘金 | 标签最新流接口 | 无 | 只能使用掘金真实存在的标签 |
| CSDN | 搜索接口 | 无 | 发布时间只精确到天，批量生成的水文较多 |

掘金、CSDN 和 sov2ex 都是非官方接口，字段可能随时变化。

## 安装

需要 Python 3.10 及以上。

```bash
git clone <本仓库地址>
cd <仓库目录>
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

macOS 上通过 Homebrew 安装的 Python 不允许直接全局安装依赖，所以要先建虚拟环境。以后每次打开新终端，都要先进入项目目录并执行 `source .venv/bin/activate`。

## 配置凭证

编辑 `.env`，等号后面直接填值，不加引号和空格。所有项都可以留空。

| 变量 | 说明 |
|---|---|
| `GITHUB_TOKEN` | 在 GitHub 的 Settings、Developer settings、Personal access tokens (classic) 生成，不需要勾选任何权限 |
| `V2EX_TOKEN` | 在 v2ex.com/settings/tokens 生成 |
| `LINUXDO_COOKIE` | 登录浏览器后，从 linux.do 请求的 Request Headers 里复制 `cookie` |
| `LINUXDO_UA` | 同一请求里的 `user-agent`，需要和 Cookie 一起填 |
| `PROXY_URL` | 代理地址，作用于 `config.yaml` 中 `use_proxy: true` 的来源。端口要跟当前用的客户端对上：Clash Verge 的混合端口是 `7897`，v2rayN 是 `10808`（界面上写着「本地:[mixed:10808]」）。换客户端后忘了改这里，所有走代理的请求都会挂在 TLS 握手（`UNEXPECTED_EOF_WHILE_READING`） |

`.env` 已在 `.gitignore` 中，不会被提交。Cookie 等同于登录身份，不要发给别人。

**使用提醒：** 为保持 LINUX DO 采集正常，请每天刷新一次 `.env` 中的 `LINUXDO_COOKIE` 和 `LINUXDO_UA`。

## 使用

### 网页方式

```bash
python server.py
```

浏览器会自动打开 `http://127.0.0.1:8765`。在页面里选择时间范围、口径和来源，点击开始采集，可以实时查看日志，完成后在页面里按来源浏览、搜索和排序，也可以下载 Excel 和 Markdown。左侧有历史记录。

服务只监听本机，同一时间只运行一个采集任务。终端窗口需要保持打开。

### 命令行方式

```bash
python collect.py --days 3
python collect.py --hours 24 --mode active
python collect.py --start 2026-11-20 --end 2026-11-25
python collect.py --days 3 --sources github,juejin
```

| 参数 | 说明 |
|---|---|
| `--days` / `--hours` | 从现在往前推的时间范围，默认 3 天 |
| `--start` / `--end` | 指定起止时间，如 `2026-11-20` 或 `2026-11-20T08:00`，按东八区解析 |
| `--mode` | `created` 只要窗口内新发布的，`active` 包含窗口内有更新或回复的旧帖 |
| `--sources` | 逗号分隔，可选 `github,linux_do,v2ex,juejin,csdn`。不填时用主题的 `default_sources`，主题没限定就是全部五个 |
| `--topic 名字` | 用 `topics/<名字>.yaml` 的主题档案，如 `--topic seo_agent`；`--list-topics` 列出全部并显示各自的默认来源 |
| `--no-comments` | 只采集列表，不抓评论 |
| `--no-translate` | 不翻译 GitHub 的英文内容 |
| `--resume 运行ID` | 接着某次采集继续抓评论，只重试未完成和失败的 |
| `--no-proxy` | 忽略 `.env` 里的代理，排查网络时用 |
| `--no-proxy-check` | 跳过启动时的代理预检。默认会先发 1 个请求探一下：端口没人监听、或端口通了但建不起隧道，就直接中止并说明怎么改，不再让每个来源各重试 4 次 |
| `--direct 来源` | 这次运行让指定来源直连、不走代理，如 `--direct linux_do` |
| `--no-record` | 试运行：对比历史打标签，但不写入历史库 |
| `--seed-history 目录...` | 用以前的输出给历史库打底，然后退出 |

## 输出

每次运行在 `output/<时间戳>/` 下生成：

- `MM-DD~MM-DD 技术素材采集.xlsx`（起止同一天时只写一个日期，如 `11-30 技术素材采集.xlsx`）：「全部」加各来源各一个工作表，带筛选和冻结首行，时间为真实日期格式
- `MM-DD~MM-DD 技术素材采集.md`：运行情况加各来源的素材表格；文件名里的日期是本次采集的时间范围。以前生成的 `result.xlsx`、`result.md` 网页仍然能下载
- `posts.json`：统一结构的完整数据，包含精确时间、各项指标、命中关键词、代表评论和评论状态
- `comments_state.json`：评论阶段的逐条状态，供断点续跑使用
- `stats.json`：时间窗口、各来源的请求数、抓取数、保留数、状态和提示

## 调整筛选规则

在 `config.yaml` 中修改：

- `keywords`：Agent 关键词白名单，帖子标题或摘要命中其中之一才会保留
- `exclude_title`：标题含这些词的帖子会被过滤，如招聘、培训、课程
- `sources`：各来源的搜索词、翻页深度、最低 Star、V2EX 屏蔽节点、掘金标签等

## 常见问题

**LINUX DO 返回 403。** 如果响应头里有 `cf-mitigated=challenge`，说明出口 IP 被 Cloudflare 要求人机验证。可以让脚本走和浏览器相同的代理，或者填入浏览器的 Cookie 与 User-Agent。`cf_clearance` 会过期，也和 IP 绑定，换网络后需要重新复制。

**掘金结果很少。** 掘金使用标签流，只有 Agent、MCP、AI编程、Claude、Cursor、LLM、AIGC 等真实存在的标签有效，其余靠关键词二次筛选。

**排查网络问题。** 运行 `python diagnose.py`，会输出掘金翻页情况和 LINUX DO 被拦截的具体响应。

**LINUX DO 的浏览器兜底一直过不去。** 运行 `python diagnose_cf.py`，它会用和采集完全相同的启动参数开一次 Chrome，依次打印：直连和走代理各自的**出口 IP**（换过代理客户端、开了 TUN 或智能分流时，这两条路常常不是同一个 IP，Cloudflare 就会一边放行一边继续质询）、`challenges.cloudflare.com` 等关键地址能否访问（质询脚本加载不出来，页面会永远停在 Just a moment）、Chrome 版本和启动耗时、打开页面后每秒的 `HTTP 状态 / 标题 / readyState / 正文长度 / iframe 数 / Cookie 名字`，最后存一张截图到 `output/cf_debug_*.png` 并给出结论。窗口里卡在「确认您是真人」就点一下；如果卡在转圈且一个 Cookie 都没有，那多半是节点在丢连接，而不是过盾逻辑。想让 Chrome 走系统代理做对比，加 `--system-proxy`；想从零开始排除旧 Cookie，加 `--fresh`；想直接测某个接口，加 `--url https://linux.do/c/develop/4.json`。

## 目录结构

```
collect.py            命令行入口
server.py             本地网页服务
config.yaml           关键词与各来源配置
diagnose.py           网络诊断脚本
web/index.html        网页界面
agent_collector/
  adapters/           五个来源的列表适配器
  comments/           评论抓取、筛选与断点续跑
  history.py          历史库、动态标签、翻译缓存
  resonance.py        跨平台共振
  issues.py           问题日志
  translate.py        免费谷歌翻译
  dedupe.py           同作者重复发帖去重
  export.py           Markdown 与 Excel 导出
  models.py           统一数据模型与时间窗口
  keywords.py         关键词匹配
  http.py             带重试和随机延迟的请求封装
```

## 使用须知

本工具只读取各站点公开可访问的数据，请求间隔带有随机延迟，请控制采集频率，遵守各站点的服务条款。采集到的内容版权归原作者所有，仅建议用于个人选题参考。

## 后续计划

收紧过滤以去除批量水文和疑似刷星的仓库，补上 CSDN 评论，数据入 SQLite，并用 LLM 提炼每条素材的看点、争议和可写角度。
