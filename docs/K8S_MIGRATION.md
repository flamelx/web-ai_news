# AI News Hub Kubernetes 迁移、开发与运维手册

> 状态：迁移方案，尚未全部实施。本文中的 `deploy/`、容器镜像和新服务名称是目标结构；只有在对应迁移阶段完成后才会出现在仓库中。
>
> 读者：第一次接触容器、Kubernetes 或本项目的开发者。完成本文后，应能理解目标架构、搭建开发环境、部署、观察、排障和回滚。

## 1. 为什么迁移

项目当前是一个 FastAPI 单体：Web API、前端静态文件、新闻抓取、价格抓取、游戏平台集成、APScheduler 和 SQLite 都在同一个进程或同一台机器中。它易于启动，适合早期开发，但不适合通过增加 Web 副本来扩容。

本次升级有两个同等重要的目标：

1. 把项目作为 Kubernetes 和云原生工程的学习载体。
2. 在不牺牲可维护性的前提下，把不同生命周期的模块逐步拆开。

迁移完成后希望获得：

- Web 服务无状态化，可以滚动升级和横向扩容。
- 定时抓取只执行一次，失败可单独重试，不受 Web 重启影响。
- 使用 PostgreSQL 保存共享业务数据，使用 Redis 保存短期缓存和必要的分布式状态。
- 配置、密钥、持久化数据与镜像分离。
- 开发、测试和生产使用同一套基础清单，通过环境覆盖差异。
- 新手可以通过固定命令完成部署、检查、排障和回滚。

这不是一次性重写。每一阶段都必须可验证、可回滚，旧的 systemd 部署在正式切流前保留。

### 1.1 升级前后对照

下表用于快速判断每项改造解决什么问题。单节点可以采用生产级的软件和部署规范，但不能因此获得节点、数据库或存储层面的真正高可用。

| 当前实现 | 目标实现 | 主要提升 |
|---|---|---|
| systemd 直接运行 Python | Kubernetes Deployment | 声明式部署、故障重建、滚动升级和回滚 |
| FastAPI 同时托管前端 | Nginx 静态前端 + FastAPI API | 职责分离、独立发布、静态缓存和压缩 |
| SQLite 本地文件 | PostgreSQL + PVC | 多实例共享数据、更强并发、正式数据库迁移能力 |
| `create_all()` 管理表结构 | Alembic | 数据库变更可版本化、审计和重复执行 |
| API 进程内 APScheduler | Kubernetes CronJob | 任务独立运行、失败重试、超时控制和防止同轮并发 |
| Python 进程内缓存 | Redis 或明确的副本本地缓存 | 多 Pod 共享短期状态，避免副本间缓存不一致 |
| `.env` 与程序同机管理 | Secret + ConfigMap | 配置与镜像分离，环境差异更清晰 |
| 手工启动和替换进程 | 版本化镜像 + 滚动发布 | 构建结果一致，升级过程可观察、可回滚 |
| 单一业务健康接口 | startup、readiness、liveness 分离 | 避免第三方数据源故障触发错误重启 |
| 本地日志文件 | 容器标准输出 + 集中采集（后期） | 日志查看方式统一，便于检索和告警 |
| 手工复制 SQLite 文件 | 定时数据库备份 + 异机/对象存储 | 主机或磁盘损坏后仍具备恢复能力 |
| 无资源边界 | requests/limits | 调度和容量规划更明确，降低单个任务拖垮整机的风险 |
| 手工构建部署 | 外部 CI/CD + 镜像仓库 | 自动测试、构建、发布和版本追踪 |
| 公网直接访问应用 | Ingress/边缘 Nginx + TLS、认证、限流 | 统一入口并收紧公网安全边界 |

改造优先级不是由表格顺序决定。对本项目而言，推荐先容器化并建立探针，再迁移 PostgreSQL 和拆分 CronJob，最后处理独立前端、Redis、集中监控和自动扩缩容。

## 2. 当前架构和必须解决的问题

```text
Browser
  └─ FastAPI 单进程
       ├─ frontend/index.html
       ├─ REST API + 进程内 TTL 缓存
       ├─ APScheduler
       │    ├─ 新闻抓取（2 小时）
       │    ├─ 文章清理（24 小时）
       │    ├─ 价格抓取（6 小时）
       │    ├─ Steam 刷新（30 分钟）
       │    └─ 价格历史清理（7 天）
       ├─ SQLite + FTS5
       └─ 本地 .nintendo-data
```

直接把现有进程复制成多个 Pod 会产生以下问题：

