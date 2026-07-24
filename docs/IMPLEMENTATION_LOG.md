# Kubernetes 迁移实施记录

本文记录已经实际执行并验证的迁移工作。规划与原理见 `K8S_MIGRATION.md`；未在这里记录为完成的内容，均不得视为已经上线。

## 2026-07-15：阶段 1——容器化当前单实例

### 本阶段目标

- 保留现有 FastAPI 单体、SQLite、APScheduler 和前端托管方式。
- 构建非 root 容器镜像。
- 在本地 kind Kubernetes 中以单 Pod 运行。
- 使用 PVC 保存 SQLite 与 Nintendo 持久状态目录。
- 建立独立的 startup、readiness、liveness 探针。
- 不影响当前由 systemd 运行的正式实例。

### 已实施内容

- 新增 `containers/api.Dockerfile`：
  - Python 3.12 与 Node 22 基础镜像固定到已验证 digest。
  - Python 直接依赖使用 `backend/requirements.txt` 中的固定版本。
  - Nintendo `nxapi` 通过 lockfile 安装。
  - 进程以 UID/GID `10001` 运行。
  - Uvicorn 配置 45 秒优雅退出等待。
- 新增 `.dockerignore`，排除数据库、密钥、日志、缓存和本机依赖。
- 新增 `/health/live` 与 `/health/ready`：readiness 会确认启动完成并执行 `SELECT 1`。
- 修复绝对 SQLite URL 下 `db_path` 未初始化的问题，确保容器内 WAL PRAGMA 与 FTS5 正常初始化。
- Nintendo 状态目录支持 `NINTENDO_DATA_DIR` 环境变量。
- 新增 Kustomize base 与 local overlay：Namespace、ConfigMap、Service、PVC、Deployment。
- Deployment 固定 `replicas: 1` 和 `strategy: Recreate`，避免 SQLite 与进程内定时任务在升级时双开。
- 容器启用只读根文件系统、去除 Linux capabilities、禁止提权，并设置 CPU/内存 requests 与 limits。
- 新增 Makefile，封装镜像、集群、导入镜像、数据快照、Secret 同步、部署、等待、烟雾测试和销毁命令。
- 新增 `seed_k8s_sqlite.sh`，通过 SQLite backup 生成一致快照后写入 PVC；不直接复制正在写入的 WAL 数据库文件。
- 新增 `sync_k8s_secrets.sh`，仅同步 `STEAM_API_KEY` 与 `PSN_NPSSO`，不执行 `.env`，也不打印密钥值。
- 烟雾测试加入 liveness/readiness；Steam 冷缓存实测约 80.5 秒，将该项超时校准为 120 秒。

### 验证环境

- 宿主机：Ubuntu 22.04，4 CPU，约 3.3 GiB 内存。
- Docker Engine：27.0.3。
- kubectl：1.36.2，下载哈希已校验。
- kind：0.32.0，下载哈希已校验。
- kind node：Kubernetes 1.36.1。
- 集群名：`ai-news`；namespace：`ai-news-dev`。

### 验证结果

1. Python `compileall` 通过。
2. 镜像构建成功，镜像 ID：`sha256:c4470d0a9cdf...`。
3. 独立容器验证：
   - UID/GID 为 `10001`。
   - 只读根文件系统下正常启动。
   - Node 22.23.1 可运行。
   - SQLite 快照查询成功。
   - SIGTERM 后约 1 秒完成 APScheduler 与 Uvicorn 优雅关闭。
4. Kubernetes server-side dry run 通过。
5. Deployment 为 `1/1 Available`，Pod 为 `1/1 Ready`，PVC 为 `Bound`，容器重启次数为 0。
6. 启动日志确认 SQLite WAL 和 FTS5 均成功初始化。
7. 基础烟雾测试最终为 `14/14` 通过。
8. 手工删除 Pod 后 Deployment 自动重建；Pod 名发生变化，文章数重建前后均为 `1750`，证明 PVC 数据保持。
9. 原 systemd 服务始终继续监听 8000 端口；kind 验证通过 port-forward 使用 18080，没有切换正式流量。

### 验证中发现并处理的问题

- Debian APT 源在当前网络环境返回 404。镜像不需要额外系统包，因此删除了该安装层。
- Docker build 默认网络下载 PyPI 很慢。本机验证使用 `DOCKER_BUILD_FLAGS="--network=host --build-arg PIP_INDEX_URL=https://mirrors.cloud.tencent.com/pypi/simple"`；Dockerfile 默认仍使用官方 PyPI，可由构建参数覆盖。
- 绝对 SQLite URL 首次启动时跳过 PRAGMA/FTS，已修复并在重建日志中确认。
- 首次烟雾测试只有 Steam 冷缓存请求因 40 秒超时失败；实测完成时间约 80.5 秒，调整测试超时后 14/14 通过。
- `nxapi` 当前依赖审计报告 3 个 moderate 问题，来自锁定的第三方依赖；阶段 1 不做破坏性升级，后续需要单独评估升级兼容性。

### 当前限制

- 这一步仍然不是滚动升级：SQLite 与进程内 APScheduler 要求 `Recreate`，升级会有短暂停机。
- API 仍只有一个副本，不能水平扩容。
- kind 是本地验证集群，不承载正式公网流量，也不提供节点级高可用。
- Kubernetes 使用独立的 SQLite PVC 快照；systemd 与 K8s 没有共享同一个数据库文件。
- Nintendo 令牌没有自动从宿主机复制到集群，避免在迁移验证中隐式搬运敏感状态。
- 本地 overlay 使用 `ai-news-api:dev`；生产发布必须改用提交 SHA 或发布标签。

### 常用复现命令

