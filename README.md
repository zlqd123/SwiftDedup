# SwiftDedup

多源聚合监控 + 极速去重的可插拔框架：各内容平台由 `platform/` 目录下的
**平台插件**接入，框架自身不含任何具体平台知识。

## 安装与配置

支持 Python 3.11–3.14，CI 在 Windows 与 Linux 上验证。以下命令从仓库根目录执行；
核心测试可以直接在未安装平台插件的干净 checkout 中运行。

Windows PowerShell：

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python -m pip install .
if (-not (Test-Path config\config.yaml)) { Copy-Item config\config.example.yaml config\config.yaml }
.\.venv\Scripts\python -m playwright install chromium
```

Linux（浏览器系统依赖命令适用于受 Playwright 支持的发行版）：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
cp -n config/config.example.yaml config/config.yaml
.venv/bin/python -m playwright install --with-deps chromium
```

Windows 也可以用根目录的 `swift.bat`（默认 `shell` 省内存 profile）或
`swift_base.bat`（强制完整 Chromium 内核，兼容/风控回退）启动；两者退出后都会
把退出码追加到 `data\logs\hub.log`。

已有用户配置时保留原文件，按 [配置示例](<config/config.example.yaml>) 补充需要的字段。
在配置中设置 `api.host`、`api.port`（默认 28801）以及需要的平台插件配置，
再使用虚拟环境中的 Python 执行 `python main.py`。运行数据默认写在 `./data`；
要让数据与源码树分开，设置 `data_root`（或环境变量 `SWIFTDEDUP_DATA`），
浏览器登录态、日志、判重账本与各平台缓存都会跟着它走。浏览器安装步骤准备所需内核，
Linux 的 `--with-deps` 还会安装系统库；
核心单元测试无需浏览器安装、登录、应用进程或平台插件。

## 架构

```
SwiftDedup/
├── main.py                # 编排入口：插件发现 → 共享浏览器 → 平台服务 → 控制台/API
├── monitor/
│   ├── notification.py    # 公共 API：桌面通知（平台插件可调用）
│   ├── core/platform.py   # 平台插件注册表 + 目录自动发现
│   ├── plugin_sdk/        # 可选公共层：面板基类/名单存储/FeedBuilder/浏览器基础
│   ├── process_guard.py   # 启动崩溃日志、端口预检、关窗退出与日志初始化
│   ├── textutil.py        # 零宽/URL/分隔线等公共文本工具
│   ├── dedup/             # 判重引擎：指纹 / 多池竞速 / 信源注册表 / 播种器
│   ├── console.py         # 网页控制台：门户 / 登录 / 配置 / 操作账号
│   ├── sd_api.py          # 聚合管理门面（sd_query/sd_admin mixin）
│   ├── sd_query.py        # 信源查询 / 订阅流
│   ├── sd_admin.py        # 管理 API
│   ├── hub_api.py         # 平台路由统一挂载（add_service/add_registrar）
│   ├── hub_browser.py     # 全插件共享的 Playwright 底层
│   ├── hub_config.py      # 配置读取 + data_root（运行数据根目录）
│   ├── maintenance.py     # 每日维护重启（uptime 判定 + 全平台投票）
│   ├── cleanup.py         # 统一清理调度（缓存/指纹/日志保留期）
│   ├── templating.py      # 页面模板加载
│   └── templates/         # 框架页面模板（HTML/CSS，作为包数据分发）
├── platform/              # 平台插件安装位（git clone 各平台插件仓库到此）
├── tests/                 # 核心回归（unittest discovery）
├── docs/                  # 平台插件开发指南
├── config/                # 运行时配置入口
│   ├── config.example.yaml # 配置示例（入库）
│   ├── config.yaml        # 用户配置（不入库）
│   └── sources.yaml       # 信源映射（不入库）
└── data/                  # 运行数据（不入库；可用 data_root 移到源码树之外）
```

## 平台插件接入