| 问题 | 原因 | 后果 |
|---|---|---|
| 定时任务重复 | 每个 Pod 都启动 APScheduler | 重复请求第三方、重复写入、限流 |
| SQLite 无法安全横向扩展 | 数据库是本地文件，且有写锁 | Pod 不能共享，或共享后锁冲突 |
| 搜索不可直接迁移 | 当前全文搜索依赖 SQLite FTS5 | PostgreSQL 下查询不可用 |
| 缓存不一致 | TTL 缓存在 Python 进程内 | 不同 Pod 返回不同缓存状态 |
| Nintendo 登录可能中断 | 登录临时状态在内存，令牌在本地目录 | 请求落到另一 Pod 或重建后失败 |
| 健康探针语义不合适 | `/api/health` 同时检查数据源新鲜度 | 外部源异常可能导致正常 Pod 被重启 |

因此正确顺序是先解耦状态和任务，再增加副本，而不是先写 Deployment。

## 3. 目标架构

第一版目标架构保持适度拆分，避免出现大量只有一两个文件的“纳米服务”。

```text
Internet
   │
   ▼
Ingress Controller
   │  TLS、域名、路径路由
   ▼
frontend Service ───────────────► frontend Pods (Nginx 静态文件)
   │ /api
   ▼
api Service ────────────────────► api Pods (FastAPI，无调度器)
                                      │
                         ┌────────────┴────────────┐
                         ▼                         ▼
                    PostgreSQL                  Redis
                         ▲                         ▲
                         │                         │
        ┌────────────────┼─────────────────────────┘
        │                │
  CronJobs/Jobs     integration worker
  新闻、价格、清理    Steam/PSN/Nintendo（后续阶段）
```

### 3.1 建议的服务边界

| 组件 | 职责 | 是否首批拆分 | 扩容特点 |
|---|---|---:|---|
| `frontend` | 托管单文件 SPA，反向代理 `/api` | 是 | 无状态，任意副本 |
| `api` | 查询接口、聚类、账号请求入口 | 是 | 无状态，多副本 |
| `news-job` | 新闻抓取、分类和写库 | 是，作为 CronJob | 不常驻，禁止同轮并发 |
| `price-job` | 硬件价格刷新 | 是，作为 CronJob | 不常驻，禁止同轮并发 |
| `maintenance-job` | 文章和价格历史清理 | 是，作为 CronJob | 不常驻 |
| `gaming-worker` | Steam/PSN/Nintendo 集成 | 后拆 | 部分任务有外部限流和状态 |
| PostgreSQL | 主业务数据和全文搜索 | 是 | 初期单实例、持久化 |
| Redis | API 缓存、短期登录状态、可选任务锁 | 第二阶段 | 初期单实例 |

新闻和价格模块首先采用“同一代码仓库、同一镜像、不同启动命令”的方式拆分。等边界稳定、依赖确实不同后，再考虑独立仓库或独立镜像。微服务的核心是独立生命周期和清晰契约，不是目录数量。

### 3.2 暂不做的事情

- 不在第一阶段引入 Service Mesh、Kafka、Operator 或复杂消息队列。
- 不立刻拆数据库为多个实例；先通过模块所有权约束表的访问。
- 不为了展示技术而让每个数据源成为一个服务。
- 不在开发环境追求生产级高可用 PostgreSQL。

## 4. Kubernetes 基础概念

### 4.1 最常用对象

| 对象 | 可以理解为 | 本项目用途 |
|---|---|---|
| Cluster | Kubernetes 管理的一组机器 | 本地 kind 集群或服务器 k3s 集群 |
| Node | 集群中的一台机器 | 实际运行 Pod |
| Namespace | 集群内的逻辑隔离区 | `ai-news-dev`、`ai-news-prod` |
| Pod | 一个或多个紧密协作容器的最小调度单位 | 一个 API 实例 |
| Deployment | 管理无状态 Pod 的副本和滚动升级 | `frontend`、`api` |
| Service | 给一组 Pod 提供稳定的集群内地址 | `api:8000`、`postgres:5432` |
| Ingress | 声明域名和路径如何进入 Service | `/` 到前端，`/api` 到 API |
| Ingress Controller | 真正执行 Ingress 规则的代理 | ingress-nginx 或 Traefik |
| ConfigMap | 非敏感配置 | 日志级别、抓取周期 |
| Secret | 敏感配置的载体 | 数据库密码、Steam Key、NPSSO |
| PersistentVolumeClaim | 对持久磁盘的申请 | PostgreSQL、Redis、Nintendo 数据 |
| Job | 运行到成功退出的一次性任务 | 数据迁移、手动全量抓取 |
| CronJob | 按时间创建 Job | 定时新闻和价格抓取 |
| HPA | 根据指标自动调整副本数 | 后期扩缩 API |
| NetworkPolicy | 限制 Pod 间网络访问 | 只允许 API/Job 访问数据库 |

### 4.2 一次请求如何到达应用

```text
域名 DNS
  → 服务器/云负载均衡器 IP
  → Ingress Controller
  → Ingress 规则
  → Service（稳定虚拟地址）
  → 某个就绪的 Pod
  → FastAPI 进程
```

