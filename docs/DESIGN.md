# AI News Hub — 设计文档

> 注意：本文是项目早期设计稿，部分页面、接口和数据结构已与当前实现不同。当前项目说明请以 [`PROJECT.md`](../PROJECT.md) 为准。

## 1. 项目概述

### 1.1 项目定位
AI News Hub 是一个每日自动聚合全球 AI 领域最新信息的网站，覆盖 LLM（大语言模型）、AI Agent、开源模型、行业动态等方向。

### 1.2 核心目标
- **自动采集**：每日定时从多个公开数据源抓取 AI 相关新闻和知识
- **智能分类**：按主题（Agent / LLM / 开源 / 行业）自动归类
- **赏心悦目**：现代化 UI 设计，提供优秀的阅读体验
- **可追溯**：保留历史数据，支持时间线浏览和关键词搜索

---

## 2. 系统架构

```
┌─────────────────────────────────────────────────────────────┐
│                        前端 (SPA)                            │
│              HTML5 + CSS3 + Vanilla JS                       │
│         响应式布局 / 深色模式 / 卡片流                        │
└──────────────────────────┬──────────────────────────────────┘
                           │ HTTP REST API
┌──────────────────────────▼──────────────────────────────────┐
│                    后端 (FastAPI)                             │
│  ┌──────────┐  ┌──────────┐  ┌──────────┐  ┌─────────────┐ │
│  │ 路由层   │  │ 爬虫引擎  │  │ 定时调度  │  │  缓存层     │ │
│  │ /api/v1  │  │ Scraper  │  │Scheduler │  │  Memory LRU │ │
│  └────┬─────┘  └────┬─────┘  └────┬─────┘  └─────────────┘ │
│       │              │             │                          │
│  ┌────▼──────────────▼─────────────▼──────────────────────┐ │
│  │                   SQLite 数据库                         │ │
│  │   articles | sources | scrape_logs | tags              │ │
│  └────────────────────────────────────────────────────────┘ │
└─────────────────────────────────────────────────────────────┘
```

### 2.2 技术选型

| 层 | 技术 | 理由 |
|---|------|------|
| 后端框架 | **FastAPI** (Python 3.10+) | 高性能异步、自动 OpenAPI 文档 |
| 数据库 | **SQLite** | 零配置、足够应对中小规模 |
| ORM | **SQLAlchemy** | 成熟稳定、支持异步 |
| 爬虫 | **httpx + feedparser + BeautifulSoup4** | 异步 HTTP、RSS 解析、HTML 提取 |
| 调度 | **APScheduler** | 轻量级定时任务 |
| 前端 | **HTML5 + CSS3 + Vanilla JS** | 零依赖、加载快、SEO 友好 |
| 图标 | **Lucide Icons** (CDN) | 轻量开源图标库 |
| 字体 | **Inter + JetBrains Mono** | 现代无衬线 + 代码字体 |

### 2.3 数据源设计

#### 主要数据源（公开免费）

| 数据源 | 类型 | 覆盖领域 | 采集方式 |
|--------|------|----------|----------|
| **Hacker News (hnrss)** | 社区 | AI 综合 | RSS Feed |
| **ArXiv (cs.AI)** | 学术 | LLM/Agent 论文 | RSS Feed |
| **GitHub Trending** | 开源 | 开源项目 | RSS/API |
| **Reddit r/MachineLearning** | 社区 | ML 综合 | RSS Feed |
| **The Verge AI** | 媒体 | 行业新闻 | RSS Feed |
| **TechCrunch AI** | 媒体 | 商业动态 | RSS Feed |
| **Hugging Face Blog** | 官方 | 模型/工具 | RSS Feed |
| **OpenAI Blog** | 官方 | GPT 系列 | RSS Feed |
| **Anthropic Blog** | 官方 | Claude 系列 | RSS Feed |

#### 备用数据源
- **36氪 AI 频道**：中文 AI 创投资讯
- **机器之心**：中文 AI 技术深度文章
- **Google AI Blog**：Google 官方 AI 研究

### 2.4 分类体系

```
AI 新闻分类
├── 🧠 LLM (大语言模型)
│   ├── 新模型发布
│   ├── 基准测试
│   └── 提示工程
├── 🤖 Agent (智能体)
│   ├── 框架与工具
│   ├── 多智能体系统
│   └── 应用案例
├── 📂 开源动态
│   ├── 模型开源
│   ├── 数据集
│   └── 工具库
├── 📰 行业新闻
│   ├── 融资并购
│   ├── 政策法规
│   └── 产品动态
└── 📝 深度文章
    ├── 技术博客
    ├── 学术论文
    └── 观点评论
```

