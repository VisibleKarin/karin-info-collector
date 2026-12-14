# AI 使用说明（程序对外接口）

本文件写给接手的 AI：怎么读状态、怎么探测新网站、怎么改配置、怎么解释失败。面向人的上手步骤在项目根 `README.md`，日常操作在 `公告采集/使用说明.md`。

## 1. 一条命令看现状

```powershell
python 公告采集/流程.py status --json
```

稳定字段：

| 字段 | 含义 |
|---|---|
| `version` / `python` / `home` | 版本、解释器、程序目录 |
| `sites[]` | 每个站点的 `id`、`name`、`enabled`、`columns`，以及上次扫描的 `last_pages`、`last_notices`、`last_complete`、`last_errors` |
| `groups` | 活跃公告组总数，`archived`、`ignored`、`pending`（待采集/采集中/待更新） |
| `notices.by_status` | 数据库里每条公告的状态计数 |
| `missing_archive` | 硬盘上目录丢失的已归档公告数 |
| `ledger` | 台账行数、次要数、不保留数 |
| `pending_delete[]` | 待用户确认删除的 `no`、`title`、`path` |
| `trash` | 回收站批次数与目录数 |
| `last_run` | 最近一次运行的编号、时间、是否完整、新增/更新/各类异常数量 |

不带 `--json` 时输出同样内容的中文摘要。`status` 只读、不联网、不改表。

## 2. 适配新网站

1. 先探测目标栏目页：

```powershell
python 公告采集/流程.py probe "https://example.edu.cn/tzgg.htm"
```

返回 JSON：

- `final_url`、`bytes`、`charset`、`title`：确认抓到的是列表页而不是登录页/404。
- `containers[]`：按包含的公告链接数排序的候选容器，每项 `selector`（如 `div.news-list`）、`article_links`、`selectable`。优先选 `selectable=true` 且数量接近页面实际条目的。
- `samples[]`：最可能的公告条目（标题+网址），用来核对 `article_url_pattern`。
- `pagination[]`：识别到的翻页链接；若为空但页面有“下一页”，需要手工写 `pagination_selector`。
- `dates[]`：页面上出现的日期样式，决定 `date_selector` 是否必要（默认在整行文本里找日期）。

2. 把结果写进 `配置/网站配置.json` 的 `sites[]`。字段含义：

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 是 | 稳定英文标识，命令 `--sites` 用它；改了会丢按站点统计 |
| `name` | 是 | 显示名；归档来源默认用它，可用 `archive_label` 覆盖 |
| `enabled` | 否 | 默认 true；停用保留旧档案与忽略记录 |
| `list_urls` | 是 | 一个站点的多个栏目，全部遍历；`column_labels` 可给每个栏目中文名 |
| `list_selector` | 是 | 列表容器选择器；解析不到会报“栏目结构不匹配”而不是当作没有公告 |
| `row_selector` | 否 | 容器内每条记录的选择器，默认 `li` |
| `link_selector` | 否 | 每条记录里的链接，默认 `a[href]` |
| `title_selector` | 否 | 标题节点，默认取链接文本；链接的 `title` 属性优先 |
| `date_selector` | 否 | 日期节点，默认整行文本；找不到日期会显示“日期待核” |
| `article_url_pattern` | 否 | 判断公告详情的正则，默认 `/info/\d+/\d+\.html?$` |
| `pagination_selector` | 否 | 翻页容器，默认 `.p_pages a[href], .pagebar a[href]` |
| `pagination_url_pattern` | 否 | 翻页网址正则；给了就不再按栏目路径推断 |
| `content_selectors` | 是 | 正文选择器候选，依次尝试；都失败判“未识别正文” |
| `title_suffixes` | 否 | 去掉标题尾部的站点名 |

3. 试跑并验证：

```powershell
python 公告采集/流程.py run --sites <新id或序号>
```

看 `最新运行结果.md`：页数、网址数是否符合预期；`完整` 与否；异常项目里的原因。选择器写错时报告会明确说“栏目结构不匹配/未识别到任何公告”，不会伪造“0 条新增”。

4. 修改代码后必须跑全部测试（见第 6 节），并只递增 `程序/版本.py` 的小版本号（除非用户另有要求）。

## 2.5 需要登录的网站（当前未支持，先征询用户）

现状：四个在采站点都是公开页面，程序只发普通 HTTP 请求，没有登录能力。**遇到必须登录才能看的栏目，不要自行实现，也不要把“看不到内容”写成“0 条新增”**：先告诉用户该站需要登录、当前不支持，再由用户决定是否接入。

用户同意接入时，按以下优先级选方案，并在动手前确认三件事：是否允许用其账号自动采集（站点条款/频率）、用哪种方式、登录态过期时是否接受每次手动重登。

