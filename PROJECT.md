# AI News Hub 项目总览

> 本文描述仓库当前实现，是新成员理解、运行和维护项目的主要入口。早期方案与设计取舍见 [`docs/DESIGN.md`](docs/DESIGN.md)，产品方向与主动改进边界见 [`docs/PRODUCT_LOOP.md`](docs/PRODUCT_LOOP.md)。

Kubernetes 与微服务化尚处于规划阶段；分阶段迁移方案、目标架构和运维手册见 [`docs/K8S_MIGRATION.md`](docs/K8S_MIGRATION.md)。

## 1. 项目定位

AI News Hub 是一个自托管的个人信息中心，目前包含四类能力：

1. 聚合中英文 AI、财经政经、社会要闻与游戏新闻，按频道分类、打标签、评分并生成热点聚类。
2. 追踪消费级硬件在多个平台的价格及历史变化。
3. 汇总 Steam、PlayStation 与 Nintendo 的个人游戏记录，并生成跨平台档案。
4. 提供“常用工具”导航页；当前已搭好入口，工具卡片待逐步添加。

项目采用单体架构：FastAPI 同时提供 REST API 和前端页面，数据默认保存到 SQLite；前端为单文件 Vanilla HTML/CSS/JavaScript SPA。

## 2. 当前页面

| 一级入口 | 内容 |
|---|---|
| AI 资讯 | 今日统计、数据源健康度、热点聚类、趋势、标签、Top 10、文章筛选、搜索、收藏与已读状态 |
| 财经政经 | 宏观、市场、公司与公共政策资讯 |
| 社会要闻 | 经重大事件关键词过滤的公共安全、司法与民生资讯 |
| 游戏资讯 | 主机、PC、新游、更新与游戏产业动态 |
| 硬件价格 | 产品分类、平台报价、最低价、涨跌和 90 天价格图表 |
| 游戏记录 | 二级入口包含 Steam、PlayStation、跨平台和 Nintendo |
| 常用工具 | 个人工具导航，当前为空状态 |

桌面端使用顶部导航；移动端使用底部 Dock。游戏相关页面统一收在“游戏记录”二级导航中。

页面使用 URL Hash 保存当前位置，例如 `#/prices`、`#/gaming/steam` 和 `#/tools`。刷新、复制链接以及浏览器前进后退都会保留当前栏目。

## 3. 技术架构

```text
Browser
  └─ frontend/index.html
       └─ HTTP /api/v1/*
            └─ FastAPI (backend/main.py)
                 ├─ 新闻抓取与聚类 (scraper.py)
                 ├─ 硬件价格抓取 (price_tracker.py)
                 ├─ Steam 数据 (steam_tracker.py)
                 ├─ PSN 数据 (psn_tracker.py)
                 ├─ Nintendo 数据 (nintendo_tracker.py + nxapi)
                 ├─ APScheduler 定时任务
                 └─ SQLAlchemy → SQLite
```

核心技术：Python 3.10+、FastAPI、SQLAlchemy、APScheduler、httpx、feedparser、BeautifulSoup、SQLite，以及无构建步骤的原生前端。

## 4. 目录与模块职责

```text
ai-news-hub/
├── backend/
│   ├── main.py               # 应用生命周期、路由、缓存、调度与前端托管
│   ├── models.py             # SQLAlchemy 模型、数据库初始化、默认新闻源
│   ├── scraper.py            # 多类型新闻源抓取、清洗、评分、分类、聚类
│   ├── price_tracker.py      # 硬件产品初始化、多平台报价与历史清理
│   ├── steam_tracker.py      # Steam 商店热门数据和个人公开游戏库
│   ├── psn_tracker.py        # PSN 授权、玩家资料和奖杯档案
│   ├── nintendo_tracker.py   # Nintendo 登录与 nxapi CLI 封装
│   └── requirements.txt      # Python 依赖
├── frontend/
│   └── index.html            # 全部页面、样式、状态与 API 调用
├── data/
│   └── ai_news.db            # 默认 SQLite 数据库
├── docs/
│   └── DESIGN.md             # 早期设计稿，部分内容已过时
├── scripts/
│   └── smoke_test.py         # 主要线上接口的只读烟雾测试
├── .env.example              # 第三方账号配置示例
├── start.sh                  # 安装依赖、停止旧实例并后台启动
├── ai-news-hub.service       # systemd user service 示例
└── README.md                 # 快速开始
```