1. 把平台插件仓库 clone 为 `SwiftDedup/platform/`（或其一级子目录）；
2. 启动 `python main.py`，框架自动检测 `platform/` 并注册其中的平台；
3. 按 `platform/` 内各平台 README 填写 `config/config.yaml` 的 `platforms.<name>` 小节。

插件需提供（见 `monitor/core/platform.py` 的注释契约）：

- `name` / `display_name` / `domains` / `manual_url` / `create_service(...)`
- 判重钩子：`publish_ts` / `extract_pid` / `fingerprint_text` / `lottery_filtered`
- 展示钩子：`display_text` / `forward_note` / `image_urls` / `post_link`
- 播种钩子：`iter_seed_cache`

插件还可调用框架的公共 API：`from monitor.notification import notify_login_needed`
（扫码登录提醒；`qr_path` 传本平台二维码路径，`app_name` 可选）。

**想接入一个新平台？** 全部契约、生命周期、钩子语义、数据布局与操作
清单见 [`docs/platform-dev.md`](docs/platform-dev.md)（平台插件开发指南）。

## 端点总表

默认端口见用户配置的 `api.port`（示例 `28801`）。`/data/*` 都是只读查询，
`/api/*` 是管理动作，`/ui/*` 是网页面板。

### 网页面板

| 端点 | 说明 |
|---|---|
| `/` | 入口页（重定向到门户） |
| `/ui/` | 门户（面板导航 + 运行概览） |
| `/ui/login/` | 登录页（扫码） |
| `/ui/config/` | 配置编辑（多数项需重启进程生效；另有少数项可热改） |
| `/ui/opener/` | 操作账号页（打开账号页 / 二维码） |
| `/ui/opener/{平台}` | 让共享浏览器打开指定平台的账号主页 |
| `/ui/sd/` | 信源管理面板（信源编排 / 判重日志关联时间轴 / 别名账本 / 抓取名单） |
| `/ui/events/` | 信源事件面板（重要事件流 / 判重明细） |
| `/ui/{平台}/` | 平台自有监控面板（由平台插件注册，见插件仓文档） |

### 基础与健康

| 端点 | 方法 | 说明 |
|---|---|---|
| `/health` | GET | 健康检查（含判重引擎状态摘要） |

### 登录

| 端点 | 方法 | 说明 |
|---|---|---|
| `/api/login/status` | GET | 各平台登录状态汇总 |
| `/api/login/{平台}` | POST | 触发指定平台登录（出二维码）；body 可带 `manual` 等 |
| `/data/login/qrcode/{平台}` | GET | 登录二维码实时落盘图（面板点开时拉取） |
| `/data/sd/qrcode/{平台}` | GET | 同上（聚合管理面板使用的别名路径） |

### 配置

| 端点 | 方法 | 说明 |
|---|---|---|
| `/api/config` | GET | 读取当前 `config/config.yaml` 结构化视图 |
| `/api/config` | POST | 保存配置（写回 `config/config.yaml`） |

### 聚合查询（data，只读）

| 端点 | 方法 | 说明 |
|---|---|---|
| `/data/sd/sources` | GET | 信源列表（含各池计数、账号/待认领） |
| `/data/sd/source/{sid}` | GET | 单个信源详情 |
| `/data/sd/source/{sid}/posts?limit=&before=&before_pid=&before_platform=` | GET | 信源帖子流（canonical + 已放行别名，按发布时间、帖子 id、平台倒序，可翻页） |
| `/data/sd/post/{aid}` | GET | 聚合号反查（一帖多聚合号均可命中），含全部重复侧别名 |
| `/data/sd/alias/{平台}/{帖子id}` | GET | 帖子别名反查（canonical / alias / 聚合号） |
| `/data/sd/alias/user/{平台}/{uid}` | GET | 某账号的聚合汇总 |
| `/rss/sd/{sid}?limit=` | GET | 信源订阅流 RSS（正文尾注"来自{平台}"） |
| `/atom/sd/{sid}?limit=` | GET | 信源订阅流 Atom |

订阅流构成 = 该池 canonical 领号帖 + 手动放行(released)的重复帖；
信源关掉判重（`dedup: false`）后新帖不产账本；已存在的历史记录仍可查询。