```bash
make image DOCKER_BUILD_FLAGS="--network=host --build-arg PIP_INDEX_URL=https://mirrors.cloud.tencent.com/pypi/simple"
make cluster-up
make image-load
make seed-local-db
make sync-local-secrets
make deploy-local
make rollout-status
make smoke-k8s
```

销毁本地验证集群：

```bash
make cluster-down
```

### 回滚

当前没有切换正式流量，回滚只需 `make cluster-down`。原 systemd 服务和原 SQLite 数据库保持不变，无需恢复业务数据。

### 下一步

进入阶段 2 前先单独设计并验证 PostgreSQL + Alembic：建立 schema migration、SQLite 一致性导出、行数与抽样校验、失败回滚方案。完成数据库迁移之前，不增加 API 副本，也不把 Deployment 改为 RollingUpdate。

## 2026-07-15：从 Kind 切换到单节点 k3s 生产

- 在宿主机安装并固定 `k3s v1.36.2+k3s1`，启用 Kubernetes Secret 静态加密。
- 宿主机 Nginx 已占用 80/443 并管理 `kakaa.art` TLS，因此禁用 k3s 内置 Traefik 与 ServiceLB；Nginx 转发到固定 NodePort `30080`。
- 新增 `k3s-prod` overlay：`ai-news-prod` namespace、restricted Pod Security、RuntimeDefault seccomp、禁用 ServiceAccount token、5 GiB `local-path` PVC 与入站 NetworkPolicy。
- 将已经过 Kind 验证的应用镜像导入 k3s containerd，并用 SQLite online backup 完成最终一致性迁移。
- Nginx 切流后停止并禁用旧用户级 systemd 服务；公网 HTTPS 烟雾测试 `14/14` 通过。
- 删除 Kind 集群，k3s 的 API、CoreDNS、local-path provisioner 和 metrics-server 均保持 Ready，应用 Pod 重启次数为 0。
- 新增每日 03:15（Asia/Shanghai）备份 timer，备份先经过 `PRAGMA integrity_check`，本机保留 14 天。
- 迁移前、最终切换时和切换后的数据库备份保存在 `/var/backups/ai-news-hub`，权限为 `0600`。

当前仍是单节点、单副本、SQLite 架构；节点或系统盘故障会导致服务中断。本机备份必须进一步同步到异机或对象存储，才能覆盖整机故障。

## 2026-07-15：PostgreSQL 与 API 零宕机滚动升级

- 部署 PostgreSQL 18.4 单实例 StatefulSet 和 10 GiB `local-path` PVC，凭据仅存储在启用静态加密的 Kubernetes Secret。
- 引入 Alembic 1.18.5；初始 schema 和作者字段扩容均纳入版本迁移，线上 revision 为 `20260715_02 (head)`。
- 在两个只读 SQLite API Pod 持续服务期间完成数据导入，逐表校验：57 sources、17 hardware products、1805 articles、1070 scrape logs、471 price records。
- API 调度器通过 `APP_ROLE` 拆到单实例 worker；API 变为两个无状态副本。
- Nintendo 路由由 Nginx 固定转发到独立单实例 Pod，保留其 nxapi 文件状态，不再阻塞主体 API 滚动升级。
- PostgreSQL 切换窗口持续 106 秒，公网 readiness 连续检查 397 次，失败 0 次。
- 随后执行真实 API 滚动升级演练，18 秒内同时检查 readiness 与统计接口 58 次，失败 0 次。
- API 使用 `RollingUpdate`、`maxUnavailable: 0`、`maxSurge: 1` 和 PDB；当前 Service Endpoint 同时包含两个 Ready Pod。
- 每日备份已从 SQLite online backup 改为 PostgreSQL custom-format `pg_dump`，首次备份验证成功。

这实现的是应用版本发布零宕机；PostgreSQL、k3s 节点和宿主机仍是单点，数据库维护或整机故障不在当前零宕机范围内。

### 切换后前端占位状态故障

切换完成后数据库与 API 均正常，但页面停留在“数据源连接中”且没有渲染文章。排查确认 PostgreSQL仍有 1805 篇文章，根因是前端在发起 API 请求前执行 `IntersectionObserver.observe($('#feedHeading'))`；HTML 中实际元素为 `#latestFeed`，空元素触发 JavaScript异常并中断整个初始化函数。

修正选择器后通过双副本滚动发布上线，期间文章接口连续检查 68 次、失败 0 次，最终公网烟雾测试 `14/14` 通过。新增 `scripts/check_frontend_static.py`，用于在发布前检查静态 `$()` ID 选择器是否对应真实 HTML 元素。

## 2026-07-15：数据驱动的实时架构页

- 将服务拓扑、连接关系、能力与可用性边界写入版本化的 `backend/architecture.json`，前端不再写死图形结构。
- 新增脱敏接口 `/api/v1/system/architecture`，合并拓扑定义与当前 namespace 的实时运行摘要，状态缓存 5 秒，前端每 15 秒刷新。
- API 使用独立 `architecture-reader` ServiceAccount；Role 仅允许 `get/list` Deployment、StatefulSet、Pod 和 PVC，明确不能读取 Secret。
- ServiceAccount Token 通过单独 projected volume 挂载，仍保持 `automountServiceAccountToken: false`，令牌每小时轮换。
- 前端根据 JSON 动态生成分层节点、健康状态、Ready/Desired、重启次数、PVC 容量和 SVG 流光连线；小屏幕自动切换为纵向拓扑。
- 上线时公网首页连续检查 30 次均返回 200；API、Worker、Nintendo、PostgreSQL 与两个 PVC 实时状态均为 healthy，业务烟雾测试扩展为 `15/15`。