| 优先级 | 方式 | 适用 | 代价 |
|---|---|---|---|
| 1 | Playwright `launch_persistent_context` + 专用配置目录 | 大多数 SSO/验证码场景，日常最稳 | 需要可见窗口人工登录一次；目录等同凭据 |
| 2 | `chrome --remote-debugging-port` + `connect_over_cdp` | 想用自己的浏览器界面/插件 | 必须带参数启动，不能附加到已开的普通 Chrome；端口有被本机进程接管的风险 |
| 3 | 导出 `storage_state.json` 复用 | 可无头、可重复冷启动 | 过期要重新导出，文件本身是凭据 |
| 4 | 用户人工登录后导出网页/PDF | 低频、条目少 | 不能自动化 |

实现约定（若未来落地）：

- 站点配置增加 `auth` 段：`mode`（`none`/`persistent`/`cdp`/`storage_state`）、`profile_dir` 或 `storage_state`、`login_marker`（登录后才出现的元素或文字）。默认 `none`，其余站点行为不变。
- 增加 `login <站点>` 命令：打开可见窗口让用户登录，回车确认后把登录态留在专用目录；`run` 时按 `auth.mode` 选择会话，未配置就维持现在的无头请求。
- 登录态失效要能识别：出现统一认证跳转、`login_marker` 消失、页面标题含“登录”时，记为“需要登录，未采集”，退出码 2，并在报告“异常项目”里单列；不得当作空列表或 0 条新增。
- 凭据红线：不保存账号密码，不做验证码识别/绕过；`profile_dir` 与 `storage_state` 放在 `公告采集/数据/` 下并确保被 `.gitignore` 排除，不进网盘同步；CDP 只绑 `127.0.0.1`、随机端口、用完即关。
- 验证方式：先用本地假登录页写测试（未登录返回登录页、登录后返回列表），再对真实站点小范围 `run --sites`；自动化测试不得依赖真实账号。

## 3. 检查与维护命令

| 命令 | 用途 | 是否联网 |
|---|---|---|
| `check` | Python/Node/Playwright/浏览器 + 各站连通性；全不通返回 2 | 是（只取首屏 2KB） |
| `ledger` | 按台账执行前置动作并重写表格；返回 `{written, rows}` | 否 |
| `trash 编号...` | 把“不保留”的存档移入回收站；**唯一删除入口** | 否 |
| `report` | 用当前状态重写 `最新运行结果.md` | 否 |
| `sites` | 打印完整网站配置 JSON | 否 |
| `ignore/restore 编号...` | 整组忽略/恢复（台账外的手工操作） | 否 |

台账语义：只有“是否次要/是否保留/备注”三列由用户填写；`是否保留=否` 永不自动删；`=是` 且回收站有则自动搬回。程序在每次 `run` 前执行幂等前置，用户手改目录时以磁盘为准，只提示不代改。

## 4. 每轮报告

唯一报告：`公告采集/最新运行结果.md`。开头是固定键值摘要（运行编号、时间、状态、范围、新增/更新/保存、异常计数、台账行数与待删除数），随后是新增表格、更新表格、检查范围、台账段和异常项目。表格列固定为“日期｜来源｜公示｜附件或链接｜分类及状态”，其中“附件或链接”会区分直接附件份数、云盘数、普通链接数；访问失败写成“待核实”而不是“没有”。

程序退出码：`0` 完整；`2` 有网络/采集/核验未完成；`1` 启动失败或已有进程。

## 5. 错误语义与红线

- 网络错误经 `explain_error` 归一：DNS、超时、TLS、403/404/429/5xx 都有中文原因和建议；不关闭证书校验，不用忽略异常换取“成功”。
- `run` 开始先做连通性预检：全部不可达时跳过逐页重试，仍写报告并返回 2；部分不可达继续，失败项进“异常项目”。
- 不进入云盘链接、不执行页面 JS、不做 OCR、不猜测日期或分类；分类不明归“其它”。
- 删除只经 `trash`，且必须先有用户确认；不得为了“整洁”自动删档案或台账行。

## 6. 测试

```powershell
python 公告采集/程序/测试/test_standalone.py
python 公告采集/程序/测试/test_filtering.py
python 公告采集/程序/测试/test_site_selection.py
python 公告采集/程序/测试/test_workflow.py
python 公告采集/程序/测试/test_reappear.py
python 公告采集/程序/测试/test_ledger.py
python 公告采集/程序/测试/test_ai_tools.py
```

共 61 项。逐个直接运行；`unittest discover` 会因中文模块名导入失败。测试全部在临时目录和内存库上跑，不碰真实档案。
