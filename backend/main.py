"""AI News Hub — FastAPI 主应用 v3"""
import asyncio
import copy
import hashlib
import json
import logging
import os
import time
import re
from collections import deque
from difflib import SequenceMatcher
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Literal, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, Query, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, desc, or_, text
from pydantic import BaseModel, Field
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from models import IS_SQLITE, SessionLocal, Source, Article, ScrapeLog, HardwareProduct, PriceRecord, AnalyticsEvent, init_db, get_default_sources
from scraper import scrape_all_sources, cleanup_old_articles, cluster_articles
from price_tracker import update_product_prices, cleanup_old_price_records
from steam_tracker import SteamProfileError, get_steam_games, get_steam_profile
from psn_tracker import PSNError, get_psn_archive, get_psn_icon
from nintendo_tracker import complete_login as complete_nintendo_login, get_status as get_nintendo_status, start_login as start_nintendo_login
from cache_store import available as redis_available, clear as shared_cache_clear, get_json as shared_cache_get, metrics_snapshot as cache_metrics, rate_limit, set_json as shared_cache_set

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)

class _SensitiveDataFilter(logging.Filter):
    """防止第三方请求 URL 中的密钥或令牌进入日志。"""
    _pattern = re.compile(r"(?i)(key|npsso|access_token|id_token|session_token|session_token_code)=([^&\s]+)")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
            redacted = self._pattern.sub(r"\1=[redacted]", message)
            if redacted != message:
                record.msg, record.args = redacted, ()
        except Exception:
            pass
        return True

for _handler in logging.getLogger().handlers:
    _handler.addFilter(_SensitiveDataFilter())

logger = logging.getLogger("ai-news-hub")

NEWS_CHANNEL_CATEGORIES = {
    "ai": ("LLM", "Agent", "开源动态", "行业新闻", "深度文章", "AI工具", "AI硬件", "榜单"),
    "finance": ("财经政经",),
    "gaming": ("游戏资讯",),
    "society": ("社会要闻",),
}


def apply_news_channel(query, channel: Optional[str]):
    """将资讯频道约束应用到 Article 查询；未传 channel 时保持旧 API 行为。"""
    if not channel:
        return query
    categories = NEWS_CHANNEL_CATEGORIES.get(channel)
    if categories is None:
        raise HTTPException(status_code=422, detail=f"未知资讯频道: {channel}")
    return query.filter(Article.category.in_(categories))

scheduler = BackgroundScheduler()

# 环境变量配置
SCRAPE_INTERVAL_HOURS = int(os.getenv("SCRAPE_INTERVAL_HOURS", "2"))
APP_ROLE = os.getenv("APP_ROLE", "all").lower()
AUTO_CREATE_SCHEMA = os.getenv("AUTO_CREATE_SCHEMA", "true").lower() in ("1", "true", "yes")
READ_ONLY_MODE = os.getenv("READ_ONLY_MODE", "false").lower() in ("1", "true", "yes")
ARCHITECTURE_FILE = os.getenv(
    "ARCHITECTURE_FILE", os.path.join(os.path.dirname(__file__), "architecture.json")
)
KUBERNETES_NAMESPACE = os.getenv("KUBERNETES_NAMESPACE", "ai-news-prod")
KUBERNETES_API = os.getenv("KUBERNETES_API", "https://kubernetes.default.svc")
KUBERNETES_TOKEN_FILE = os.getenv(
    "KUBERNETES_TOKEN_FILE", "/var/run/secrets/architecture/token"
)
KUBERNETES_CA_FILE = os.getenv(
    "KUBERNETES_CA_FILE", "/var/run/secrets/architecture/ca.crt"
)
ANALYTICS_SALT = os.getenv("ANALYTICS_SALT", "ai-news-hub-local-analytics")
ANALYTICS_RETENTION_DAYS = int(os.getenv("ANALYTICS_RETENTION_DAYS", "180"))

# Prometheus 指标使用路由模板而非原始 URL，避免高基数标签。
HTTP_BUCKETS = (.01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 30)
_http_request_counts: dict[tuple[str, str, int], int] = {}
_http_duration_stats: dict[tuple[str, str], dict] = {}
_http_in_progress = 0
PROCESS_STARTED_AT = time.time()
_recent_requests: deque[tuple[float, float, int]] = deque(maxlen=5000)

# 图片二进制仅作进程内短缓存；结构化数据统一进入 Redis。
_binary_cache: dict[str, tuple[float, bytes]] = {}

def cache_get(key: str) -> any:
    """读取缓存，过期返回 None"""
    if key.startswith(("steam:image:", "psn:image:")):
        entry = _binary_cache.get(key)
        if entry and time.time() < entry[0]:
            return entry[1]
        _binary_cache.pop(key, None)
        return None
    return shared_cache_get(f"api:{key}")

def cache_set(key: str, value: any, ttl: int = 60):
    """写入缓存，ttl 单位秒"""
    if key.startswith(("steam:image:", "psn:image:")):
        _binary_cache[key] = (time.time() + ttl, value)
    else:
        shared_cache_set(f"api:{key}", value, ttl)

def cache_clear(prefix: str = ""):
    """清除缓存（抓取完成后调用）"""
    keys = [k for k in _binary_cache if k.startswith(prefix)] if prefix else list(_binary_cache)
    for k in keys:
        _binary_cache.pop(k, None)
    shared_cache_clear(f"api:{prefix}")


def _request_identity(request: Request) -> str:
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")


def enforce_rate_limit(request: Request, scope: str, limit: int, window: int, amount: int = 1) -> None:
    identity = f"{ANALYTICS_SALT}:{_request_identity(request)}"
    if not rate_limit(scope, identity, amount, limit, window):
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后重试")