Ingress 是路由规则，不一定是 Nginx。安装 ingress-nginx 时，真正转发的是 Nginx；k3s 默认通常使用 Traefik。一个集群应先明确采用哪一种，避免同时安装多个默认 IngressClass。

### 4.3 声明式管理

Kubernetes 清单描述“期望状态”，控制器持续把实际状态收敛到它。例如 Deployment 写 `replicas: 2`，某个 Pod 崩溃后，控制器会创建替代 Pod。不要手工进入容器修改代码，因为 Pod 重建后修改会消失；修改应进入 Git、重新构建镜像并更新清单。

## 5. 技术选型

为降低学习和维护门槛，建议先固定以下组合：

| 场景 | 选择 | 原因 |
|---|---|---|
| 本地 Kubernetes | kind | 集群运行在 Docker 中，创建和销毁简单 |
| 单机学习/生产 | k3s | 资源占用低，自带常用组件 |
| 清单管理 | Kustomize | 原生、无模板语言，适合 base + overlays |
| Ingress | 本地 ingress-nginx；k3s 可沿用 Traefik | 各自生态成熟 |
| 镜像仓库 | GHCR 或团队已有仓库 | 与 Git 提交和 CI 易关联 |
| 数据库 | PostgreSQL | 支持多实例应用和内置全文搜索 |
| 缓存 | Redis | 多 Pod 共享 TTL 数据和短期状态 |
| 数据库迁移 | Alembic | 版本化、可审计、可回滚设计 |
| 指标 | kube-prometheus-stack（后期） | Prometheus、Alertmanager、Grafana 组合成熟 |
| 日志 | 首期 `kubectl logs`；后期 Loki | 先简单，再集中化 |

生产数据库更推荐云托管 PostgreSQL；学习环境可以用 StatefulSet。数据库高可用是独立课题，不应仅靠把 StatefulSet 的副本数改成 3。

## 6. 建议的仓库结构

迁移过程中逐步形成以下结构：

```text
ai-news-hub/
├── backend/
│   ├── api/                   # 路由和 Web 生命周期
│   ├── domain/                # 业务模型和服务
│   ├── jobs/                  # news、price、maintenance 命令入口
│   ├── integrations/          # Steam、PSN、Nintendo
│   ├── migrations/            # Alembic 数据库迁移
│   └── requirements.txt
├── frontend/
├── containers/
│   ├── api.Dockerfile
│   └── frontend.Dockerfile
├── deploy/
│   ├── base/
│   │   ├── api/
│   │   ├── frontend/
│   │   ├── jobs/
│   │   └── kustomization.yaml
│   └── overlays/
│       ├── local/
│       └── prod/
├── scripts/
├── docs/
└── Makefile                   # 封装常用命令，减少记忆负担
```

目标命令应统一成类似形式：

```bash
make dev                 # 非 K8s 本地开发
make test                # 单元测试和静态检查
make image               # 构建镜像
make cluster-up          # 创建本地 kind 集群
make deploy-local        # 部署本地 overlay
make smoke               # 运行烟雾测试
make cluster-down        # 删除本地集群
```

阶段 1 已提供对应 Makefile。其中 `image`、`cluster-up`、`image-load`、`seed-local-db`、
`sync-local-secrets`、`deploy-local`、`rollout-status`、`smoke-k8s` 和 `cluster-down`
已经可以使用；后续阶段的数据库迁移与任务命令仍需逐步补齐。

## 7. 分阶段迁移计划

### 阶段 0：建立基线

任务：

- 为主要 API、抓取去重、价格记录补自动测试。
- 记录当前 SQLite 行数、主要接口响应和抓取耗时。
- 备份 `.env`、`data/ai_news.db`、`.nintendo-data/`。
- 冻结对外 API 路径，微服务拆分期间由 Ingress 保持兼容。
- 明确镜像版本规则：生产只使用提交 SHA 或发布标签，禁止 `latest`。

验收：当前 `start.sh` 和 `scripts/smoke_test.py` 仍通过，备份可以恢复。

回滚：本阶段没有运行架构变化。

### 阶段 1：容器化单体，但仍保持一个副本（本地验证完成，2026-07-15）

任务：

- 为 FastAPI 构建非 root、多阶段或精简镜像。
- 固定 Python 和系统依赖，添加 `.dockerignore`。
- 将前端先继续随 API 托管，减少第一步变量。
- 增加三个不同接口：
  - `/health/live`：进程事件循环可响应即成功，不访问第三方。
  - `/health/ready`：应用初始化完成且数据库可查询即成功。
  - `/api/health`：继续表示业务数据源健康度，只给页面和监控使用。
- 添加 `SIGTERM` 优雅退出验证。

Kubernetes 探针原则：