帖子流返回 `next_before`、`next_before_pid`、`next_before_platform`，下一页依次传回
`before`、`before_pid`、`before_platform`；三个字段取自同一页最后一条记录，才能覆盖跨平台
同秒、同帖子 id 的边界。空页返回空游标。旧客户端省略 `before_platform` 时保留时间与 id
的双字段语义；仅传 `before` 则严格查询该时间之前的帖子，同秒边界可能被跳过。

### 聚合管理（api）

| 端点 | 方法 | 说明 |
|---|---|---|
| `/api/sd/status` | GET | 引擎状态 / 播种状态 / 未认领计数（读前自动做映射文件热重载检查） |
| `/api/sd/seed` | POST | 触发历史缓存播种；body `{force: true}` 可强制重播 |
| `/api/sd/log/dedup?limit=` | GET | 判重日志原始事件（倒序，含 80 字内容快照） |
| `/api/sd/log/dedup?timeline=1&limit=` | GET | 判重关联时间轴分组（去重后结果 + 被去重结果，默认 24 组、上限 500） |
| `/api/sd/release` | POST | 放行重复帖进订阅流；body `{platform, post_id}` |
| `/api/sd/source` | POST | 新建信源；body `{id?, name}` |
| `/api/sd/source/{sid}` | PATCH | 信源编辑：`{name}` 改名、`{accounts: {平台:[uid]}}` 关联账号（换源自动重发聚合号 D19）、`{dedup: bool}` 分组判重开关 |
| `/api/sd/source/{sid}` | DELETE | 删除信源（其下账号回到待认领，号段不回收） |
| `/api/sd/source/{sid}/account/{平台}/{uid}` | DELETE | 解绑单个账号 |
| `/api/sd/watchlist` | GET | 抓取名单（平台 watchlist，昵称对照） |
| `/api/sd/watchlist` | POST | 名单加账号 |
| `/api/sd/watchlist/{平台}/{uid}` | DELETE | 名单移除账号 |
| `/api/sd/link` | POST | 名单账号 ↔ 信源绑定/解绑；body `{platform, uid, sid}`（sid≤0 解绑） |
| `/api/sd/nicknames` | GET | 昵称全集（含未订阅账号缓存）+ 跨平台同名对照 |
| `/api/sd/nickname` | POST | 手工登记昵称 |

### 实时推送（SSE）

| 端点 | 说明 |
|---|---|
| `/ui/sd/stats` | 信源面板轮询统计 |
| `/ui/sd/events` | SSE：判重日志增量推送 |

### 平台插件侧端点

平台插件在自己注册时挂载 `/ui/{平台}/`（面板）、`/data/{平台}/...`（只读数据）、
`/api/{平台}/...`（订阅 / 临时抓取 / 调试）、`/rss/{平台}/{uid}` 与 `/atom/{平台}/{uid}`
（单账号订阅）。完整清单见插件仓 README（`platform/README.md`）。

登录失败不会退出程序：控制台始终可用，未登录平台稍后可重试。

## 判重

指纹只比文字（含标题与引用原帖）：逐字哈希级 + 4 字符 n-gram 包含率模糊级。
模糊比对要求两侧各有至少 5 个不同的 4 字符片段，避免短语或重复片段误吞长文；
短文仍可通过逐字哈希判重。模糊包含率默认阈值为 0.60，候选发布时间差的绝对值
需在 `dedup.window_hours` 内（默认 1 小时）；同池逐字匹配不受时间窗限制。

同步突发兜底 `sync_burst` 使用 `dedup.sync_burst_window`（默认 60 秒，≤0 关闭）。
它按平台分别统计同池窗口内已接收的唯一新帖，包含 canonical 和 duplicate，同帖重抓
不重复计数；加入当前帖后，当前平台计数须与各个其它平台的非零计数分别相等，
才可指向其它平台的 canonical。候选同时满足发布时间差绝对值 ≤ 窗口，且按接收时
单调时钟计算的存活时间 ≤ 窗口，因此乱序到达仍可匹配，过期记录不参与兜底。