def sync_sources():
    """同步默认数据源：新增源自动加入，已废弃源自动禁用。

    不会自动重新激活已被禁用的源（可能因网络原因被手动关闭）。
    """
    session = SessionLocal()
    try:
        defaults = get_default_sources()
        default_names = {s.name for s in defaults}
        default_map = {s.name: s for s in defaults}
        existing = {s.name: s for s in session.query(Source).all()}
        added = 0
        updated = 0
        deactivated = 0

        for name, src in default_map.items():
            if name not in existing:
                session.add(src)
                added += 1
            else:
                db_src = existing[name]
                changed = False
                if db_src.type != src.type:
                    db_src.type = src.type
                    changed = True
                if db_src.feed_url != src.feed_url:
                    db_src.feed_url = src.feed_url
                    changed = True
                if changed:
                    updated += 1

        # 禁用不在默认列表中的活跃源（如已废弃的微信搜狗源）
        for name, db_src in existing.items():
            if name not in default_names and db_src.is_active:
                db_src.is_active = False
                deactivated += 1
                logger.info(f"  ✕ 停用废弃源: {name}")

        if added or updated or deactivated:
            session.commit()
        if added:
            logger.info(f"✓ 新增 {added} 个数据源")
        if updated:
            logger.info(f"✓ 更新 {updated} 个数据源")
        if deactivated:
            logger.info(f"✓ 停用 {deactivated} 个废弃源")

        active = session.query(Source).filter(Source.is_active == True).count()
        logger.info(f"✓ 共 {len(default_map)} 个数据源 ({active} 活跃)")
    finally:
        session.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.ready = False
    logger.info("🚀 AI News Hub v3 启动中 (role=%s)...", APP_ROLE)
    if AUTO_CREATE_SCHEMA:
        init_db()
    if APP_ROLE in ("all", "worker"):
        sync_sources()  # 只由单实例 worker 同步，避免多 API Pod 竞争写入
    async def scheduled_scrape():
        await scrape_all_sources()
        cache_clear()

    if APP_ROLE in ("all", "worker"):
        scheduler.add_job(
            lambda: asyncio.run(scheduled_scrape()),
            IntervalTrigger(hours=SCRAPE_INTERVAL_HOURS),
            id="scrape_job", name="AI News Scraper",
            next_run_time=datetime.now() + timedelta(seconds=10),
        )
        scheduler.add_job(
            cleanup_old_articles,
            IntervalTrigger(hours=24),
            id="cleanup_job", name="Cleanup Articles",
        )
        scheduler.add_job(
            lambda: asyncio.run(update_product_prices()),
            IntervalTrigger(hours=6),
            id="price_scrape_job", name="Price Tracker",
            next_run_time=datetime.now() + timedelta(seconds=30),
        )
        scheduler.add_job(
            lambda: asyncio.run(get_steam_games(force=True)),
            IntervalTrigger(minutes=30),
            id="steam_refresh_job", name="Steam Games Refresh",
            next_run_time=datetime.now() + timedelta(minutes=30),
        )
        scheduler.add_job(
            cleanup_old_price_records,
            IntervalTrigger(days=7),
            id="price_cleanup_job", name="Cleanup Price Records",
        )
        scheduler.add_job(
            cleanup_old_analytics,
            IntervalTrigger(hours=24),
            id="analytics_cleanup_job", name="Cleanup Analytics Events",
        )
        scheduler.start()
    app.state.ready = True
    if scheduler.running:
        logger.info(f"✅ 定时任务: 每 {SCRAPE_INTERVAL_HOURS} 小时抓取新闻 | 每 6 小时抓取价格 | 每 30 分钟刷新 Steam")
    else:
        logger.info("✅ API 无状态模式：定时任务由 worker 执行")
    yield
    app.state.ready = False
    if scheduler.running:
        scheduler.shutdown()
    logger.info("👋 AI News Hub 已关闭")


app = FastAPI(title="资讯雷达 API", version="4.2.0",
              description="AI、财经政经、社会要闻与游戏资讯聚合平台 + 硬件价格追踪",
              lifespan=lifespan)
app.state.ready = False

app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"])
app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=6)  # 压缩 >500B 的响应


@app.middleware("http")
async def collect_http_metrics(request: Request, call_next):
    """记录低基数 HTTP 指标，同时给站内监控看板保留短期样本。"""
    started = time.perf_counter()
    status_code = 500
    global _http_in_progress
    _http_in_progress += 1
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        elapsed = time.perf_counter() - started
        route = request.scope.get("route")
        route_path = getattr(route, "path", request.url.path)
        if route_path.startswith("/static/"):
            route_path = "/static/{path}"
        count_key = (request.method, route_path, status_code)
        _http_request_counts[count_key] = _http_request_counts.get(count_key, 0) + 1
        duration_key = (request.method, route_path)
        stats = _http_duration_stats.setdefault(
            duration_key, {"count": 0, "sum": 0.0, "buckets": [0] * len(HTTP_BUCKETS)}
        )
        stats["count"] += 1
        stats["sum"] += elapsed
        for index, boundary in enumerate(HTTP_BUCKETS):
            if elapsed <= boundary:
                stats["buckets"][index] += 1
        _http_in_progress -= 1
        _recent_requests.append((time.time(), elapsed, status_code))


@app.middleware("http")
async def maintenance_write_guard(request, call_next):
    """Allow online database migration while preventing writes from diverging."""
    if READ_ONLY_MODE and request.method not in ("GET", "HEAD", "OPTIONS"):
        return JSONResponse(status_code=503, content={"detail": "数据库迁移中，写操作暂时不可用"})
    return await call_next(request)

# ─── 缓存头中间件 ─────────────────────────────────────
@app.middleware("http")
async def add_cache_headers(request, call_next):
    response = await call_next(request)
    path = request.url.path
    # API 数据端点：短缓存
    if path.startswith("/api/v1/"):
        if path.startswith("/api/v1/analytics"):
            response.headers["Cache-Control"] = "no-store"
        elif path in ("/api/v1/stats", "/api/v1/categories", "/api/v1/tags", "/api/v1/top"):
            response.headers["Cache-Control"] = "public, max-age=120, s-maxage=300"
        elif path.startswith("/api/v1/clusters"):
            response.headers["Cache-Control"] = "public, max-age=120, s-maxage=300"
        elif path.startswith("/api/v1/articles") and request.method == "GET":
            response.headers["Cache-Control"] = "public, max-age=60"
        elif path.startswith("/api/v1/prices/products") and "/history" in path:
            response.headers["Cache-Control"] = "public, max-age=600"
        elif path.startswith("/api/v1/prices"):
            response.headers["Cache-Control"] = "public, max-age=120"
        response.headers["Vary"] = "Accept-Encoding"
    elif path.startswith("/static/"):
        # 静态资源长期缓存（文件名不变）
        response.headers["Cache-Control"] = "public, max-age=86400, immutable"
    return response

FRONTEND_DIR = os.getenv("FRONTEND_DIR", os.path.join(os.path.dirname(__file__), "..", "frontend"))
if os.path.isdir(FRONTEND_DIR):
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

# ─── 缓存响应 helper ──────────────────────────────────

def cached_response(data: dict, max_age: int = 60) -> Response:
    """返回带 Cache-Control 头的 JSON 响应"""
    import json
    content = json.dumps(data, ensure_ascii=False)
    headers = {
        "Cache-Control": f"public, max-age={max_age}, s-maxage={max_age * 2}",
        "Vary": "Accept-Encoding",
    }
    return Response(content=content, media_type="application/json", headers=headers)


# ─── Helpers ──────────────────────────────────────────

def article_to_dict(a: Article) -> dict:
    return {
        "id": a.id, "title": a.title, "url": a.url,
        "summary": a.summary, "content_snippet": a.content_snippet,
        "source": a.source.name if a.source else None,
        "source_id": a.source_id, "category": a.category,
        "tags": (a.tags or "").split(",") if a.tags and a.tags.strip() else [],
        "author": a.author,
        "published_at": a.published_at.isoformat() if a.published_at else None,
        "fetched_at": a.fetched_at.isoformat() if a.fetched_at else None,
        "relevance_score": a.relevance_score, "language": a.language,
    }


class AnalyticsEventIn(BaseModel):
    event_type: Literal["page_view", "article_click"]
    path: str = Field(min_length=1, max_length=160)
    target: Optional[str] = Field(default=None, max_length=160)
    visitor_id: str = Field(min_length=8, max_length=100)
    session_id: str = Field(min_length=8, max_length=100)
    referrer: Optional[str] = Field(default=None, max_length=500)


class AnalyticsBatchIn(BaseModel):
    events: list[AnalyticsEventIn] = Field(min_length=1, max_length=20)


def _analytics_hash(value: str) -> str:
    return hashlib.sha256(f"{ANALYTICS_SALT}:{value}".encode()).hexdigest()


def _client_kind(user_agent: str) -> tuple[str, str]:
    ua = user_agent.lower()
    device = "bot" if any(x in ua for x in ("bot", "crawler", "spider")) else (
        "mobile" if any(x in ua for x in ("mobile", "android", "iphone")) else "desktop"
    )
    if "edg/" in ua:
        browser = "Edge"
    elif "firefox/" in ua:
        browser = "Firefox"
    elif "chrome/" in ua or "crios/" in ua:
        browser = "Chrome"
    elif "safari/" in ua:
        browser = "Safari"
    else:
        browser = "Other"
    return device, browser