运行时还可能产生：

- `.env`：本机密钥，不应提交。
- `.server.pid`、`server.log`：由 `start.sh` 产生。
- `.nintendo/`：本地 nxapi CLI 安装。
- `.nintendo-data/`：Nintendo 登录状态与令牌，属于敏感数据。
- `data/ai_news.db-wal`、`data/ai_news.db-shm`：SQLite WAL 运行文件。

文章收藏和已读状态保存在当前浏览器的 `localStorage`，不会写入服务端数据库，也不会自动跨设备同步。

## 5. 核心数据流

### 5.1 AI 新闻

`models.py` 中的默认源在启动时与数据库同步。APScheduler 默认每 2 小时调用抓取器；抓取器按数据源类型请求内容，完成清洗、去重、语言识别、相关度评分、分类和标签提取后写入数据库。前端再通过文章、统计、标签和聚类接口读取数据。

默认源清单以 `get_default_sources()` 为准。删除默认清单中的源会在下次启动时被停用，但系统不会自动重新启用已手工停用的源。

### 5.2 硬件价格

价格追踪器维护产品清单和多平台报价，每 6 小时刷新一次。最新聚合结果写入 `hardware_products`，每次有效报价同时追加到 `price_records`，用于趋势图。价格历史每 7 天执行一次清理任务。

### 5.3 游戏记录

- Steam：使用 Web API Key 查询公开资料、最近游玩与完整游戏库；资料缓存 5 分钟。
- PlayStation：使用服务端 NPSSO 换取短期访问令牌，读取自己或公开玩家的奖杯档案；档案缓存 5 分钟。
- 跨平台：并发读取 Steam 与 PSN 数据，将规范化后的游戏名按字符串相似度匹配。它是启发式匹配，版本名或本地化名称可能造成误判。
- Nintendo：浏览器完成 Nintendo 登录后，由服务端调用本地 nxapi CLI 保存会话并读取 NSO 用户信息。目前页面只展示连接状态和账号资料，尚未实现完整游戏库同步。

## 6. 数据库

默认连接为 `sqlite:///../data/ai_news.db`，相对路径按 `backend/` 解析。SQLite 启用了 WAL、外键、busy timeout、内存临时表和 mmap。

| 表 | 用途 | 关键关系 |
|---|---|---|
| `sources` | 新闻源及抓取配置 | 一对多关联文章和抓取日志 |
| `articles` | 新闻正文元数据、分类、标签与评分 | `source_id → sources.id` |
| `scrape_logs` | 每个源的抓取结果与错误 | `source_id → sources.id` |
| `hardware_products` | 产品资料、当前价格和多平台报价 | 一对多关联价格记录 |
| `price_records` | 按平台保存的历史价格点 | `product_id → hardware_products.id` |

当前没有迁移框架。`init_db()` 负责建表，已有库的结构变更需要谨慎处理并先备份。

## 7. API 总览

所有业务接口位于 `/api/v1`；交互式 OpenAPI 文档位于 `/docs`。

