# k3s 单节点生产运行手册

当前线上结构：

```text
Internet → host Nginx (80/443, TLS) → k3s NodePort 30080
         → Service/api → 2 × Deployment/api → PostgreSQL
                          ├→ Redis（共享缓存、限流、短租约锁）
                          ├→ Deployment/worker（单实例定时任务）
                          └→ Deployment/nintendo（单实例文件状态）
```

宿主机已有 Nginx 和证书，因此 k3s 安装时禁用了 Traefik 与 ServiceLB，避免争抢 80/443。外部只应放行 80/443；30080 仅供本机 Nginx 和受信网络访问。

## 日常检查

```bash
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
kubectl get nodes
kubectl -n ai-news-prod get pods,svc,pvc
kubectl -n ai-news-prod exec deployment/redis -- redis-cli INFO memory
kubectl -n ai-news-prod logs deployment/api --since=30m
make smoke-k3s
```

## 发布

当前没有外部镜像仓库，镜像由 Docker 构建后导入本机 k3s containerd：

```bash
docker build -f containers/api.Dockerfile -t ai-news-api:k3s-ha .
make import-k3s-image
make migrate-k3s-db
make deploy-k3s
KUBECONFIG=/etc/rancher/k3s/k3s.yaml kubectl -n ai-news-prod rollout restart deployment/api
make rollout-k3s
make smoke-k3s
```

正式 CI/CD 应改用带不可变版本或 digest 的私有镜像仓库。

API 固定为两个副本，滚动参数为 `maxUnavailable: 0`、`maxSurge: 1`。数据库变更必须采用向后兼容的 expand/contract 迁移，先运行 Alembic，再滚动 API；不要在同一版本中直接删除旧 Pod 仍会读取的列。

Redis 只保存可重建的缓存、限流计数和短租约锁，使用 96 MiB `allkeys-lru`，不启用持久化。Redis 故障时应用会降级为进程内缓存或直接查询 PostgreSQL，不应影响主数据完整性。

## 数据与备份

API 使用两个副本和 `RollingUpdate(maxUnavailable=0,maxSurge=1)`。PostgreSQL、worker 和 Nintendo 状态服务仍是单实例。每日 PostgreSQL custom-format 备份由用户级 `ai-news-k3s-backup.timer` 执行，默认保留 14 天：

```bash
systemctl --user status ai-news-k3s-backup.timer
ls -lh /var/backups/ai-news-hub
```

这些备份仍在同一块系统盘上；生产上还应同步到对象存储或另一台机器。

手动恢复前先暂停 API 和 worker，并使用 `pg_restore`：

```bash
KUBECONFIG=/etc/rancher/k3s/k3s.yaml kubectl -n ai-news-prod scale deployment/api deployment/worker --replicas=0
KUBECONFIG=/etc/rancher/k3s/k3s.yaml kubectl -n ai-news-prod cp /path/to/backup.dump postgres-0:/tmp/restore.dump
KUBECONFIG=/etc/rancher/k3s/k3s.yaml kubectl -n ai-news-prod exec postgres-0 -- sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" pg_restore --clean --if-exists --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" /tmp/restore.dump'
make deploy-k3s rollout-k3s smoke-k3s
```

## 回滚到旧进程

Nginx 切换前的配置保存在 `/etc/nginx/conf.d/kakaa.art.conf.pre-k3s-*`，迁移前数据库保存在 `/var/backups/ai-news-hub/`。恢复旧 Nginx 配置和数据库后，可重新链接并启动仓库中的 `ai-news-hub.service`。

## 当前边界

- 单节点故障会导致全站中断。
- `local-path` PVC 绑定本机磁盘，不能漂移到另一节点。
- PostgreSQL 当前为单实例，数据库维护或节点故障仍会中断服务。
- Redis 当前为单实例，但仅承载可丢失数据，故障不会丢失业务主数据。
- 应用的写接口尚无应用层鉴权；公网入口应继续限制管理接口，后续应在应用内补鉴权。
- TLS 证书当前由宿主机 Nginx 管理，需在到期前自动续签或替换。