def cleanup_old_analytics() -> int:
    cutoff = datetime.utcnow() - timedelta(days=ANALYTICS_RETENTION_DAYS)
    session = SessionLocal()
    try:
        deleted = session.query(AnalyticsEvent).filter(AnalyticsEvent.occurred_at < cutoff).delete()
        session.commit()
        logger.info("Analytics retention cleanup removed %s events", deleted)
        return deleted
    finally:
        session.close()


# ─── API ──────────────────────────────────────────────

@app.get("/health/live")
async def health_live():
    """存活探针：只证明 Web 进程与事件循环仍能响应。"""
    return {"status": "ok"}


@app.get("/health/ready")
async def health_ready():
    """就绪探针：启动流程已完成，且数据库可执行最小查询。"""
    if not app.state.ready:
        raise HTTPException(status_code=503, detail="application is starting or stopping")
    session = SessionLocal()
    try:
        session.execute(text("SELECT 1"))
    except Exception as exc:
        logger.warning("Readiness database check failed: %s", exc)
        raise HTTPException(status_code=503, detail="database is not ready") from exc
    finally:
        session.close()
    return {"status": "ok"}


@app.get("/api/health")
async def health(channel: Optional[str] = Query(None)):
    session = SessionLocal()
    try:
        article_query = apply_news_channel(session.query(Article), channel)
        source_query = session.query(Source).filter(Source.is_active == True)
        if channel:
            source_query = source_query.filter(
                Source.category.in_(NEWS_CHANNEL_CATEGORIES[channel])
            )
        total = article_query.count()
        active = source_query.count()
        last_article = article_query.order_by(desc(Article.fetched_at)).first()

        # 允许至少错过一次调度后再判定为过期，同时兼容自定义抓取周期。
        stale_after_hours = max(4, SCRAPE_INTERVAL_HOURS * 2 + 1)
        recent = datetime.utcnow() - timedelta(hours=stale_after_hours)

        # 一次查询获取所有活跃源的统计：最后日志 + 文章数
        # 子查询：每个源的最新日志 ID
        latest_log_subq = (
            session.query(ScrapeLog.source_id, func.max(ScrapeLog.id).label("max_log_id"))
            .group_by(ScrapeLog.source_id)
            .subquery()
        )

        # 子查询：每个源的文章数
        article_counts_subq = (
            session.query(Article.source_id, func.count(Article.id).label("cnt"))
            .group_by(Article.source_id)
            .subquery()
        )

        # 主查询：一次性 JOIN 所有信息
        rows_query = (
            session.query(Source, ScrapeLog.status, article_counts_subq.c.cnt)
            .outerjoin(latest_log_subq, Source.id == latest_log_subq.c.source_id)
            .outerjoin(ScrapeLog, ScrapeLog.id == latest_log_subq.c.max_log_id)
            .outerjoin(article_counts_subq, Source.id == article_counts_subq.c.source_id)
            .filter(Source.is_active == True)
        )
        if channel:
            rows_query = rows_query.filter(
                Source.category.in_(NEWS_CHANNEL_CATEGORIES[channel])
            )
        rows = rows_query.all()

        sources_status = []
        for src, last_status, art_count in rows:
            is_recent = bool(src.last_fetched and src.last_fetched > recent)
            is_success = last_status == "success"
            sources_status.append({
                "name": src.name, "type": src.type, "active": src.is_active,
                "last_fetched": src.last_fetched.isoformat() if src.last_fetched else None,
                "healthy": is_recent and is_success,
                "fresh": is_recent,
                "last_status": last_status or "unknown",
                "article_count": art_count or 0,
            })

        healthy_count = sum(1 for source in sources_status if source["healthy"])
        unhealthy_count = len(sources_status) - healthy_count
        health_rate = round(healthy_count / len(sources_status) * 100) if sources_status else 0
        overall_status = "ok" if unhealthy_count == 0 else ("degraded" if health_rate >= 50 else "critical")
        return {
            "status": overall_status, "version": "4.2.0",
            "stats": {"total_articles": total, "active_sources": active,
                      "healthy_sources": healthy_count, "unhealthy_sources": unhealthy_count,
                      "health_rate": health_rate, "stale_after_hours": stale_after_hours,
                      "last_fetch": last_article.fetched_at.isoformat() if last_article else None},
            "sources": sources_status,
        }
    finally:
        session.close()


def _metric_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _prometheus_payload() -> str:
    redis_up = 1 if redis_available() else 0
    redis_metrics = cache_metrics()
    lines = [
        "# HELP ai_news_app_info Application build information",
        "# TYPE ai_news_app_info gauge",
        f'ai_news_app_info{{version="4.1.0",role="{_metric_label(APP_ROLE)}"}} 1',
        "# HELP ai_news_http_requests_in_progress HTTP requests in progress",
        "# TYPE ai_news_http_requests_in_progress gauge",
        f"ai_news_http_requests_in_progress {_http_in_progress}",
        "# HELP ai_news_redis_up Whether Redis is reachable",
        "# TYPE ai_news_redis_up gauge",
        f"ai_news_redis_up {redis_up}",
        "# HELP ai_news_cache_operations_total Cache operation outcomes",
        "# TYPE ai_news_cache_operations_total counter",
        *[f'ai_news_cache_operations_total{{outcome="{name}"}} {value}' for name, value in sorted(redis_metrics.items())],
        "# HELP ai_news_http_requests_total HTTP requests",
        "# TYPE ai_news_http_requests_total counter",
    ]
    for (method, route, status), count in sorted(_http_request_counts.items()):
        lines.append(
            f'ai_news_http_requests_total{{method="{method}",route="{_metric_label(route)}",status="{status}"}} {count}'
        )
    lines.extend([
        "# HELP ai_news_http_request_duration_seconds HTTP request duration",
        "# TYPE ai_news_http_request_duration_seconds histogram",
    ])
    for (method, route), stats in sorted(_http_duration_stats.items()):
        labels = f'method="{method}",route="{_metric_label(route)}"'
        for boundary, count in zip(HTTP_BUCKETS, stats["buckets"]):
            lines.append(f'ai_news_http_request_duration_seconds_bucket{{{labels},le="{boundary:g}"}} {count}')
        lines.append(f'ai_news_http_request_duration_seconds_bucket{{{labels},le="+Inf"}} {stats["count"]}')
        lines.append(f'ai_news_http_request_duration_seconds_sum{{{labels}}} {stats["sum"]:.9f}')
        lines.append(f'ai_news_http_request_duration_seconds_count{{{labels}}} {stats["count"]}')
    return "\n".join(lines) + "\n"


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics():
    """Prometheus 抓取端点。"""
    return Response(content=_prometheus_payload(), media_type="text/plain; version=0.0.4; charset=utf-8")


