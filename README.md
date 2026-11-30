# Agent 素材采集器

一个在本地运行的采集工具，从 GitHub、LINUX DO、V2EX、掘金、CSDN 五个社区里，按你指定的时间范围挖出 AI Agent 方向的帖子和项目，附带各平台的热度数据，导出为 Markdown 和 Excel，也可以在本地网页里启动和浏览。

它的用途是给内容创作找选题素材，而不是做全站热榜。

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
| `PROXY_URL` | 代理地址，例如 `http://127.0.0.1:7890`，作用于 `config.yaml` 中 `use_proxy: true` 的来源 |

`.env` 已在 `.gitignore` 中，不会被提交。Cookie 等同于登录身份，不要发给别人。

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
| `--sources` | 逗号分隔，可选 `github,linux_do,v2ex,juejin,csdn` |
| `--no-comments` | 只采集列表，不抓评论 |
| `--resume 运行ID` | 接着某次采集继续抓评论，只重试未完成和失败的 |
| `--no-proxy` | 忽略 `.env` 里的代理，排查网络时用 |

## 输出

每次运行在 `output/<时间戳>/` 下生成：

- `result.xlsx`：「全部」加各来源各一个工作表，带筛选和冻结首行，时间为真实日期格式
- `result.md`：运行情况加各来源的素材表格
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
  export.py           Markdown 与 Excel 导出
  models.py           统一数据模型与时间窗口
  keywords.py         关键词匹配
  http.py             带重试和随机延迟的请求封装
```

## 使用须知

本工具只读取各站点公开可访问的数据，请求间隔带有随机延迟，请控制采集频率，遵守各站点的服务条款。采集到的内容版权归原作者所有，仅建议用于个人选题参考。

## 后续计划

收紧过滤以去除批量水文和疑似刷星的仓库，补上 CSDN 评论，数据入 SQLite，并用 LLM 提炼每条素材的看点、争议和可写角度。
