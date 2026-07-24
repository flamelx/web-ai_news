# ⚡ 资讯雷达

> 每日自动聚合 AI、财经政经、重大社会新闻与游戏领域最新信息，并追踪消费级硬件价格。

当前还包含 Steam、PlayStation、Nintendo、跨平台游戏记录与个人常用工具导航。

## 📖 项目文档

- **[PROJECT.md](PROJECT.md)**：当前架构、模块、数据流、完整 API、配置、部署与维护说明
- **[docs/K8S_MIGRATION.md](docs/K8S_MIGRATION.md)**：Kubernetes 迁移路线、技术要点及面向新手的开发部署运维手册
- **[docs/IMPLEMENTATION_LOG.md](docs/IMPLEMENTATION_LOG.md)**：Kubernetes 各阶段实际实施、验证、问题与回滚记录
- **[docs/K3S_PRODUCTION.md](docs/K3S_PRODUCTION.md)**：当前单节点 k3s 生产部署、发布、备份和回滚手册
- **[docs/DESIGN.md](docs/DESIGN.md)**：早期设计稿，供设计思路参考，部分内容已与现状不同

## 🚀 快速开始

```bash
cd ai-news-hub
bash start.sh
```

访问 **http://localhost:8000**

启动后可运行只读烟雾测试：

```bash
python3 scripts/smoke_test.py
```

## 📂 项目结构

```
ai-news-hub/
├── backend/
│   ├── main.py          # FastAPI 主应用 + RESTful API
│   ├── models.py        # 数据模型 (SQLAlchemy + SQLite)
│   ├── scraper.py       # 多源爬虫引擎 (40+ 数据源)
│   ├── price_tracker.py # 硬件价格追踪器
│   ├── steam_tracker.py # Steam 商店与玩家游戏记录
│   ├── psn_tracker.py   # PlayStation 奖杯档案
│   ├── nintendo_tracker.py # Nintendo 账号连接
│   └── requirements.txt
├── frontend/
│   └── index.html       # SPA 前端 (深色/浅色主题 + 价格面板)
├── docs/
│   └── DESIGN.md        # 早期设计稿
├── scripts/
│   └── smoke_test.py    # 线上只读烟雾测试
├── PROJECT.md           # 当前项目完整总览
├── data/                # SQLite 数据库 (自动生成)
└── start.sh             # 一键启动脚本
```

## ✨ 核心功能

- **多频道资讯**：AI 资讯、财经政经、社会要闻、游戏资讯均有独立入口、搜索、趋势、标签和热点聚类
- **中英文数据源**：Hacker News、ArXiv、OpenAI、BBC、中国新闻网、人民网、中央社、Eurogamer、PC Gamer、IGN 等
- **AI 硬件板块**：GPU、NPU、AI 芯片、边缘计算最新动态
- **💰 硬件价格追踪**：消费级 GPU/CPU/内存实时比价 + 价格历史走势图
- **智能分类**：自动识别 LLM / Agent / AI硬件 / 开源动态 / 行业新闻 / 深度文章
- **相关度评分**：AI 内容按关键词权重评分，财经政经与游戏内容按垂直来源准入
- **定时抓取**：新闻每 2 小时 + 价格每 6 小时自动更新
- **全文搜索**：支持关键词模糊搜索
- **深色/浅色主题**：点击右上角切换
- **响应式布局**：桌面和移动端适配
- **访问数据看板**：匿名 PV/UV、会话、热门页面/文章、来源与实时在线
- **可观测性**：Prometheus `/metrics`、请求量、错误率、P95 延迟与进程在线时长
- **Redis 共享缓存**：双 API 副本统一缓存、分布式限流与外部接口防击穿
- **粒子背景**：动态 Canvas 粒子效果

## 📡 API 概览

| 接口 | 说明 |
|------|------|
| `GET /api/v1/articles` | 文章列表 (支持分页/筛选/搜索/排序) |
| `GET /api/v1/articles/{id}` | 文章详情 |
| `GET /api/v1/categories` | 分类统计 |
| `GET /api/v1/sources` | 数据源状态 |
| `GET /api/v1/stats` | 统计概览 |
| `POST /api/v1/scrape/trigger` | 手动触发新闻抓取 |
| `GET /api/v1/prices/products` | 硬件产品列表+最新价格 |
| `GET /api/v1/prices/products/{id}/history` | 价格历史 (图表用) |
| `GET /api/v1/prices/stats` | 价格追踪统计 |
| `POST /api/v1/analytics/events` | 匿名访问事件采集 |
| `GET /api/v1/analytics/dashboard` | 访问与运行质量看板数据 |
| `POST /api/v1/prices/scrape` | 手动触发价格抓取 |
| `GET /api/health` | 健康检查 |
| `GET /metrics` | Prometheus 指标 |

完整 API 文档: **http://localhost:8000/docs**

## 🛑 停止服务

```bash
kill $(cat .server.pid)
```

---

🤖 Generated with [Claude Code](https://claude.com/claude-code)