指纹账本写入 `<data_root>/dedup/`（默认 `./data/dedup/`）。注册表内每个信源可独立控制判重：`dedup: false`
关闭该池判重（不比对、不领聚合号），或在管理面板信源卡用「去重」开关热切。
（历史 shadow/enforce 双模式已移除，信源级开关是唯一控制。）

面向真实平台的语料与兼容性验证由各插件仓库提供，运行方式见插件文档。

## 运行数据与清理

运行数据默认在 `./data`（`data_root` 可改），保留期统一由
`monitor/cleanup.py` 调度，配置见 `maintenance.cleanup` 与各平台的
`monitor.cleanup_interval_hours`：微博缓存图片 14 天/文本 28 天、
B 站缓存文本 28 天（每用户最多 20 条）、原始响应归档 7 天、日志 7 天、
判重指纹 365 天、浏览器可丢弃缓存 30 天。判重别名账本永久保留。

## 日志分级

默认控制台输出 `INFO`，文件日志与面板日志 sink 接收 `DEBUG`（见
`monitor/process_guard.setup_logging` 与 `DashboardBase`）。

- `INFO`：启动摘要、登录/抓取结果、平台就绪、启动跳过、关注同步、API/控制台入口、维护开关；
- `DEBUG`：浏览器参数、存储/过滤初始化、页面访问/等待/拦截流程、缓存命中、过期清理成功、播种明细；
- 端口预检的普通“空闲”结果不输出；被占用、重试、释放和启动中止仍会打印。

平台 dashboard 的 `_classify` 会解析 `📢 新动态作者`、`📢 抓取到`、`启动跳过:`、
`[广告过滤]` 等摘要前缀（见 `docs/platform-dev.md` §6），改动日志级别时需保留这些格式。

## 测试与依赖

使用虚拟环境中的 Python（Windows 可把下面的 `python` 换为 `.\.venv\Scripts\python`，
Linux 换为 `.venv/bin/python`），检查语法并通过标准库 unittest discovery 执行全部核心回归：

```sh
python -m compileall -q main.py monitor tests
python -m unittest discover -s tests -p "test_*.py" -v
python tests/test_fixes.py
```

最后一条保留原回归脚本入口；完整回归使用 discovery 命令。核心测试注册测试用 stub 平台，
每个用例隔离并恢复全局平台注册表与显示名称，安装可选插件不会改变核心测试语义。
旧回归中的真实插件历史学习、视频解析用例归入独立的可选集成测试，默认显示为 skip。
安装对应插件及其依赖后，可显式启用（仅调用历史数据处理和解析函数，不启动浏览器）：

```powershell
$env:SWIFTDEDUP_PLUGIN_TESTS = "1"
python -m unittest tests.test_fixes.OptionalPluginIntegrationTests -v
Remove-Item Env:SWIFTDEDUP_PLUGIN_TESTS
```

```sh
SWIFTDEDUP_PLUGIN_TESTS=1 python -m unittest tests.test_fixes.OptionalPluginIntegrationTests -v
```

没有插件仓库时，这两项仍会明确跳过；启用且存在插件时，导入或断言失败会使测试失败。
真实插件测试同时隔离注册表与插件模块缓存，避免影响后续核心测试。

工程配置（项目元数据、运行依赖、ruff/pytest 工具配置）统一在 [pyproject.toml](<pyproject.toml>)；
运行依赖只限制最低版本（`>=`，不限制最高版本），不再维护单独的 requirements 文件。

```sh
python -m pip install .
python -m pip check
python -m unittest discover -s tests -p "test_*.py" -v
```

[CI](<.github/workflows/tests.yml>) 直接按 `pyproject.toml` 安装依赖，并在 Windows/Linux、
Python 3.11–3.14 上执行语法检查和全部核心回归；Windows 还会显式检查 GBK 输出。
浏览器二进制由 Playwright 安装，系统库仍由操作系统提供。

## License

AGPL-3.0（见 LICENSE）