```yaml
livenessProbe:
  httpGet: {path: /health/live, port: http}
readinessProbe:
  httpGet: {path: /health/ready, port: http}
startupProbe:
  httpGet: {path: /health/live, port: http}
  failureThreshold: 30
  periodSeconds: 2
```

不要把当前 `/api/health` 用作 liveness。某个 RSS 源失败不代表 FastAPI 需要重启。

验收：单 Pod 使用 SQLite PVC 能启动，所有烟雾测试通过；此阶段 Deployment 必须保持 `replicas: 1`。

回滚：停止 Kubernetes 单体，恢复 systemd 服务和迁移前数据库备份。

### 阶段 2：迁移 PostgreSQL 和数据库版本管理

任务：

- 增加 PostgreSQL 驱动，调整 SQLAlchemy URL 和连接池配置。
- 引入 Alembic；以后禁止只依赖 `create_all()` 改生产表结构。
- 把 SQLite FTS5 搜索改成 PostgreSQL `tsvector`/GIN，中文搜索可评估 `pg_trgm` 或专用搜索服务。
- 编写一次性迁移程序：SQLite 导出、类型转换、PostgreSQL 导入、序列校正、数据核对。
- 迁移任务以 Kubernetes Job 运行，并且可重复执行或明确拒绝二次执行。

建议切换步骤：

1. 停止旧服务或进入只读维护窗口。
2. 使用 SQLite backup API 生成一致备份，而不是只复制可能处于 WAL 写入中的 `.db`。
3. 执行 Alembic 创建 PostgreSQL 结构。
4. 导入数据并校正自增序列。
5. 对比每张表行数、抽样内容、唯一 URL 数和价格历史范围。
6. 启动连接 PostgreSQL 的单副本应用并运行烟雾测试。
7. 保留旧 SQLite 和旧版本至少一个回滚周期。

验收：所有查询和写入走 PostgreSQL；搜索行为有回归测试；重建 Pod 不丢数据。

回滚：在未产生新写入时直接切回 SQLite；若已产生新写入，必须先决定是否反向同步，不能盲目切换。

### 阶段 3：从 Web 进程移除 APScheduler

任务：

- 为每类任务提供会正确返回退出码的 CLI，例如：

```bash
python -m backend.jobs.news scrape
python -m backend.jobs.price scrape
python -m backend.jobs.maintenance cleanup-articles
python -m backend.jobs.maintenance cleanup-prices
```

- API 启动时不再创建 APScheduler。
- 使用 CronJob 定时创建一次性 Pod。
- 手动触发接口不在请求进程内执行长任务；短期可创建受控 Job，后期可投递到任务队列。

CronJob 关键配置：

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: news-scrape
spec:
  schedule: "7 */2 * * *"
  timeZone: Asia/Shanghai
  concurrencyPolicy: Forbid
  startingDeadlineSeconds: 900
  successfulJobsHistoryLimit: 2
  failedJobsHistoryLimit: 5
  jobTemplate:
    spec:
      backoffLimit: 2
      activeDeadlineSeconds: 3600
      template:
        spec:
          restartPolicy: Never
