"""AI News Hub — FastAPI 主应用 v3"""
import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Optional

from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, desc, or_
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from models import SessionLocal, Source, Article, ScrapeLog, HardwareProduct, PriceRecord, init_db, get_default_sources
from scraper import scrape_all_sources, cleanup_old_articles, cluster_articles
from price_tracker import update_product_prices, cleanup_old_price_records

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("ai-news-hub")

scheduler = BackgroundScheduler()

# 环境变量配置
SCRAPE_INTERVAL_HOURS = int(os.getenv("SCRAPE_INTERVAL_HOURS", "2"))

# ─── 简易 TTL 内存缓存 ─────────────────────────────────
_cache: dict[str, tuple[float, any]] = {}

def cache_get(key: str) -> any:
    """读取缓存，过期返回 None"""
    entry = _cache.get(key)
    if entry and time.time() < entry[0]:
        return entry[1]
    return None

def cache_set(key: str, value: any, ttl: int = 60):
    """写入缓存，ttl 单位秒"""
    _cache[key] = (time.time() + ttl, value)

def cache_clear(prefix: str = ""):
    """清除缓存（抓取完成后调用）"""
    if prefix:
        keys = [k for k in _cache if k.startswith(prefix)]
    else:
        keys = list(_cache.keys())
    for k in keys:
        _cache.pop(k, None)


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
    logger.info(f"🚀 AI News Hub v3 启动中...")
    init_db()
    sync_sources()  # 自动添加新源
    async def scheduled_scrape():
        await scrape_all_sources()
        cache_clear()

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
    # 价格追踪: 每 6 小时
    scheduler.add_job(
        lambda: asyncio.run(update_product_prices()),
        IntervalTrigger(hours=6),
        id="price_scrape_job", name="Price Tracker",
        next_run_time=datetime.now() + timedelta(seconds=30),
    )
    # 价格历史清理: 每 7 天
    scheduler.add_job(
        cleanup_old_price_records,
        IntervalTrigger(days=7),
        id="price_cleanup_job", name="Cleanup Price Records",
    )
    scheduler.start()
    logger.info(f"✅ 定时任务: 每 {SCRAPE_INTERVAL_HOURS} 小时抓取新闻 | 每 6 小时抓取价格")
    yield
    scheduler.shutdown()
    logger.info("👋 AI News Hub 已关闭")


app = FastAPI(title="AI News Hub API", version="4.0.0",
              description="全球 AI 资讯聚合平台 — 40+ 数据源，中英文全覆盖 + 硬件价格追踪")

app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"])
app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=6)  # 压缩 >500B 的响应

# ─── 缓存头中间件 ─────────────────────────────────────
@app.middleware("http")
async def add_cache_headers(request, call_next):
    response = await call_next(request)
    path = request.url.path
    # API 数据端点：短缓存
    if path.startswith("/api/v1/"):
        if path in ("/api/v1/stats", "/api/v1/categories", "/api/v1/tags", "/api/v1/top"):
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


# ─── API ──────────────────────────────────────────────

@app.get("/api/health")
async def health():
    session = SessionLocal()
    try:
        total = session.query(Article).count()
        active = session.query(Source).filter(Source.is_active == True).count()
        last_article = session.query(Article).order_by(desc(Article.fetched_at)).first()

        recent = datetime.utcnow() - timedelta(hours=4)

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
        rows = (
            session.query(Source, ScrapeLog.status, article_counts_subq.c.cnt)
            .outerjoin(latest_log_subq, Source.id == latest_log_subq.c.source_id)
            .outerjoin(ScrapeLog, ScrapeLog.id == latest_log_subq.c.max_log_id)
            .outerjoin(article_counts_subq, Source.id == article_counts_subq.c.source_id)
            .filter(Source.is_active == True)
            .all()
        )

        sources_status = []
        for src, last_status, art_count in rows:
            fetched_ok = src.last_fetched and src.last_fetched > recent
            sources_status.append({
                "name": src.name, "type": src.type, "active": src.is_active,
                "last_fetched": src.last_fetched.isoformat() if src.last_fetched else None,
                "healthy": fetched_ok,
                "last_status": last_status or "unknown",
                "article_count": art_count or 0,
            })

        return {
            "status": "ok", "version": "4.0.0",
            "stats": {"total_articles": total, "active_sources": active,
                      "last_fetch": last_article.fetched_at.isoformat() if last_article else None},
            "sources": sources_status,
        }
    finally:
        session.close()