@app.post("/api/v1/analytics/events", status_code=202)
async def collect_analytics(payload: AnalyticsBatchIn, request: Request):
    """接收匿名访问事件。原始客户端标识仅用于单向哈希后立即丢弃。"""
    enforce_rate_limit(request, "analytics", limit=120, window=60, amount=len(payload.events))

    device, browser = _client_kind(request.headers.get("user-agent", ""))
    now = datetime.utcnow()
    rows = []
    for event in payload.events:
        referrer_host = None
        if event.referrer:
            try:
                referrer_host = (urlparse(event.referrer).hostname or "")[:255] or None
            except ValueError:
                pass
        rows.append(AnalyticsEvent(
            event_type=event.event_type,
            path=event.path.strip(),
            target=event.target,
            visitor_hash=_analytics_hash(event.visitor_id),
            session_hash=_analytics_hash(event.session_id),
            referrer_host=referrer_host,
            device_type=device,
            browser=browser,
            occurred_at=now,
        ))
    session = SessionLocal()
    try:
        session.add_all(rows)
        session.commit()
    finally:
        session.close()
    return {"code": 0, "message": "accepted", "data": {"accepted": len(rows)}}


@app.get("/api/v1/analytics/dashboard")
async def analytics_dashboard(days: int = Query(7, ge=1, le=90)):
    """访问分析与当前 API 运行质量摘要。"""
    now = datetime.utcnow()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    previous_start = start - timedelta(days=days)
    live_since = now - timedelta(minutes=5)
    session = SessionLocal()
    try:
        page_filter = (
            AnalyticsEvent.event_type == "page_view", AnalyticsEvent.occurred_at >= start,
            AnalyticsEvent.device_type != "bot",
        )
        page_views = session.query(func.count(AnalyticsEvent.id)).filter(*page_filter).scalar() or 0
        visitors = session.query(func.count(func.distinct(AnalyticsEvent.visitor_hash))).filter(*page_filter).scalar() or 0
        sessions = session.query(func.count(func.distinct(AnalyticsEvent.session_hash))).filter(*page_filter).scalar() or 0
        clicks = session.query(func.count(AnalyticsEvent.id)).filter(
            AnalyticsEvent.event_type == "article_click", AnalyticsEvent.occurred_at >= start,
            AnalyticsEvent.device_type != "bot",
        ).scalar() or 0
        previous_views = session.query(func.count(AnalyticsEvent.id)).filter(
            AnalyticsEvent.event_type == "page_view",
            AnalyticsEvent.occurred_at >= previous_start,
            AnalyticsEvent.occurred_at < start,
            AnalyticsEvent.device_type != "bot",
        ).scalar() or 0
        live_visitors = session.query(func.count(func.distinct(AnalyticsEvent.session_hash))).filter(
            AnalyticsEvent.occurred_at >= live_since, AnalyticsEvent.device_type != "bot"
        ).scalar() or 0

        daily_rows = dict(session.query(
            func.date(AnalyticsEvent.occurred_at), func.count(AnalyticsEvent.id)
        ).filter(*page_filter).group_by(func.date(AnalyticsEvent.occurred_at)).all())
        trend = []
        for offset in range(days - 1, -1, -1):
            day = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=offset)
            trend.append({"date": day.strftime("%m-%d"), "views": daily_rows.get(day.strftime("%Y-%m-%d"), 0)})

        top_pages = [
            {"path": path, "views": count}
            for path, count in session.query(AnalyticsEvent.path, func.count(AnalyticsEvent.id))
            .filter(*page_filter).group_by(AnalyticsEvent.path)
            .order_by(desc(func.count(AnalyticsEvent.id))).limit(8).all()
        ]
        referrers = [
            {"name": host or "直接访问", "views": count}
            for host, count in session.query(AnalyticsEvent.referrer_host, func.count(AnalyticsEvent.id))
            .filter(*page_filter).group_by(AnalyticsEvent.referrer_host)
            .order_by(desc(func.count(AnalyticsEvent.id))).limit(8).all()
        ]
        devices = {
            name: count for name, count in session.query(
                AnalyticsEvent.device_type, func.count(AnalyticsEvent.id)
            ).filter(*page_filter).group_by(AnalyticsEvent.device_type).all()
        }
        article_rows = session.query(
            AnalyticsEvent.target, func.count(AnalyticsEvent.id)
        ).filter(
            AnalyticsEvent.event_type == "article_click", AnalyticsEvent.occurred_at >= start,
            AnalyticsEvent.target.isnot(None), AnalyticsEvent.device_type != "bot",
        ).group_by(AnalyticsEvent.target).order_by(desc(func.count(AnalyticsEvent.id))).limit(8).all()
        article_ids = [int(target) for target, _ in article_rows if target and target.isdigit()]
        article_names = {
            str(article.id): article.title for article in session.query(Article).filter(Article.id.in_(article_ids)).all()
        } if article_ids else {}
        top_articles = [
            {"id": target, "title": article_names.get(target, f"文章 #{target}"), "clicks": count}
            for target, count in article_rows
        ]
    finally:
        session.close()

    cutoff = time.time() - 300
    samples = [(duration, status) for ts, duration, status in _recent_requests if ts >= cutoff]
    durations = sorted(duration for duration, _ in samples)
    p95 = durations[min(len(durations) - 1, int(len(durations) * .95))] if durations else 0
    errors = sum(1 for _, status in samples if status >= 500)
    change_pct = round((page_views - previous_views) / previous_views * 100, 1) if previous_views else None
    return {"code": 0, "message": "success", "data": {
        "period_days": days,
        "overview": {
            "page_views": page_views, "unique_visitors": visitors, "sessions": sessions,
            "article_clicks": clicks, "live_visitors": live_visitors, "views_change_pct": change_pct,
        },
        "trend": trend, "top_pages": top_pages, "top_articles": top_articles,
        "referrers": referrers, "devices": devices,
        "performance": {
            "requests_5m": len(samples), "error_rate": round(errors / len(samples) * 100, 2) if samples else 0,
            "p95_ms": round(p95 * 1000), "uptime_seconds": round(time.time() - PROCESS_STARTED_AT),
            "scope": "current_api_instance", "redis_up": redis_available(),
        },
        "generated_at": now.isoformat(),
    }}