### 新闻与统计

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/articles` | 分页、频道、分类、来源、语言、标签、日期、搜索和排序 |
| GET | `/articles/{id}` | 文章详情 |
| GET | `/categories` | 分类及数量 |
| GET | `/tags` | 热门标签，支持 `limit` |
| GET | `/top` | 今日高分文章，支持 `limit` |
| GET | `/sources` | 新闻源状态与文章数量 |
| GET | `/stats` | 首页统计与趋势 |
| GET | `/clusters` | 热点聚类，支持 `hours`、`min_size`、`limit` |
| POST | `/scrape/trigger` | 立即执行全量新闻抓取 |
| GET | `/scrape/logs` | 抓取日志分页列表 |
| POST | `/maintenance/cleanup-urls` | 删除识别出的无效文章 URL |

资讯列表、分类、标签、今日高分、统计和热点聚类接口都支持 `channel=ai|finance|society|gaming`。

### 硬件价格

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/prices/products` | 产品分页、类型筛选和排序 |
| GET | `/prices/products/{id}` | 产品详情 |
| GET | `/prices/products/{id}/history` | 1～365 天价格历史 |
| GET | `/prices/products/{id}/listings` | 多平台当前报价 |
| GET | `/prices/stats` | 价格统计 |
| POST | `/prices/scrape` | 立即执行价格抓取 |

### 游戏记录

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/steam/games` | 预设热门 Steam 游戏行情，`refresh=true` 强刷 |
| GET | `/steam/profile?user=` | SteamID64、个性名称或主页 URL |
| GET | `/steam/image/{appid}` | Steam 封面同源代理 |
| GET | `/psn/archive?user=` | PSN 奖杯档案，`refresh=true` 强刷 |
| GET | `/psn/image/{index}` | PSN 游戏图标同源代理 |
| GET | `/gaming/archive` | 合并 `steam_user` 与 `psn_user` 的游戏档案 |
| GET | `/nintendo/status` | Nintendo 连接状态 |
| POST | `/nintendo/auth/start` | 创建 Nintendo 登录链接 |
| POST | `/nintendo/auth/complete` | 提交回调 URL 并完成绑定 |

另有 `GET /health/live` 进程存活探针、`GET /health/ready` 数据库就绪探针、`GET /api/health` 业务健康检查和 `GET /` 前端入口。业务健康检查会同时校验最新抓取是否成功、数据是否仍在允许的新鲜度周期内，并返回整体健康率及异常来源。常规 JSON 响应采用 `{code, message, data}`；FastAPI 参数错误及部分第三方错误使用标准 `detail` 响应。

## 8. 配置

复制示例并填写需要的能力：

```bash
cp .env.example .env
```

| 变量 | 默认值 | 用途 |
|---|---|---|
| `STEAM_API_KEY` | 无 | Steam 个人资料功能必需 |
| `PSN_NPSSO` | 无 | PlayStation 奖杯功能必需，失效后需更新 |
| `DATABASE_URL` | `sqlite:///../data/ai_news.db` | SQLAlchemy 数据库地址 |
| `SCRAPE_INTERVAL_HOURS` | `2` | 新闻自动抓取间隔 |
| `FRONTEND_DIR` | 仓库内 `frontend/` | 前端静态目录 |
| `PORT` | `8000` | HTTP 端口 |
| `DEV_MODE` | 空/关闭 | `1`、`true` 或 `yes` 时启用 Uvicorn reload |

Nintendo 功能还要求 Node.js，以及仓库 `.nintendo/` 中可执行的 nxapi 安装；仅安装 Python 依赖不会自动准备它。

## 9. 本地运行

推荐使用一键脚本：

```bash
bash start.sh
```

脚本会安装 Python 依赖、创建数据目录、停止 PID 文件记录的旧实例，然后在后台启动服务：

- 页面：`http://localhost:8000`
- API 文档：`http://localhost:8000/docs`
- 健康检查：`http://localhost:8000/api/health`
- 日志：`server.log`

停止脚本启动的实例：

```bash
kill "$(cat .server.pid)"
```

开发模式可前台启动：

```bash
cd backend
DEV_MODE=1 python3 main.py
```

## 10. 定时任务与缓存

| 任务 | 周期 | 首次执行 |
|---|---|---|
| 新闻抓取 | `SCRAPE_INTERVAL_HOURS`，默认 2 小时 | 启动约 10 秒后 |
| 旧文章清理 | 24 小时 | 调度器默认安排 |
| 价格刷新 | 6 小时 | 启动约 30 秒后 |
| Steam 热门游戏刷新 | 30 分钟 | 启动约 30 分钟后 |
| 价格历史清理 | 7 天 | 调度器默认安排 |