```

要点：

- `concurrencyPolicy: Forbid` 防止上一次未结束时启动下一次。
- `startingDeadlineSeconds` 限制集群恢复后补跑过久的旧任务。
- Pod 重启策略和 Job 的 `backoffLimit` 共同决定重试次数。
- 抓取仍必须依靠数据库唯一约束和幂等逻辑，不能只依靠调度器防重。
- `.spec.timeZone` 从 Kubernetes 1.27 起为稳定特性；更旧集群统一按控制平面时区或 UTC 写 schedule，并在环境文档注明。不要把 `TZ` 或 `CRON_TZ` 塞进 `schedule` 字符串。
- CronJob 调度是近似的，极端情况下可能少建或多建 Job，所以业务幂等仍是硬性要求。

验收：扩容 API 不会增加任务执行次数；每个 Job 有清晰日志、退出码和最长运行时间。

回滚：暂停 CronJob，将单副本应用临时切回带 APScheduler 的上一版本。两者绝不能同时启用。

### 阶段 4：无状态 API、多副本和独立前端

任务：

- 进程内通用缓存迁移到 Redis，或接受每副本独立缓存且确保业务正确性不依赖它。
- Nintendo OAuth 临时 `state`/`verifier` 存入 Redis，令牌加密后持久化；不再依赖单个 Pod 内存。
- 前端使用独立 Nginx 容器，API 保持原有 `/api/*` 路径。
- API Deployment 调整为至少 2 个副本，配置滚动升级。
- 添加资源 requests/limits 和 Pod 反亲和性或 topology spread。

建议的初始资源值只是起点，必须根据监控调整：

```yaml
resources:
  requests:
    cpu: 100m
    memory: 192Mi
  limits:
    cpu: "1"
    memory: 768Mi
```

`requests` 用于调度和容量规划；`limits` 是上限。内存超过 limit 会 OOMKilled，CPU 超过 limit 通常会被节流。不要在没有观察数据时把 limit 设得极小。

验收：连续删除任一 API Pod，页面仍可用；滚动升级期间烟雾测试持续成功；Nintendo 登录流程不会因请求落到不同 Pod 而丢状态。

回滚：将镜像回滚到上一版本并恢复单副本。数据库迁移必须保持向后兼容至少一个发布周期。

### 阶段 5：安全、可观测性和自动化发布

任务：

- 写接口增加认证、授权、CSRF/来源校验和速率限制，收紧 CORS。
- TLS 由 cert-manager 或外部代理管理。
- Secret 不提交 Git；生产使用 SOPS、External Secrets 或云密钥服务。
- 接入 Prometheus 指标、Grafana 仪表盘和 Alertmanager。
- 日志输出到 stdout/stderr，使用 JSON 或稳定字段格式，禁止记录令牌。
- CI 执行测试、镜像扫描、构建和推送；CD 更新固定镜像摘要或 SHA。
- 添加 NetworkPolicy 和最小权限 ServiceAccount/RBAC。

验收：关键告警可实际触发；泄露扫描不发现密钥；新版本可自动部署且可一条命令回滚。

### 阶段 6：按实际需要继续拆分

只有出现以下证据时才继续拆 `gaming-worker` 或独立任务队列：

- 某模块发布频率明显不同。
- 某模块需要独立扩缩或不同系统依赖，例如 Node/nxapi。
- 第三方调用耗时导致 API 请求不可接受。
- 故障需要隔离，或团队所有权已经分离。

可选地引入 Celery/RQ/Arq 等任务队列，但需要同时设计幂等键、重试退避、死信处理和任务可观测性。

## 8. 配置、密钥和存储

### 8.1 ConfigMap 与 Secret

非敏感配置放 ConfigMap：

- 日志级别
- 允许的来源域名
- 抓取批次大小
- 功能开关

敏感配置放 Secret：

- `DATABASE_URL`
- `STEAM_API_KEY`
- `PSN_NPSSO`
- Redis 密码
- Nintendo 持久令牌或加密密钥

Kubernetes Secret 默认只是 base64 编码，不等于加密。必须启用集群 etcd 静态加密并限制 RBAC；Git 中只能保存加密后的 Secret 或外部 Secret 引用。

查看环境变量名称可以，排障时不要执行会打印全部 Secret 的命令，也不要把 Secret 值贴入工单和聊天。

### 8.2 持久化原则

- 应用容器文件系统视为临时空间。
- PostgreSQL 数据目录必须使用 PVC，并有集群外备份。
- PVC 不是备份；误删数据会立即反映到卷中。
- Redis 若只用于可重建缓存，可以不持久化；若保存登录流程状态，仍需明确数据丢失时的用户体验。
- Nintendo 令牌最终应进入受保护的数据存储；过渡期使用 PVC 时，相关工作负载保持单副本并使用 `ReadWriteOnce`。

### 8.3 数据备份最低标准

- PostgreSQL 每日逻辑备份，保留 7～30 天。
- 定期做集群外或异地存储。
- 每月至少演练一次恢复到临时数据库。
- 记录 RPO（最多能接受丢多少数据）和 RTO（多久恢复）。
- 发布包含破坏性迁移前额外备份。

示例备份思路：CronJob 运行 `pg_dump`，把结果上传对象存储。不要只把备份留在同一个集群的同一块磁盘。

## 9. 部署清单设计要点

### 9.1 Deployment

API Deployment 至少包含：

- 固定版本镜像，`imagePullPolicy: IfNotPresent` 或按发布策略设置。
- `readinessProbe`、`livenessProbe`、`startupProbe`。
- 资源 requests/limits。
- `securityContext`：非 root、禁止提权、只读根文件系统（兼容后启用）。
- `terminationGracePeriodSeconds` 和优雅退出。
- 滚动升级 `maxUnavailable: 0`、`maxSurge: 1`（双副本时常用）。
- 配置变更触发滚动更新的机制。

### 9.2 Service

Service 通过 label selector 选择 Pod。Deployment 的 Pod labels 与 Service selector 必须一致。普通内部服务使用 `ClusterIP`，不要为了方便直接把数据库设为 `NodePort`。

排障顺序：

```bash
kubectl -n ai-news-prod get svc,endpoints
kubectl -n ai-news-prod get pods --show-labels
kubectl -n ai-news-prod describe svc api
```

Service 有地址但 Endpoints 为空，通常是 selector 不匹配或 Pod 未 Ready。

### 9.3 Ingress

Ingress 只负责 HTTP/HTTPS 路由，示意配置为：

```yaml
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: ai-news-hub
spec:
  ingressClassName: nginx
  tls:
    - hosts: [news.example.com]
      secretName: ai-news-tls
  rules:
    - host: news.example.com
      http:
        paths:
          - path: /api
            pathType: Prefix
            backend:
              service:
                name: api
                port: {name: http}
          - path: /
            pathType: Prefix
            backend:
              service:
                name: frontend
                port: {name: http}
```

路径更具体的 `/api` 应路由到 API，其余路径到前端。真实配置需同时覆盖 `/docs`、`/openapi.json` 和健康接口，或统一把后端端点收敛到清晰前缀。

### 9.4 Kustomize 环境覆盖

`deploy/base` 保存环境无关对象；`overlays/local` 和 `overlays/prod` 只覆盖副本数、域名、资源、StorageClass 和镜像标签等差异。

部署前先渲染检查：

```bash
kubectl kustomize deploy/overlays/prod > /tmp/ai-news-rendered.yaml
kubectl apply --dry-run=server -k deploy/overlays/prod
kubectl diff -k deploy/overlays/prod
kubectl apply -k deploy/overlays/prod
```

先看 `diff` 再 apply，尤其注意 PVC、Service 类型、Ingress 域名和 Secret 引用。

## 10. 本地开发流程

Kubernetes 不应成为每次改一行 Python 的必经之路。保留两条路径：

### 10.1 快速开发

适合 API 和页面日常修改：

1. 本机启动 PostgreSQL/Redis（迁移前仍可用 SQLite）。
2. 使用 Uvicorn reload 运行 API。
3. 执行单元测试和烟雾测试。
4. 提交前再构建容器验证。

### 10.2 本地集群联调

适合验证 Ingress、CronJob、Secret、网络和滚动升级：

```bash
kind create cluster --name ai-news
kubectl cluster-info --context kind-ai-news
kubectl create namespace ai-news-dev
kubectl apply -k deploy/overlays/local
kubectl -n ai-news-dev get pods -w
```

kind 不能自动看到宿主机刚构建的镜像，需要加载：

```bash
docker build -f containers/api.Dockerfile -t ai-news-api:dev .
kind load docker-image ai-news-api:dev --name ai-news
kubectl -n ai-news-dev rollout restart deployment/api
```

本地调试可绕过 Ingress：

```bash
kubectl -n ai-news-dev port-forward service/api 8000:8000
python3 scripts/smoke_test.py --base-url http://localhost:8000
```

当前烟雾脚本是否支持 `--base-url` 应在实施阶段确认并补齐；不要把示例当作当前已实现参数。

## 11. 标准发布流程

生产发布应遵循固定顺序：

1. 合并代码前通过测试、依赖检查和镜像扫描。
2. CI 构建镜像，并用 Git SHA 标记，例如 `api:git-a1b2c3d`。
3. 更新生产 overlay 的镜像版本并评审差异。
4. 如果有数据库迁移，先判断是否向后兼容，再执行迁移 Job。
5. `kubectl diff` 后 apply。
6. 等待 rollout，检查事件、日志和指标。
7. 运行只读烟雾测试。
8. 观察一个完整的关键任务周期，或手动创建测试 Job。

常用命令：

```bash
kubectl -n ai-news-prod apply -k deploy/overlays/prod
kubectl -n ai-news-prod rollout status deployment/api --timeout=5m
kubectl -n ai-news-prod get pods,job,cronjob
kubectl -n ai-news-prod logs deployment/api --since=10m
python3 scripts/smoke_test.py
```

发布不是以 `kubectl apply` 成功为结束，而是以 rollout、烟雾测试和关键指标正常为结束。

## 12. 回滚流程

仅代码或镜像问题：

```bash
kubectl -n ai-news-prod rollout history deployment/api
kubectl -n ai-news-prod rollout undo deployment/api
kubectl -n ai-news-prod rollout status deployment/api --timeout=5m
```

GitOps 或 Kustomize 管理时，更推荐回退 Git 中的镜像版本后重新 apply，使集群状态和仓库一致。

数据库迁移问题更复杂：

- 优先采用 expand/contract：先增加兼容字段，应用切换完成后再删除旧字段。
- 不要假设所有 Alembic downgrade 都安全；删除列和数据转换通常不可逆。
- 回滚应用前确认旧版本仍能读取新结构。
- 破坏性迁移失败时，根据预先演练的恢复方案从备份恢复，而不是现场猜测。

## 13. 日常运维速查

所有命令先确认当前集群和 namespace：

```bash
kubectl config current-context
kubectl config get-contexts
kubectl -n ai-news-prod get all
```

### 13.1 看 Pod 状态

```bash
kubectl -n ai-news-prod get pods -o wide
kubectl -n ai-news-prod describe pod <pod-name>
kubectl -n ai-news-prod get events --sort-by=.lastTimestamp
```

重点状态：

| 状态 | 常见原因 |
|---|---|
| `Pending` | 资源不足、PVC 未绑定、调度约束不满足 |
| `ImagePullBackOff` | 镜像名、权限或仓库网络问题 |
| `CrashLoopBackOff` | 应用启动失败，先看当前和上一次日志 |
| `Running` 但 `0/1 Ready` | readiness 失败、依赖不可用 |
| `OOMKilled` | 内存 limit 太低或内存泄漏 |
| `Evicted` | Node 磁盘或内存压力 |

### 13.2 看日志

```bash
kubectl -n ai-news-prod logs deployment/api --since=30m
kubectl -n ai-news-prod logs <pod-name> --previous
kubectl -n ai-news-prod logs job/<job-name>
```

`--previous` 对 CrashLoopBackOff 很重要，它读取容器上一次崩溃前的日志。

### 13.3 查看和手动触发 CronJob

```bash
kubectl -n ai-news-prod get cronjob
kubectl -n ai-news-prod describe cronjob news-scrape
kubectl -n ai-news-prod create job --from=cronjob/news-scrape news-scrape-manual-$(date +%s)
kubectl -n ai-news-prod get jobs,pods
```

手动 Job 仍会写生产数据，执行前确认没有已有抓取任务运行。不要随意删除正在运行的 Job；先判断它是否仍在正常处理。

### 13.4 临时进入容器

```bash
kubectl -n ai-news-prod exec -it deployment/api -- /bin/sh
```

只用于诊断。容器内修改不会持久化，也不能替代代码发布。精简镜像可能没有 shell，应使用临时调试容器。

### 13.5 检查资源

```bash
kubectl top nodes
kubectl -n ai-news-prod top pods
kubectl -n ai-news-prod describe node <node-name>
```

`kubectl top` 依赖 metrics-server。没有结果不代表资源为零，应先确认 metrics-server 是否安装。

## 14. 故障排查路径

### 14.1 页面打不开

按流量路径逐层检查：

1. DNS 是否解析到正确 IP。
2. Ingress Controller 是否 Running。
3. IngressClass 和规则是否正确。
4. Service 是否存在 Endpoints。
5. Pod 是否 Ready。
6. 容器端口和 Service `targetPort` 是否一致。
7. FastAPI 日志是否收到请求。

```bash
kubectl get ingressclass
kubectl -n ai-news-prod describe ingress ai-news-hub
kubectl -n ai-news-prod get svc,endpoints
kubectl -n ai-news-prod get pods
```

### 14.2 API 正常但没有新文章

1. 检查 CronJob 是否 suspended，最近调度时间是否正常。
2. 检查最近 Job 的成功/失败状态。
3. 查看 Job 日志中的第三方限流、网络或解析错误。
4. 检查数据库唯一约束是否把所有内容判断为重复。
5. 检查业务 `/api/health`，但不要因此重启 API Pod。

### 14.3 数据库连接失败

1. Service DNS 和端口是否正确。
2. Secret 中 URL 的用户名、库名是否正确。
3. NetworkPolicy 是否允许访问。
4. PostgreSQL Pod/PVC 是否正常。
5. 连接池是否耗尽。

不要通过打印完整 `DATABASE_URL` 排障。只打印主机、端口和库名等非敏感部分。

### 14.4 CronJob 重复或积压

- 确认 `concurrencyPolicy: Forbid`。
- 查看任务实际耗时是否超过调度间隔。
- 确认没有旧 APScheduler 实例仍在运行。
- 检查人工创建的 Job 是否与定时 Job 并行。
- 最终依赖幂等写入和唯一约束，不依赖“应该只运行一次”的假设。

### 14.5 Pod 频繁重启

先查看 `describe`、`--previous` 日志和退出原因。只有 liveness 真正失败才应由 Kubernetes 重启；业务数据过期、第三方 API 失败应该报警，而不是杀死 Pod。

## 15. 监控和告警建议

最小监控集合：

| 类别 | 指标/事件 | 建议告警 |
|---|---|---|
| HTTP | 请求量、5xx、P95 延迟 | 5xx 比例持续升高，延迟超基线 |
| Pod | 重启数、NotReady、OOMKilled | 10 分钟内重复重启 |
| CronJob | 最近成功时间、失败次数、耗时 | 超过两个周期未成功 |
| 数据 | 最新文章时间、健康来源比例 | 超过抓取周期仍未更新 |
| PostgreSQL | 连接数、磁盘、慢查询、备份 | 磁盘不足、备份失败 |
| Node | CPU、内存、磁盘、inode | 持续高水位或磁盘压力 |
| 证书 | TLS 到期时间 | 14 天内到期 |

技术健康与业务健康要分开：API 进程可用不代表抓取链路健康，抓取源异常也不代表 API 应重启。

## 16. 安全基线

- API 写接口默认不暴露给匿名公网用户。
- CORS 只允许实际前端域名；带凭证时不能使用 `*`。
- 容器使用非 root 用户，禁用 privilege 和 hostPath。
- ServiceAccount 不授予不需要的 API 权限。
- PostgreSQL、Redis 使用 ClusterIP，不直接暴露公网。
- NetworkPolicy 默认拒绝，再放行必要流量。
- 镜像使用固定摘要或不可变标签，定期扫描漏洞。
- Secret 不进镜像、不进 Git、不出现在日志。
- 第三方令牌设置轮换流程；人员离开时及时撤销权限。
- 对抓取和登录接口设置超时、请求大小限制和速率限制。

## 17. 新成员上手清单

### 第一天：理解和运行

- 阅读 `README.md`、`PROJECT.md` 和本文第 1～4 节。
- 本地用现有 `start.sh` 运行应用并完成烟雾测试。
- 能解释 Pod、Deployment、Service、Ingress、ConfigMap、Secret、Job、CronJob。
- 安装 Docker、kubectl、kind 和 Kustomize 所需工具。

### 第二天：本地 Kubernetes

- 创建 kind 集群和开发 namespace。
- 构建并加载开发镜像。
- 部署 local overlay，使用 port-forward 访问。
- 查看 Pod 日志，手动触发一次非生产测试 Job。
- 主动删除一个无状态 Pod，观察 Deployment 自动恢复。

### 第三天：发布和排障演练

- 修改一个无风险页面文案并完成镜像升级。
- 查看 rollout history 并回滚。
- 模拟错误镜像、错误 readiness 和失败 Job，按本文定位。
- 在临时数据库完成一次备份恢复。

新成员取得生产权限前，应先在本地或测试环境完成上述演练。

## 18. 变更检查表

### 提交前

- [ ] 测试通过，API 契约没有意外变化。
- [ ] 没有提交 `.env`、令牌、数据库或 Nintendo 状态。
- [ ] 新任务支持超时、正确退出码、幂等或明确去重策略。
- [ ] 新配置区分 ConfigMap 与 Secret，并有默认值说明。
- [ ] 数据库变化包含 Alembic 迁移和兼容性说明。

### 部署前

- [ ] 当前 kubectl context 和 namespace 正确。
- [ ] 使用固定镜像版本，不是 `latest`。
- [ ] 已查看 `kubectl diff`。
- [ ] 破坏性数据库操作已有备份和恢复演练。
- [ ] APScheduler 与 CronJob 不会同时执行。
- [ ] 回滚版本和负责人明确。

### 部署后

- [ ] rollout 成功，所有 Pod Ready。
- [ ] 烟雾测试通过。
- [ ] 5xx、延迟、重启数无异常。
- [ ] 最近 CronJob 正常执行且无重复。
- [ ] 数据确实持续更新。

## 19. 关键决策记录

| 决策 | 结论 | 原因 |
|---|---|---|
| 是否直接多副本运行当前单体 | 否 | APScheduler、SQLite 和内存状态不支持 |
| 首批如何拆任务 | 同仓库同镜像，不同命令 + CronJob | 低风险验证边界 |
| 主数据库 | PostgreSQL | 支持共享访问、迁移和全文搜索演进 |
| 本地集群 | kind | 易重建、跨平台、适合 CI |
| 单机集群 | k3s | 轻量且学习成本适中 |
| 清单工具 | Kustomize | 原生、结构直观，避免过早模板化 |
| 是否立即引入消息队列 | 否 | CronJob 足够覆盖当前周期任务 |
| 是否立即拆独立仓库 | 否 | 先稳定边界，保持原子修改能力 |

## 20. 实施顺序总览

```text
测试与备份基线
  → 单副本容器化
  → 独立存活/就绪探针
  → PostgreSQL + Alembic + 搜索迁移
  → APScheduler 拆为 CronJob
  → Redis/持久状态解耦
  → API 多副本 + 独立前端
  → 安全、监控、CI/CD
  → 根据证据继续拆分游戏平台模块
```

最重要的三条维护原则：

1. 先让状态可共享、任务可幂等，再扩容。
2. 发布前知道如何回滚，数据库变更尤其如此。
3. Kubernetes 负责维持应用运行，不替代应用自身的鉴权、备份、幂等和可观测性设计。

## 21. 官方资料

遇到版本差异时以当前集群版本对应的官方文档为准：

- [CronJob：并发策略、截止时间、时区和限制](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/)
- [Liveness、Readiness 与 Startup Probe](https://kubernetes.io/docs/concepts/workloads/pods/probes/)
- [使用 Kustomize 声明式管理对象](https://kubernetes.io/docs/tasks/manage-kubernetes-objects/kustomization/)
- [静态加密 Kubernetes Secret](https://kubernetes.io/docs/tasks/administer-cluster/encrypt-data/)
- [Deployment](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/)
- [Job](https://kubernetes.io/docs/concepts/workloads/controllers/job/)