---

## 3. 数据库设计

### 3.1 ER 图 (简化)

```
articles ──N:1── sources
articles ──N:N── tags
sources  ──1:N── scrape_logs
```

### 3.2 核心表结构

#### articles (文章表)
| 字段 | 类型 | 说明 |
|------|------|------|
| id | INTEGER PK | 主键 |
| title | TEXT | 标题 |
| url | TEXT UNIQUE | 原文链接 |
| summary | TEXT | 摘要 (AI 生成或原文提取) |
| content_snippet | TEXT | 内容片段 |
| source_id | INTEGER FK | 来源 |
| category | VARCHAR(50) | 分类 |
| published_at | DATETIME | 发布时间 |
| fetched_at | DATETIME | 抓取时间 |
| relevance_score | FLOAT | 相关度评分 (0-1) |
| language | VARCHAR(10) | 语言 (zh/en) |
| metadata | JSON | 扩展字段 |

#### sources (数据源表)
| 字段 | 类型 | 说明 |
|------|------|------|
| id | INTEGER PK | 主键 |
| name | VARCHAR(100) | 源名称 |
| url | TEXT | 源 URL |
| type | VARCHAR(20) | rss / api / web |
| category | VARCHAR(50) | 默认分类 |
| is_active | BOOLEAN | 启用状态 |
| last_fetched | DATETIME | 最后抓取时间 |
| fetch_interval | INTEGER | 抓取间隔(分钟) |

#### scrape_logs (抓取日志)
| 字段 | 类型 | 说明 |
|------|------|------|
| id | INTEGER PK | 主键 |
| source_id | INTEGER FK | 来源 |
| status | VARCHAR(20) | success / error |
| items_found | INTEGER | 发现条目数 |
| items_new | INTEGER | 新增条目数 |
| error_message | TEXT | 错误信息 |
| created_at | DATETIME | 日志时间 |

---

## 4. API 设计

### 4.1 RESTful 接口

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/v1/articles` | 文章列表(分页/筛选) |
| GET | `/api/v1/articles/{id}` | 文章详情 |
| GET | `/api/v1/articles/search?q=` | 关键词搜索 |
| GET | `/api/v1/categories` | 分类列表+计数 |
| GET | `/api/v1/sources` | 数据源状态 |
| GET | `/api/v1/stats` | 统计概览 |
| POST | `/api/v1/scrape/trigger` | 手动触发抓取 |
| GET | `/api/v1/scrape/logs` | 抓取日志 |
| GET | `/api/health` | 健康检查 |

### 4.2 查询参数设计

```
GET /api/v1/articles?
    category=LLM,Agent        # 分类筛选
    &source_id=1,2            # 来源筛选
    &language=zh,en           # 语言筛选
    &page=1                   # 页码
    &page_size=20             # 每页条数(默认20,最大100)
    &sort=published_at        # 排序字段
    &order=desc               # 排序方向
    &date_from=2026-07-01     # 起始日期
    &date_to=2026-07-10       # 结束日期
```

### 4.3 响应格式

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "items": [...],
    "pagination": {
      "page": 1,
      "page_size": 20,
      "total": 156,
      "total_pages": 8
    }
  }
}
```

---

## 5. 前端设计

### 5.1 设计系统

#### 配色方案
```
主色调（深色主题）:
--bg-primary:    #0a0a0f      主背景
--bg-secondary:  #12121a      卡片背景
--bg-tertiary:   #1a1a2e      悬浮态
--text-primary:  #e8e8ed      主文字
--text-secondary:#9898a8      次要文字
--accent-blue:   #4f8fff      蓝色强调
--accent-purple: #a855f7      紫色强调
--accent-green:  #22c55e      绿色强调
--accent-orange: #f59e0b      橙色强调
--border:        #1e1e30      边框
```

#### 字体层级
```
Heading 1:  Inter 700, 2rem
Heading 2:  Inter 600, 1.5rem
Heading 3:  Inter 600, 1.25rem
Body:       Inter 400, 0.95rem
Caption:    Inter 400, 0.8rem
Code:       JetBrains Mono 400, 0.85rem
```