服务进程内有简易 TTL 内存缓存，进程重启即清空。部分 GET 接口还设置浏览器/CDN `Cache-Control`；SPA 入口使用 `no-store`，防止浏览器恢复旧 HTML。

### 在线烟雾测试

服务启动后可执行一组只读检查，覆盖首页依赖的新闻、聚类、来源、价格、Steam 热门游戏和 Nintendo 状态接口：

```bash
python3 scripts/smoke_test.py
```

需要同时验证已配置的游戏平台账号时：

```bash
python3 scripts/smoke_test.py --full --steam-user <SteamID或个性名称> --psn-user <PSN ID或me>
```

测试不会触发新闻/价格抓取，也不会启动 Nintendo 绑定流程；任一检查失败会以非零状态退出。

## 11. 部署与运维

仓库提供 `ai-news-hub.service`，其路径写死为当前部署目录。迁移目录或用户时必须同步修改 `WorkingDirectory`、`ExecStart` 和 `EnvironmentFile`。当前服务文件适合 user systemd；安装示例：

```bash
mkdir -p ~/.config/systemd/user
cp ai-news-hub.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ai-news-hub.service
journalctl --user -u ai-news-hub.service -f
```

备份时至少保存 `.env`（安全存储）、`data/ai_news.db` 和 `.nintendo-data/`（若使用 Nintendo）。为了得到一致的 SQLite 备份，优先停服后复制数据库，或使用 SQLite backup 命令；不要只复制正在写入的主 `.db` 而忽略 WAL。

## 12. 安全边界与已知限制

- 当前没有用户系统或 API 鉴权，CORS 也允许任意来源。不要直接把服务暴露到公网。
- 新闻抓取、价格抓取、URL 清理和 Nintendo 绑定接口都会改变服务端状态；公网部署前应增加认证、CSRF/来源限制和速率限制。
- `.env`、NPSSO、Steam API Key 与 `.nintendo-data/` 都是敏感信息，不应提交或输出到日志。
- 应用日志会过滤常见的密钥查询参数；独立启动生成的 `server.log` 权限为当前用户可读写。仍应避免在业务日志中主动打印完整第三方响应或令牌。
- SQLite 适合当前单实例规模；多进程写入或更大规模部署应迁移数据库并引入正式迁移工具。
- 前端集中在一个大型 HTML 文件中，修改简单，但模块继续增长时维护成本会上升。
- 第三方接口、RSS 和页面结构可能变化；抓取失败应先查看 `server.log` 与 `/api/v1/scrape/logs`。
- Nintendo 依赖非官方链路及公共代理，可用性不由本项目控制。

## 13. 修改入口

常见改动对应位置：

| 需求 | 文件/位置 |
|---|---|
| 添加或调整新闻源 | `backend/models.py` 的 `get_default_sources()` |
| 修改清洗、分类、评分或聚类 | `backend/scraper.py` |
| 调整产品和报价逻辑 | `backend/price_tracker.py` |
| 新增 API 或定时任务 | `backend/main.py` |
| 修改数据结构 | `backend/models.py`，并评估已有数据库迁移 |
| 修改页面、导航或交互 | `frontend/index.html` |
| 添加常用工具 | `frontend/index.html` 的 `toolsSection` / `toolsGrid` |
| 修改启动或部署 | `start.sh` / `ai-news-hub.service` |

## 14. 文档维护规则

- `README.md`：只放项目简介、快速开始和文档入口。
- `PROJECT.md`：记录当前实现、运行方式、接口和维护边界。
- `docs/DESIGN.md`：保留早期设计思路，不作为当前实现的唯一依据。
- 新增页面、外部依赖、环境变量、数据表或 API 时，应在同一变更中更新本文。

最后更新：2026-07-13。