@app.get("/api/v1/articles")
async def get_articles(
    channel: Optional[str] = Query(None, description="资讯频道：ai / finance / gaming"),
    category: Optional[str] = Query(None),
    source_id: Optional[str] = Query(None),
    language: Optional[str] = Query(None),
    tag: Optional[str] = Query(None, description="按标签筛选"),
    search: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(24, ge=1, le=100),
    sort: str = Query("published_at"),
    order: str = Query("desc"),
):
    session = SessionLocal()
    try:
        query = apply_news_channel(session.query(Article), channel)

        if category:
            cats = [c.strip() for c in category.split(",")]
            query = query.filter(Article.category.in_(cats))
        if source_id:
            sids = [int(s.strip()) for s in source_id.split(",") if s.strip().isdigit()]
            if sids:
                query = query.filter(Article.source_id.in_(sids))
        if language:
            langs = [l.strip() for l in language.split(",")]
            query = query.filter(Article.language.in_(langs))
        if tag:
            tags = [t.strip() for t in tag.split(",")]
            conditions = [Article.tags.ilike(f"%{t}%") for t in tags]
            query = query.filter(or_(*conditions))
        id_order = {}
        if search:
            # 优先使用 FTS5 全文搜索（trigram tokenizer，支持中英文模糊匹配）
            # 短词（≤2 字符如 "AI"）trigram 无法匹配，直接回退 LIKE
            use_fts = IS_SQLITE and len(search.strip()) > 2
            matched_by_fts = False
            if use_fts:
                try:
                    from sqlalchemy import text
                    # trigram tokenizer: 直接传原字符串即可，无需 OR/前缀语法
                    # 对于混合中英文，trigram 自动处理
                    matched_ids = (
                        session.execute(
                            text("SELECT rowid FROM articles_fts WHERE articles_fts MATCH :q ORDER BY rank LIMIT 200"),
                            {"q": search.strip()},
                        )
                        .scalars().all()
                    )
                    if matched_ids:
                        query = query.filter(Article.id.in_(matched_ids))
                        id_order = {rid: i for i, rid in enumerate(matched_ids)}
                        matched_by_fts = True
                except Exception:
                    pass  # FTS 查询语法错误时回退 LIKE

            if not matched_by_fts:
                # FTS 未匹配或无结果 → 回退到 LIKE
                like = f"%{search}%"
                query = query.filter(or_(
                    Article.title.ilike(like), Article.summary.ilike(like),
                    Article.content_snippet.ilike(like),
                ))
        if date_from:
            try:
                dt_from = datetime.strptime(date_from, "%Y-%m-%d")
                query = query.filter(Article.published_at >= dt_from)
            except ValueError:
                pass
        if date_to:
            try:
                dt_to = datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)
                query = query.filter(Article.published_at < dt_to)
            except ValueError:
                pass

        sort_col = getattr(Article, sort, Article.published_at)
        query = query.order_by(sort_col.desc() if order != "asc" else sort_col.asc())

        total = query.count()
        total_pages = max(1, (total + page_size - 1) // page_size)
        items = query.offset((page - 1) * page_size).limit(page_size).all()

        # FTS 搜索时按相关性排序
        if search and id_order:
            items.sort(key=lambda a: id_order.get(a.id, 99999))

        return {"code": 0, "message": "success", "data": {
            "items": [article_to_dict(a) for a in items],
            "pagination": {"page": page, "page_size": page_size, "total": total, "total_pages": total_pages},
        }}
    finally:
        session.close()


@app.get("/api/v1/articles/{article_id}")
async def get_article(article_id: int):
    session = SessionLocal()
    try:
        a = session.query(Article).filter(Article.id == article_id).first()
        if not a:
            raise HTTPException(404, "文章不存在")
        return {"code": 0, "message": "success", "data": article_to_dict(a)}
    finally:
        session.close()


@app.get("/api/v1/categories")
async def get_categories(channel: Optional[str] = Query(None)):
    cache_key = f"categories_{channel or 'all'}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached
    session = SessionLocal()
    try:
        query = apply_news_channel(
            session.query(Article.category, func.count(Article.id)), channel
        )
        results = query.group_by(
            Article.category).order_by(desc(func.count(Article.id))).all()
        data = {"code": 0, "message": "success", "data": [
            {"name": cat, "count": count} for cat, count in results if cat
        ]}
        cache_set(cache_key, data, ttl=300)
        return data
    finally:
        session.close()


def _load_architecture_definition() -> dict:
    with open(ARCHITECTURE_FILE, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _workload_status(item: dict, kind: str, restart_count: int = 0) -> dict:
    spec = item.get("spec", {})
    status = item.get("status", {})
    desired = int(spec.get("replicas", 0) or 0)
    ready = int(status.get("readyReplicas", 0) or 0)
    available = int(status.get("availableReplicas", ready) or 0)
    updated = int(status.get("updatedReplicas", ready) or 0)
    state = "healthy" if desired > 0 and ready >= desired else "degraded" if ready > 0 else "down"
    return {
        "kind": kind,
        "desired": desired,
        "ready": ready,
        "available": available,
        "updated": updated,
        "restarts": restart_count,
        "state": state,
    }


async def _read_kubernetes_architecture_status(definition: dict) -> tuple[dict, str]:
    """Read a sanitized namespace summary using the projected read-only token."""
    if not (os.path.isfile(KUBERNETES_TOKEN_FILE) and os.path.isfile(KUBERNETES_CA_FILE)):
        return {}, "unavailable"

    import httpx

    token = open(KUBERNETES_TOKEN_FILE, "r", encoding="utf-8").read().strip()
    base = f"{KUBERNETES_API.rstrip('/')}"
    namespace = KUBERNETES_NAMESPACE
    headers = {"Authorization": f"Bearer {token}"}
    paths = {
        "deployments": f"/apis/apps/v1/namespaces/{namespace}/deployments",
        "statefulsets": f"/apis/apps/v1/namespaces/{namespace}/statefulsets",
        "pods": f"/api/v1/namespaces/{namespace}/pods",
        "pvcs": f"/api/v1/namespaces/{namespace}/persistentvolumeclaims",
    }
    async with httpx.AsyncClient(verify=KUBERNETES_CA_FILE, timeout=2.5) as client:
        responses = await asyncio.gather(
            *(client.get(base + path, headers=headers) for path in paths.values())
        )
    payloads = {}
    for key, response in zip(paths, responses):
        response.raise_for_status()
        payloads[key] = response.json().get("items", [])

    deployments = {x["metadata"]["name"]: x for x in payloads["deployments"]}
    statefulsets = {x["metadata"]["name"]: x for x in payloads["statefulsets"]}
    pvcs = {x["metadata"]["name"]: x for x in payloads["pvcs"]}
    restarts: dict[str, int] = {}
    for pod in payloads["pods"]:
        component = pod.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/component")
        if not component:
            continue
        count = sum(
            int(container.get("restartCount", 0) or 0)
            for container in pod.get("status", {}).get("containerStatuses", [])
        )
        restarts[component] = restarts.get(component, 0) + count

    result: dict[str, dict] = {}
    for node in definition.get("nodes", []):
        node_id = node["id"]
        kind = node.get("kind")
        if kind == "External":
            result[node_id] = {"kind": kind, "state": "reachable"}
        elif kind == "Deployment":
            name = node.get("workload", node_id)
            item = deployments.get(name)
            result[node_id] = (
                _workload_status(item, kind, restarts.get(name, 0))
                if item else {"kind": kind, "state": "unknown"}
            )
        elif kind == "StatefulSet":
            name = node.get("workload", node_id)
            item = statefulsets.get(name)
            result[node_id] = (
                _workload_status(item, kind, restarts.get(name, 0))
                if item else {"kind": kind, "state": "unknown"}
            )
        elif kind == "PersistentVolumeClaim":
            claim = pvcs.get(node.get("claim", ""))
            if claim:
                capacity = claim.get("status", {}).get("capacity", {}).get("storage")
                phase = claim.get("status", {}).get("phase", "Unknown")
                result[node_id] = {
                    "kind": kind,
                    "state": "healthy" if phase == "Bound" else "degraded",
                    "phase": phase,
                    "capacity": capacity,
                }
            else:
                result[node_id] = {"kind": kind, "state": "unknown"}
    return result, "kubernetes"


@app.get("/api/v1/system/architecture")
async def system_architecture():
    """Return versioned topology plus a sanitized, short-lived runtime summary."""
    cached = cache_get("system_architecture")
    if cached:
        return cached
    try:
        definition = _load_architecture_definition()
    except (OSError, ValueError) as exc:
        logger.error("Unable to load architecture definition: %s", exc)
        raise HTTPException(status_code=503, detail="Architecture definition unavailable")

    data = copy.deepcopy(definition)
    source = "unavailable"
    try:
        components, source = await _read_kubernetes_architecture_status(definition)
    except Exception as exc:
        logger.warning("Unable to read Kubernetes architecture status: %s", exc)
        components = {}
    data["status"] = {
        "source": source,
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "components": components,
    }
    response = {"code": 0, "message": "success", "data": data}
    cache_set("system_architecture", response, ttl=5)
    return response


@app.get("/api/v1/tags")
async def get_tags(
    limit: int = Query(30, ge=1, le=100),
    channel: Optional[str] = Query(None),
):
    """热门标签云"""
    cache_key = f"tags_{channel or 'all'}_{limit}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached
    session = SessionLocal()
    try:
        query = apply_news_channel(session.query(Article), channel)
        articles = query.with_entities(Article.tags).filter(
            Article.tags.isnot(None), Article.tags != ""
        ).limit(500).all()

        tag_counts = {}
        for (t,) in articles:
            for tag in t.split(","):
                tag = tag.strip()
                if tag:
                    tag_counts[tag] = tag_counts.get(tag, 0) + 1

        sorted_tags = sorted(tag_counts.items(), key=lambda x: -x[1])[:limit]
        max_cnt = sorted_tags[0][1] if sorted_tags else 1
        data = {"code": 0, "message": "success", "data": [
            {"name": name, "count": cnt, "weight": round(cnt / max_cnt, 2)}
            for name, cnt in sorted_tags
        ]}
        cache_set(cache_key, data, ttl=300)
        return data
    finally:
        session.close()


@app.get("/api/v1/top")
async def get_top_articles(
    limit: int = Query(10, ge=1, le=50),
    channel: Optional[str] = Query(None),
):
    """今日最值得看 Top N (综合相关度+新鲜度)"""
    session = SessionLocal()
    try:
        today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        query = apply_news_channel(session.query(Article), channel)
        articles = query.filter(
            Article.fetched_at >= today
        ).order_by(desc(Article.relevance_score)).limit(limit * 2).all()

        # 综合评分 = 相关度 * 0.6 + 新鲜度 * 0.4
        now = datetime.utcnow()
        scored = []
        for a in articles:
            hours_ago = max(0, (now - (a.published_at or a.fetched_at)).total_seconds() / 3600)
            freshness = max(0, 1 - hours_ago / 24)
            composite = a.relevance_score * 0.6 + freshness * 0.4
            scored.append((composite, a))

        scored.sort(key=lambda x: -x[0])
        return {"code": 0, "message": "success", "data": [
            article_to_dict(a) for _, a in scored[:limit]
        ]}
    finally:
        session.close()


@app.get("/api/v1/sources")
async def get_sources():
    session = SessionLocal()
    try:
        # 一次性 JOIN 获取所有源的 article count
        article_counts_subq = (
            session.query(Article.source_id, func.count(Article.id).label("cnt"))
            .group_by(Article.source_id)
            .subquery()
        )
        rows = (
            session.query(Source, article_counts_subq.c.cnt)
            .outerjoin(article_counts_subq, Source.id == article_counts_subq.c.source_id)
            .all()
        )
        return {"code": 0, "message": "success", "data": [
            {
                "id": src.id, "name": src.name, "url": src.url, "type": src.type,
                "category": src.category, "language": src.language,
                "is_active": src.is_active,
                "last_fetched": src.last_fetched.isoformat() if src.last_fetched else None,
                "article_count": cnt or 0,
            }
            for src, cnt in rows
        ]}
    finally:
        session.close()


@app.get("/api/v1/stats")
async def get_stats(channel: Optional[str] = Query(None)):
    cache_key = f"stats_{channel or 'all'}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached
    session = SessionLocal()
    try:
        article_query = apply_news_channel(session.query(Article), channel)
        total = article_query.count()
        today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        today_articles = article_query.filter(Article.fetched_at >= today).count()
        source_query = session.query(Source).filter(Source.is_active == True)
        if channel:
            source_query = source_query.filter(
                Source.category.in_(NEWS_CHANNEL_CATEGORIES[channel])
            )
        active_sources = source_query.count()
        last_log = session.query(ScrapeLog).order_by(desc(ScrapeLog.created_at)).first()

        cat_stats = apply_news_channel(
            session.query(Article.category, func.count(Article.id)), channel
        ).group_by(Article.category).all()

        # 7 天趋势 — 一条 GROUP BY 查询搞定
        seven_days_ago = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=6)
        daily_counts = dict(
            apply_news_channel(
                session.query(func.date(Article.fetched_at), func.count(Article.id)),
                channel,
            )
            .filter(Article.fetched_at >= seven_days_ago)
            .group_by(func.date(Article.fetched_at))
            .all()
        )
        trend = []
        for i in range(6, -1, -1):
            day = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=i)
            date_key = day.strftime("%Y-%m-%d")
            trend.append({"date": day.strftime("%m-%d"), "count": daily_counts.get(date_key, 0)})

        # 语言分布
        zh_cnt = article_query.filter(Article.language == "zh").count()
        en_cnt = total - zh_cnt

        data = {"code": 0, "message": "success", "data": {
            "total_articles": total, "today_articles": today_articles,
            "active_sources": active_sources,
            "categories": {cat: count for cat, count in cat_stats if cat},
            "daily_trend": trend,
            "languages": {"zh": zh_cnt, "en": en_cnt},
            "last_scrape": last_log.created_at.isoformat() if last_log else None,
        }}
        cache_set(cache_key, data, ttl=120)
        return data
    finally:
        session.close()