### 5.2 页面结构

```
┌──────────────────────────────────────────┐
│  Header (固定)                            │
│  Logo | 导航分类 | 搜索 | 深色切换 | 统计  │
├──────────────────────────────────────────┤
│  Hero Banner (可选，首次展示)              │
│  今日 AI 快讯概览                          │
├──────────────────────────────────────────┤
│  筛选栏                                    │
│  [全部] [LLM] [Agent] [开源] [新闻] [深度]  │
│  时间范围 | 语言 | 排序                     │
├──────────────────────────────────────────┤
│  文章卡片流 (Masonry/瀑布流)               │
│  ┌─────────┐ ┌─────────┐ ┌─────────┐    │
│  │ 卡片 1  │ │ 卡片 2  │ │ 卡片 3  │    │
│  │ 标题    │ │ 标题    │ │ 标题    │    │
│  │ 摘要    │ │ 摘要    │ │ 摘要    │    │
│  │ 来源/时间│ │ 来源/时间│ │ 来源/时间│    │
│  └─────────┘ └─────────┘ └─────────┘    │
├──────────────────────────────────────────┤
│  分页器                                    │
├──────────────────────────────────────────┤
│  Footer                                    │
│  数据源状态 | 最后更新时间 | 关于           │
└──────────────────────────────────────────┘
```

### 5.3 特色功能
- **深色/浅色模式**：默认深色，尊重系统偏好
- **卡片悬浮效果**：微妙的发光边框和位移
- **骨架屏加载**：数据加载时展示骨架动画
- **分类标签**：彩色标签区分不同类别
- **无限滚动**：可选，替代传统分页
- **阅读统计**：首页展示今日抓取概览数字
- **粒子背景**：微妙的动态粒子背景增加科技感

---

## 6. 爬虫设计

### 6.1 爬虫策略
```
优先级: RSS Feed > API > 网页抓取
并发数: 最大 5 个并发请求
重试: 失败后重试 2 次，间隔 30s
去重: URL + 标题相似度 (difflib)
频率限制: 同一源至少间隔 5 分钟
```

### 6.2 数据清洗流程
```
原始数据 → HTML标签清除 → 文本截断(300字)
→ 语言检测 → AI相关度评分 → 关键词提取
→ 分类推断 → 存入数据库
```

### 6.3 相关度评分
基于关键词匹配的简单评分：
- 包含 "LLM", "GPT", "Claude", "Gemini" 等 → +0.3
- 包含 "Agent", "agentic", "multi-agent" → +0.3
- 包含 "open source", "release", "paper" → +0.2
- 包含 "funding", "acquisition", "launch" → +0.1
- 标题在主流 AI 媒体白名单中 → +0.1

---

## 7. 部署说明

### 7.1 本地运行
```bash
# 1. 安装依赖
cd backend && pip install -r requirements.txt

# 2. 启动后端
python main.py
# 服务运行在 http://localhost:8000

# 3. 访问前端
# 直接在浏览器打开 frontend/index.html
# 或通过后端静态文件服务访问 http://localhost:8000
```

### 7.2 生产部署建议
- 后端：Gunicorn + Uvicorn workers
- 前端：Nginx 静态文件服务
- 数据库：迁移到 PostgreSQL（数据量大时）
- 定时任务：Linux cron 替代 APScheduler
- 容器化：Docker Compose 一键部署

### 7.3 环境变量
```bash
DATABASE_URL=sqlite:///data/ai_news.db
SCRAPE_INTERVAL_HOURS=24
MAX_ARTICLES_PER_SOURCE=50
LOG_LEVEL=INFO
FRONTEND_DIR=../frontend
```

---

## 8. 扩展规划

### Phase 2 (可选)
- AI 摘要：使用 LLM 自动生成中文摘要
- 邮件推送：每日/每周 AI 快讯邮件
- 用户系统：收藏、标注已读
- 全文搜索：Elasticsearch 集成

### Phase 3 (可选)
- 个性化推荐：基于阅读历史的协同过滤
- 社区功能：评论、点赞、分享
- 移动端：PWA 或 React Native App
- 多语言：i18n 国际化

---

## 9. 更新日志

| 版本 | 日期 | 变更 |
|------|------|------|
| 0.1.0 | 2026-07-10 | 初始版本，基础功能 |

---

> 📐 架构原则：简单优先、渐进增强、数据驱动
