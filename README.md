# ⚡ AI News Hub

> 每日自动聚合全球 AI 领域最新信息 + 消费级硬件价格追踪 — LLM、AI Agent、AI硬件、开源动态、行业新闻

## 🚀 快速开始

```bash
cd ai-news-hub
bash start.sh
```

访问 **http://localhost:8000**

## 📂 项目结构

```
ai-news-hub/
├── backend/
│   ├── main.py          # FastAPI 主应用 + RESTful API
│   ├── models.py        # 数据模型 (SQLAlchemy + SQLite)
│   ├── scraper.py       # 多源爬虫引擎 (40+ 数据源)
│   ├── price_tracker.py # 硬件价格追踪器
│   └── requirements.txt
├── frontend/
│   └── index.html       # SPA 前端 (深色/浅色主题 + 价格面板)
├── docs/
│   └── DESIGN.md        # 详细设计文档
├── data/                # SQLite 数据库 (自动生成)
└── start.sh             # 一键启动脚本
```

## ✨ 核心功能

- **40+ 公开数据源**：Hacker News、ArXiv、Reddit、HuggingFace、OpenAI、Anthropic、The Verge、TechCrunch、Tom's Hardware、AnandTech 等
- **AI 硬件板块**：GPU、NPU、AI 芯片、边缘计算最新动态
- **💰 硬件价格追踪**：消费级 GPU/CPU/内存实时比价 + 价格历史走势图
- **智能分类**：自动识别 LLM / Agent / AI硬件 / 开源动态 / 行业新闻 / 深度文章
- **相关度评分**：基于关键词权重计算 AI 相关度
- **定时抓取**：新闻每 2 小时 + 价格每 6 小时自动更新
- **全文搜索**：支持关键词模糊搜索
- **深色/浅色主题**：点击右上角切换
- **响应式布局**：桌面和移动端适配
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
| `POST /api/v1/prices/scrape` | 手动触发价格抓取 |
| `GET /api/health` | 健康检查 |

完整 API 文档: **http://localhost:8000/docs**

## 🛑 停止服务

```bash
kill $(cat .server.pid)
```

---

🤖 Generated with [Claude Code](https://claude.com/claude-code)