@app.post("/api/v1/scrape/trigger")
async def trigger_scrape(request: Request):
    enforce_rate_limit(request, "scrape-trigger", limit=2, window=300)
    logger.info("手动触发全量抓取...")
    results = await scrape_all_sources(force=True)
    cache_clear()  # 抓取完成后清所有缓存
    total_new = sum(r.get("new", 0) for r in results)
    return {"code": 0, "message": "抓取完成", "data": {"results": results, "total_new": total_new}}


@app.post("/api/v1/maintenance/cleanup-urls")
async def cleanup_broken_urls(request: Request):
    """清理数据库中的无效 URL（相对路径、IP 地址跳转、非文章链接等）"""
    enforce_rate_limit(request, "maintenance", limit=2, window=300)
    session = SessionLocal()
    try:
        cleaned = 0
        # 1. 清理相对路径 URL（以 / 开头，如 /link?url=...）
        rel_urls = session.query(Article).filter(
            Article.url.like("/%")
        ).all()
        for a in rel_urls:
            session.delete(a)
            cleaned += 1
            logger.info(f"清理相对路径 URL: [{a.id}] {a.url[:80]}")

        # 2. 清理纯 IP 地址的 URL（如 43.138.129.8）
        import re
        from urllib.parse import urlparse
        all_articles = session.query(Article).all()
        for a in all_articles:
            try:
                parsed = urlparse(a.url)
                host = parsed.hostname or ""
                if re.match(r'^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$', host):
                    if '/link' in parsed.path:
                        session.delete(a)
                        cleaned += 1
                        logger.info(f"清理 IP 跳转 URL: [{a.id}] {a.url[:80]}")
            except Exception:
                pass

        session.commit()
        return {"code": 0, "message": f"已清理 {cleaned} 条无效文章"}
    finally:
        session.close()


@app.get("/api/v1/scrape/logs")
async def get_scrape_logs(page: int = Query(1, ge=1), page_size: int = Query(30, ge=1, le=100)):
    session = SessionLocal()
    try:
        query = session.query(ScrapeLog).order_by(desc(ScrapeLog.created_at))
        total = query.count()
        items = query.offset((page - 1) * page_size).limit(page_size).all()
        return {"code": 0, "message": "success", "data": {
            "items": [{
                "id": l.id, "source": l.source.name if l.source else None,
                "status": l.status, "items_found": l.items_found,
                "items_new": l.items_new, "error_message": l.error_message,
                "created_at": l.created_at.isoformat() if l.created_at else None,
            } for l in items],
            "pagination": {"page": page, "page_size": page_size, "total": total},
        }}
    finally:
        session.close()