@app.get("/api/v1/articles")
async def get_articles(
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
        query = session.query(Article)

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
            use_fts = len(search.strip()) > 2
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
                        use_fts = False  # 已匹配，不再走 LIKE
                except Exception:
                    pass  # FTS 查询语法错误时回退 LIKE

            if use_fts:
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
async def get_categories():
    cached = cache_get("categories")
    if cached is not None:
        return cached
    session = SessionLocal()
    try:
        results = session.query(Article.category, func.count(Article.id)).group_by(
            Article.category).order_by(desc(func.count(Article.id))).all()
        data = {"code": 0, "message": "success", "data": [
            {"name": cat, "count": count} for cat, count in results if cat
        ]}
        cache_set("categories", data, ttl=300)
        return data
    finally:
        session.close()


@app.get("/api/v1/tags")
async def get_tags(limit: int = Query(30, ge=1, le=100)):
    """热门标签云"""
    cache_key = f"tags_{limit}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached
    session = SessionLocal()
    try:
        articles = session.query(Article.tags).filter(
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
async def get_top_articles(limit: int = Query(10, ge=1, le=50)):
    """今日最值得看 Top N (综合相关度+新鲜度)"""
    session = SessionLocal()
    try:
        today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        articles = session.query(Article).filter(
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
async def get_stats():
    cached = cache_get("stats")
    if cached is not None:
        return cached
    session = SessionLocal()
    try:
        total = session.query(Article).count()
        today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        today_articles = session.query(Article).filter(Article.fetched_at >= today).count()
        active_sources = session.query(Source).filter(Source.is_active == True).count()
        last_log = session.query(ScrapeLog).order_by(desc(ScrapeLog.created_at)).first()

        cat_stats = session.query(Article.category, func.count(Article.id)).group_by(Article.category).all()

        # 7 天趋势 — 一条 GROUP BY 查询搞定
        seven_days_ago = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=6)
        daily_counts = dict(
            session.query(func.date(Article.fetched_at), func.count(Article.id))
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
        zh_cnt = session.query(Article).filter(Article.language == "zh").count()
        en_cnt = total - zh_cnt

        data = {"code": 0, "message": "success", "data": {
            "total_articles": total, "today_articles": today_articles,
            "active_sources": active_sources,
            "categories": {cat: count for cat, count in cat_stats if cat},
            "daily_trend": trend,
            "languages": {"zh": zh_cnt, "en": en_cnt},
            "last_scrape": last_log.created_at.isoformat() if last_log else None,
        }}
        cache_set("stats", data, ttl=120)
        return data
    finally:
        session.close()


@app.post("/api/v1/scrape/trigger")
async def trigger_scrape():
    logger.info("手动触发全量抓取...")
    results = await scrape_all_sources(force=True)
    cache_clear()  # 抓取完成后清所有缓存
    total_new = sum(r.get("new", 0) for r in results)
    return {"code": 0, "message": "抓取完成", "data": {"results": results, "total_new": total_new}}


@app.post("/api/v1/maintenance/cleanup-urls")
async def cleanup_broken_urls():
    """清理数据库中的无效 URL（相对路径、IP 地址跳转、非文章链接等）"""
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
async def trigger_price_scrape():
    """手动触发价格抓取"""
    logger.info("手动触发价格抓取...")
    results = await update_product_prices()
    cache_clear("price")
    return {"code": 0, "message": "价格抓取完成", "data": results}


# ─── 热点话题聚类 ──────────────────────────────────────

@app.get("/api/v1/clusters")
async def get_clusters(
    hours: int = Query(48, ge=6, le=168, description="时间窗口（小时）"),
    min_size: int = Query(2, ge=2, le=10, description="最少文章数"),
    limit: int = Query(10, ge=1, le=30),
):
    """热点话题聚合 — 将同一事件的多源报道自动聚成话题卡片"""
    cached = cache_get(f"clusters_{hours}_{min_size}_{limit}")
    if cached is not None:
        return cached

    session = SessionLocal()
    try:
        since = datetime.utcnow() - timedelta(hours=hours)
        rows = (
            session.query(Article)
            .filter(Article.fetched_at >= since)
            .order_by(desc(Article.fetched_at))
            .limit(500)
            .all()
        )

        if not rows:
            data = {"code": 0, "message": "success", "data": []}
            cache_set(f"clusters_{hours}_{min_size}_{limit}", data, ttl=120)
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
        cache_set(f"clusters_{hours}_{min_size}_{limit}", data, ttl=120)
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
        # 利用文件 mtime 做 ETag，配合 5 分钟缓存
        import hashlib
        etag = hashlib.md5(content.encode()).hexdigest()[:12]
        return HTMLResponse(
            content=content,
            headers={
                "Cache-Control": "public, max-age=300, s-maxage=600",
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