# ─── 硬件价格追踪 API ──────────────────────────────────

def _product_to_dict(p: HardwareProduct) -> dict:
    return {
        "id": p.id, "name": p.name, "product_type": p.product_type,
        "brand": p.brand, "model": p.model, "spec_summary": p.spec_summary,
        "current_price": p.current_price,
        "price_cny": p.price_cny,
        "price_usd": p.price_usd,
        "currency": p.currency,
        "url": p.url, "image_url": p.image_url,
        "source_site": p.source_site,
        "multi_source": p.multi_source or {},
        "price_trend": p.price_trend, "price_change_pct": p.price_change_pct,
        "last_updated": p.last_updated.isoformat() if p.last_updated else None,
    }


@app.get("/api/v1/prices/products")
async def get_price_products(
    product_type: Optional[str] = Query(None),
    sort: str = Query("name"),
    order: str = Query("asc"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
):
    """硬件产品列表 + 最新价格"""
    session = SessionLocal()
    try:
        query = session.query(HardwareProduct).filter(HardwareProduct.is_active == True)
        if product_type:
            types = [t.strip() for t in product_type.split(",")]
            query = query.filter(HardwareProduct.product_type.in_(types))

        sort_col = getattr(HardwareProduct, sort, HardwareProduct.name)
        query = query.order_by(sort_col.desc() if order == "desc" else sort_col.asc())

        total = query.count()
        items = query.offset((page - 1) * page_size).limit(page_size).all()

        return {"code": 0, "message": "success", "data": {
            "items": [_product_to_dict(p) for p in items],
            "pagination": {"page": page, "page_size": page_size, "total": total,
                          "total_pages": max(1, (total + page_size - 1) // page_size)},
        }}
    finally:
        session.close()


@app.get("/api/v1/prices/products/{product_id}")
async def get_price_product(product_id: int):
    """单个产品详情"""
    session = SessionLocal()
    try:
        p = session.query(HardwareProduct).filter(HardwareProduct.id == product_id).first()
        if not p:
            raise HTTPException(404, "产品不存在")
        return {"code": 0, "message": "success", "data": _product_to_dict(p)}
    finally:
        session.close()


@app.get("/api/v1/prices/products/{product_id}/history")
async def get_price_history(
    product_id: int,
    days: int = Query(90, ge=1, le=365),
):
    """产品价格历史（用于图表）"""
    session = SessionLocal()
    try:
        p = session.query(HardwareProduct).filter(HardwareProduct.id == product_id).first()
        if not p:
            raise HTTPException(404, "产品不存在")

        since = datetime.utcnow() - timedelta(days=days)
        records = (
            session.query(PriceRecord)
            .filter(
                PriceRecord.product_id == product_id,
                PriceRecord.recorded_at >= since,
            )
            .order_by(PriceRecord.recorded_at.asc())
            .all()
        )

        return {"code": 0, "message": "success", "data": {
            "product": _product_to_dict(p),
            "history": [
                {
                    "price": r.price,
                    "currency": r.currency,
                    "recorded_at": r.recorded_at.isoformat() if r.recorded_at else None,
                    "source_site": r.source_site,
                }
                for r in records
            ],
        }}
    finally:
        session.close()


@app.get("/api/v1/prices/products/{product_id}/listings")
async def get_product_listings(product_id: int):
    """产品多平台实时报价 — 返回各平台最新价格"""
    session = SessionLocal()
    try:
        p = session.query(HardwareProduct).filter(HardwareProduct.id == product_id).first()
        if not p:
            raise HTTPException(404, "产品不存在")

        # 从 multi_source JSON 获取活跃报价
        listings = []
        ms = p.multi_source or {}
        for source, data in ms.items():
            listings.append({
                "source_site": source,
                "price": data.get("price"),
                "currency": data.get("currency", "USD"),
                "url": data.get("url", ""),
                "updated": data.get("updated"),
            })

        # 按价格排序（同币种内）
        listings.sort(key=lambda x: (x["currency"], x["price"] or 0))

        return {"code": 0, "message": "success", "data": {
            "product": _product_to_dict(p),
            "listings": listings,
        }}
    finally:
        session.close()


@app.get("/api/v1/prices/stats")
async def get_price_stats():
    """价格追踪统计概览"""
    cache_key = "price_stats"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    session = SessionLocal()
    try:
        total = session.query(HardwareProduct).filter(HardwareProduct.is_active == True).count()
        with_price = session.query(HardwareProduct).filter(
            HardwareProduct.current_price.isnot(None)
        ).count()
        drops = session.query(HardwareProduct).filter(
            HardwareProduct.price_trend == "down"
        ).count()
        hikes = session.query(HardwareProduct).filter(
            HardwareProduct.price_trend == "up"
        ).count()
        type_counts = dict(
            session.query(HardwareProduct.product_type, func.count(HardwareProduct.id))
            .filter(HardwareProduct.is_active == True)
            .group_by(HardwareProduct.product_type)
            .all()
        )
        last_update = session.query(func.max(HardwareProduct.last_updated)).scalar()

        data = {"code": 0, "message": "success", "data": {
            "total_products": total,
            "with_price": with_price,
            "price_drops_24h": drops,
            "price_hikes_24h": hikes,
            "by_type": type_counts,
            "last_update": last_update.isoformat() if last_update else None,
        }}
        cache_set(cache_key, data, ttl=120)
        return data
    finally:
        session.close()


@app.post("/api/v1/prices/scrape")
async def trigger_price_scrape(request: Request):
    """手动触发价格抓取"""
    enforce_rate_limit(request, "price-scrape", limit=2, window=300)
    logger.info("手动触发价格抓取...")
    results = await update_product_prices()
    cache_clear("price")
    return {"code": 0, "message": "价格抓取完成", "data": results}


# ─── Steam 游戏数据 ───────────────────────────────────

@app.get("/api/v1/steam/games")
async def steam_games(request: Request, refresh: bool = False):
    """热门 Steam 游戏：中国区价格、折扣、在线人数和评价。"""
    if refresh:
        enforce_rate_limit(request, "steam-refresh", limit=3, window=300)
    games = await get_steam_games(force=refresh)
    return {"code": 0, "message": "success", "data": {
        "items": games,
        "total": len(games),
        "players_total": sum(g["players_now"] for g in games),
        "discounted": sum(1 for g in games if g["discount_percent"] > 0),
        "free": sum(1 for g in games if g["is_free"]),
    }}


@app.get("/api/v1/steam/profile")
async def steam_profile(request: Request, user: str = Query(..., min_length=2, max_length=200)):
    """查询公开的 Steam 玩家资料、最近游玩和完整游戏库。"""
    enforce_rate_limit(request, "steam-profile", limit=30, window=60)
    try:
        return {"code": 0, "message": "success", "data": await get_steam_profile(user)}
    except SteamProfileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Steam profile lookup failed")
        raise HTTPException(status_code=502, detail="Steam 服务暂时不可用") from exc


@app.get("/api/v1/steam/image/{appid}")
async def steam_image(appid: int):
    """同源代理 Steam 横版封面，避免客户端 CDN 热链失败。"""
    key = f"steam:image:{appid}"
    cached = cache_get(key)
    if cached:
        return Response(content=cached, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
    import httpx
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            response = await client.get(f"https://cdn.akamai.steamstatic.com/steam/apps/{appid}/header.jpg")
            response.raise_for_status()
        cache_set(key, response.content, 86400)
        return Response(content=response.content, media_type=response.headers.get("content-type", "image/jpeg"), headers={"Cache-Control": "public, max-age=86400"})
    except Exception as exc:
        raise HTTPException(status_code=404, detail="封面不可用") from exc


@app.get("/api/v1/psn/archive")
async def psn_archive(request: Request, user: str = Query("me", min_length=2, max_length=32), refresh: bool = False):
    """当前已连接 PlayStation 账号的奖杯档案。"""
    enforce_rate_limit(request, "psn-profile", limit=30, window=60)
    try:
        return {"code": 0, "message": "success", "data": await get_psn_archive(user, refresh)}
    except PSNError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("PSN archive lookup failed")
        raise HTTPException(status_code=502, detail="PlayStation 服务暂时不可用") from exc


@app.get("/api/v1/psn/image/{index}")
async def psn_image(index: int, user: str = Query("me", min_length=2, max_length=32)):
    key = f"psn:image:{user.lower()}:{index}"
    cached = cache_get(key)
    if cached:
        return Response(content=cached, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})
    try:
        content, media_type = await get_psn_icon(index, user)
        cache_set(key, content, 86400)
        return Response(content=content, media_type=media_type, headers={"Cache-Control": "public, max-age=86400"})
    except Exception as exc:
        raise HTTPException(status_code=404, detail="图片不可用") from exc


@app.get("/api/v1/nintendo/status")
async def nintendo_status():
    return {"code": 0, "message": "success", "data": await get_nintendo_status()}


def _game_key(name: str) -> str:
    value = name.lower().replace("trophies", "").replace("trophy", "")
    value = re.sub(r"[™®©]|\b(the|edition|complete|definitive|remastered|remake|game)\b", " ", value)
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", value)


@app.get("/api/v1/gaming/archive")
async def gaming_archive(request: Request, steam_user: str = Query(..., min_length=2, max_length=200),
                         psn_user: str = Query(..., min_length=2, max_length=32)):
    """合并 Steam 游戏库与 PlayStation 奖杯游戏。"""
    enforce_rate_limit(request, "gaming-archive", limit=20, window=60)
    steam, psn = await asyncio.gather(get_steam_profile(steam_user), get_psn_archive(psn_user))
    ps_games = psn["games"]
    unused = set(range(len(ps_games)))
    merged = []
    for game in steam["games"]:
        candidates = {_game_key(game.get("name", "")), _game_key(game.get("english_name", ""))}
        best_i, best_score = None, 0.0
        for i in unused:
            target = _game_key(ps_games[i]["name"])
            score = max((SequenceMatcher(None, key, target).ratio() for key in candidates if key and target), default=0)
            if score > best_score:
                best_i, best_score = i, score
        ps_game = ps_games[best_i] if best_i is not None and best_score >= .84 else None
        if ps_game:
            unused.remove(best_i)
        merged.append({"name": ps_game["name"] if ps_game else game["name"], "steam": True,
            "playstation": bool(ps_game), "steam_hours": game["playtime_hours"],
            "ps_progress": ps_game["progress"] if ps_game else None,
            "image": ps_game["icon"] if ps_game else game["cover"], "match_score": round(best_score, 2) if ps_game else None})
    for i in unused:
        game = ps_games[i]
        merged.append({"name": game["name"], "steam": False, "playstation": True,
            "steam_hours": None, "ps_progress": game["progress"], "image": game["icon"], "match_score": None})
    merged.sort(key=lambda g: (g["steam"] and g["playstation"], g["steam_hours"] or 0, g["ps_progress"] or 0), reverse=True)
    return {"code": 0, "message": "success", "data": {"steam_name": steam["personaname"],
        "psn_name": psn["online_id"], "total": len(merged),
        "both": sum(1 for g in merged if g["steam"] and g["playstation"]),
        "steam_only": sum(1 for g in merged if g["steam"] and not g["playstation"]),
        "ps_only": sum(1 for g in merged if g["playstation"] and not g["steam"]), "games": merged}}


@app.post("/api/v1/nintendo/auth/start")
async def nintendo_auth_start(request: Request):
    enforce_rate_limit(request, "nintendo-auth", limit=10, window=300)
    try:
        return {"code": 0, "message": "success", "data": {"login_url": await start_nintendo_login()}}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/v1/nintendo/auth/complete")
async def nintendo_auth_complete(payload: dict, request: Request):
    enforce_rate_limit(request, "nintendo-auth", limit=10, window=300)
    try:
        return {"code": 0, "message": "success", "data": await complete_nintendo_login(payload.get("callback_url", ""))}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ─── 热点话题聚类 ──────────────────────────────────────

@app.get("/api/v1/clusters")
async def get_clusters(
    hours: int = Query(48, ge=6, le=168, description="时间窗口（小时）"),
    min_size: int = Query(2, ge=2, le=10, description="最少文章数"),
    limit: int = Query(10, ge=1, le=30),
    channel: Optional[str] = Query(None),
):
    """热点话题聚合 — 将同一事件的多源报道自动聚成话题卡片"""
    cache_key = f"clusters_{channel or 'all'}_{hours}_{min_size}_{limit}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    session = SessionLocal()
    try:
        since = datetime.utcnow() - timedelta(hours=hours)
        rows = (
            apply_news_channel(session.query(Article), channel)
            .filter(Article.fetched_at >= since)
            .order_by(desc(Article.fetched_at))
            .limit(500)
            .all()
        )

        if not rows:
            data = {"code": 0, "message": "success", "data": []}
            cache_set(cache_key, data, ttl=120)
            return data

        # 转为 dict 列表用于聚类
        articles = [article_to_dict(a) for a in rows]
        clusters = cluster_articles(articles, min_cluster_size=min_size)

        # 构建响应：每个簇给一个代表标题 + 文章列表
        result = []
        for i, c in enumerate(clusters[:limit]):
            # 代表标题取簇内最高相关度文章的标题（或第一篇）
            best = max(c, key=lambda a: a.get("relevance_score", 0))
            # 收集簇内所有来源名称
            sources = list({a.get("source") for a in c if a.get("source")})
            result.append({
                "id": i,
                "title": best["title"],
                "article_count": len(c),
                "source_count": len(sources),
                "sources": sources[:8],
                "articles": c,
            })

        data = {"code": 0, "message": "success", "data": result}
        cache_set(cache_key, data, ttl=120)
        return data
    finally:
        session.close()


# ─── 前端 ──────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def serve_frontend():
    index_path = os.path.join(FRONTEND_DIR, "index.html")
    if os.path.isfile(index_path):
        with open(index_path, "r") as f:
            content = f.read()
        # SPA 入口必须始终重新验证；避免浏览器恢复历史版本的 HTML。
        import hashlib
        etag = hashlib.md5(content.encode()).hexdigest()[:12]
        return HTMLResponse(
            content=content,
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
                "ETag": etag,
                "Vary": "Accept-Encoding",
            }
        )
    return HTMLResponse("<h1>AI News Hub</h1><p>前端未找到。<br>API 文档: <a href='/docs'>/docs</a></p>")


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    dev_mode = os.getenv("DEV_MODE", "").lower() in ("1", "true", "yes")
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=dev_mode, log_level="info")
