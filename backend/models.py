"""数据库模型定义"""
from datetime import datetime
from sqlalchemy import (
    Column, Integer, String, Text, Float, DateTime, Boolean,
    ForeignKey, JSON, Index, create_engine
)
from sqlalchemy.orm import DeclarativeBase, relationship, sessionmaker
import os

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///../data/ai_news.db")
db_path = None
IS_SQLITE = DATABASE_URL.startswith("sqlite")
if DATABASE_URL.startswith("sqlite:///"):
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.isabs(db_path):
        db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), db_path)
    DATABASE_URL = f"sqlite:///{db_path}"

engine_options = {
    "echo": False,
    "pool_size": 10,
    "max_overflow": 20,
    "pool_pre_ping": True,
    "pool_recycle": 1800,
}
if IS_SQLITE:
    engine_options["connect_args"] = {"check_same_thread": False}
engine = create_engine(DATABASE_URL, **engine_options)

# ─── SQLite 性能优化 pragmas ─────────────────────────
# 在 engine 创建后立即执行（每个新连接也会触发）
from sqlalchemy import event

@event.listens_for(engine, "connect")
def _set_sqlite_pragmas(dbapi_conn, connection_record):
    """为每个 SQLite 连接设置性能优化 pragmas"""
    import sqlite3
    if isinstance(dbapi_conn, sqlite3.Connection):
        dbapi_conn.execute("PRAGMA journal_mode=WAL;")        # Write-Ahead Logging — 读不阻塞写
        dbapi_conn.execute("PRAGMA synchronous=NORMAL;")       # 平衡安全与性能
        dbapi_conn.execute("PRAGMA cache_size=-8000;")         # ~8MB 页面缓存
        dbapi_conn.execute("PRAGMA mmap_size=268435456;")      # 256MB memory-mapped I/O
        dbapi_conn.execute("PRAGMA temp_store=MEMORY;")        # 临时表存内存
        dbapi_conn.execute("PRAGMA busy_timeout=5000;")        # 5s 忙等待而非立即报错
        dbapi_conn.execute("PRAGMA foreign_keys=ON;")

# 启动时立即执行一次（在已有连接上生效）
import sqlite3
if DATABASE_URL.startswith("sqlite"):
    try:
        raw_conn = sqlite3.connect(db_path)
        raw_conn.execute("PRAGMA journal_mode=WAL;")
        raw_conn.execute("PRAGMA synchronous=NORMAL;")
        raw_conn.execute("PRAGMA cache_size=-8000;")
        raw_conn.execute("PRAGMA mmap_size=268435456;")
        raw_conn.execute("PRAGMA temp_store=MEMORY;")
        raw_conn.execute("PRAGMA busy_timeout=5000;")
        raw_conn.close()
        print(f"✓ SQLite WAL 模式已激活 (cache=8MB, mmap=256MB)")
    except Exception as e:
        print(f"⚠ SQLite pragma 初始化: {e}")

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


class Source(Base):
    """数据源"""
    __tablename__ = "sources"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False, comment="来源名称")
    url = Column(Text, nullable=False, comment="来源URL")
    feed_url = Column(Text, nullable=True, comment="RSS/API feed URL")
    type = Column(String(20), nullable=False, default="rss", comment="类型: rss/arxiv/github_trending/sogou_wechat/producthunt/reddit_json")
    category = Column(String(50), nullable=True, comment="默认分类")
    language = Column(String(10), default="en")
    is_active = Column(Boolean, default=True)
    last_fetched = Column(DateTime, nullable=True)
    fetch_interval = Column(Integer, default=120, comment="抓取间隔(分钟)")
    created_at = Column(DateTime, default=datetime.utcnow)
    meta_info = Column(JSON, nullable=True, comment="额外配置(keywords, subreddits等)")

    articles = relationship("Article", back_populates="source")
    scrape_logs = relationship("ScrapeLog", back_populates="source")


class Article(Base):
    """文章"""
    __tablename__ = "articles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    title = Column(Text, nullable=False, comment="标题")
    url = Column(Text, unique=True, nullable=False, comment="原文链接")
    summary = Column(Text, nullable=True, comment="摘要")
    content_snippet = Column(Text, nullable=True, comment="内容片段")
    source_id = Column(Integer, ForeignKey("sources.id"), nullable=False)
    category = Column(String(50), nullable=True, comment="分类")
    tags = Column(String(500), nullable=True, comment="逗号分隔的标签")
    # Existing feeds may list many co-authors; SQLite never enforced the old 100-char limit.
    author = Column(String(200), nullable=True)
    published_at = Column(DateTime, nullable=True, comment="发布时间")
    fetched_at = Column(DateTime, default=datetime.utcnow, comment="抓取时间")
    relevance_score = Column(Float, default=0.5, comment="相关度评分")
    language = Column(String(10), default="en")
    meta_info = Column(JSON, nullable=True)

    source = relationship("Source", back_populates="articles")

    __table_args__ = (
        Index("idx_article_fetched_at", "fetched_at"),
        Index("idx_article_published_at", "published_at"),
        Index("idx_article_category", "category"),
        Index("idx_article_source_id", "source_id"),
        Index("idx_article_language", "language"),
        Index("idx_article_relevance", "relevance_score"),
        Index("idx_article_url", "url"),
    )


class ScrapeLog(Base):
    """抓取日志"""
    __tablename__ = "scrape_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    source_id = Column(Integer, ForeignKey("sources.id"), nullable=False)
    status = Column(String(20), default="success", comment="success/error")
    items_found = Column(Integer, default=0)
    items_new = Column(Integer, default=0)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    source = relationship("Source", back_populates="scrape_logs")

    __table_args__ = (
        Index("idx_scrape_log_source_id", "source_id"),
        Index("idx_scrape_log_created_at", "created_at"),
    )


class HardwareProduct(Base):
    """硬件产品 — 价格追踪"""
    __tablename__ = "hardware_products"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(200), nullable=False, comment="产品名")
    product_type = Column(String(20), nullable=False, comment="gpu/cpu/memory/storage/motherboard/psu/case")
    brand = Column(String(50), nullable=True, comment="品牌")
    model = Column(String(100), nullable=True, comment="型号/SKU")
    spec_summary = Column(String(500), nullable=True, comment="简要规格")
    current_price = Column(Float, nullable=True, comment="最新价格 (最低 USD)")
    price_cny = Column(Float, nullable=True, comment="最低 CNY 价格")
    price_usd = Column(Float, nullable=True, comment="最低 USD 价格")
    currency = Column(String(10), default="USD")
    url = Column(String(500), nullable=True, comment="购买链接")
    image_url = Column(String(500), nullable=True)
    source_site = Column(String(50), nullable=True, comment="价格来源")
    multi_source = Column(JSON, nullable=True, comment="多平台价格 e.g. {'京东':{price,url,updated}}")
    price_trend = Column(String(10), default="stable", comment="up/down/stable")
    price_change_pct = Column(Float, default=0.0, comment="24h价格变化%")
    is_active = Column(Boolean, default=True)
    last_updated = Column(DateTime, default=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)
    meta_info = Column(JSON, nullable=True)

    price_records = relationship("PriceRecord", back_populates="product",
                                  cascade="all, delete-orphan",
                                  order_by="PriceRecord.recorded_at")

    __table_args__ = (
        Index("idx_hw_product_type", "product_type"),
        Index("idx_hw_product_name", "name"),
        Index("idx_hw_current_price", "current_price"),
        Index("idx_hw_last_updated", "last_updated"),
    )


class PriceRecord(Base):
    """价格历史记录"""
    __tablename__ = "price_records"

    id = Column(Integer, primary_key=True, autoincrement=True)
    product_id = Column(Integer, ForeignKey("hardware_products.id"), nullable=False)
    price = Column(Float, nullable=False)
    currency = Column(String(10), default="USD")
    recorded_at = Column(DateTime, default=datetime.utcnow)
    source_site = Column(String(50), nullable=True)
    source_url = Column(String(500), nullable=True)

    product = relationship("HardwareProduct", back_populates="price_records")

    __table_args__ = (
        Index("idx_price_record_product_id", "product_id"),
        Index("idx_price_record_recorded_at", "recorded_at"),
        Index("idx_price_record_product_date", "product_id", "recorded_at"),
    )


class AnalyticsEvent(Base):
    """匿名网站访问事件；不保存原始 IP 或客户端标识。"""
    __tablename__ = "analytics_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_type = Column(String(30), nullable=False, comment="page_view/article_click")
    path = Column(String(160), nullable=False)
    target = Column(String(160), nullable=True, comment="文章 ID 等事件目标")
    visitor_hash = Column(String(64), nullable=False)
    session_hash = Column(String(64), nullable=False)
    referrer_host = Column(String(255), nullable=True)
    device_type = Column(String(20), nullable=False, default="unknown")
    browser = Column(String(30), nullable=False, default="unknown")
    occurred_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("idx_analytics_occurred_at", "occurred_at"),
        Index("idx_analytics_event_time", "event_type", "occurred_at"),
        Index("idx_analytics_visitor_time", "visitor_hash", "occurred_at"),
        Index("idx_analytics_session_time", "session_hash", "occurred_at"),
        Index("idx_analytics_path_time", "path", "occurred_at"),
    )


def get_default_sources() -> list[Source]:
    """返回默认数据源 — 全部使用可直接访问的源，不依赖 RSSHub"""
    return [
        # ═══════════════ 英文 RSS (直接源) ═══════════════
        Source(name="Hacker News AI", url="https://news.ycombinator.com/",
               feed_url="https://hnrss.org/newest?q=AI+OR+LLM+OR+GPT+OR+Claude+OR+agent+OR+model",
               type="rss", category="LLM", language="en"),
        Source(name="Reddit r/MachineLearning", url="https://www.reddit.com/r/MachineLearning/",
               type="reddit_rss", category="LLM", language="en",
               meta_info={"subreddits": ["MachineLearning"]}),
        Source(name="Reddit r/artificial", url="https://www.reddit.com/r/artificial/",
               type="reddit_rss", category="行业新闻", language="en",
               meta_info={"subreddits": ["artificial"]}),
        Source(name="Reddit r/LocalLLaMA", url="https://www.reddit.com/r/LocalLLaMA/",
               type="reddit_rss", category="开源动态", language="en",
               meta_info={"subreddits": ["LocalLLaMA"]}),
        Source(name="Reddit r/singularity", url="https://www.reddit.com/r/singularity/",
               type="reddit_rss", category="LLM", language="en",
               meta_info={"subreddits": ["singularity"]}),
        Source(name="Hugging Face Blog", url="https://huggingface.co/blog",
               feed_url="https://huggingface.co/blog/feed.xml",
               type="rss", category="开源动态", language="en"),
        Source(name="HuggingFace Daily Papers", url="https://huggingface.co/papers",
               type="huggingface_daily", category="深度文章", language="en"),
        Source(name="OpenAI Blog", url="https://openai.com/blog/",
               feed_url="https://openai.com/blog/rss.xml",
               type="rss", category="LLM", language="en"),
        Source(name="Anthropic News", url="https://www.anthropic.com/news",
               type="anthropic_news", category="LLM", language="en"),
        Source(name="Google AI Blog", url="https://blog.google/technology/ai/",
               feed_url="https://blog.google/technology/ai/rss/",
               type="rss", category="深度文章", language="en"),
        Source(name="Google DeepMind", url="https://deepmind.google/discover/blog/",
               feed_url="https://deepmind.google/blog/rss.xml",
               type="rss", category="深度文章", language="en"),
        Source(name="The Verge AI", url="https://www.theverge.com/ai-artificial-intelligence",
               feed_url="https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
               type="rss", category="行业新闻", language="en"),
        Source(name="TechCrunch AI", url="https://techcrunch.com/category/artificial-intelligence/",
               feed_url="https://techcrunch.com/category/artificial-intelligence/feed/",
               type="rss", category="行业新闻", language="en"),
        Source(name="VentureBeat AI", url="https://venturebeat.com/category/ai/",
               feed_url="https://venturebeat.com/category/ai/feed/",
               type="rss", category="行业新闻", language="en"),
        Source(name="Ars Technica AI", url="https://arstechnica.com/ai/",
               feed_url="https://feeds.arstechnica.com/arstechnica/technology-lab",
               type="rss", category="行业新闻", language="en"),
        Source(name="MIT Tech Review AI", url="https://www.technologyreview.com/topic/artificial-intelligence/",
               feed_url="https://www.technologyreview.com/topic/artificial-intelligence/feed/",
               type="rss", category="深度文章", language="en"),
        Source(name="Towards Data Science", url="https://towardsdatascience.com/",
               feed_url="https://towardsdatascience.com/feed",
               type="rss", category="深度文章", language="en"),
        Source(name="Machine Learning Mastery", url="https://machinelearningmastery.com/",
               feed_url="https://machinelearningmastery.com/feed/",
               type="rss", category="深度文章", language="en"),
        Source(name="MarkTechPost AI", url="https://www.marktechpost.com/",
               feed_url="https://www.marktechpost.com/feed/",
               type="rss", category="LLM", language="en"),
        Source(name="Wired AI", url="https://www.wired.com/tag/artificial-intelligence/",
               feed_url="https://www.wired.com/feed/tag/ai/latest/rss",
               type="rss", category="行业新闻", language="en"),

        # ── 论文 ──
        Source(name="ArXiv cs.AI+cs.CL+cs.LG", url="https://arxiv.org/",
               feed_url="http://export.arxiv.org/api/query?search_query=cat:cs.AI&sortBy=submittedDate&sortOrder=descending&max_results=30",
               type="arxiv", category="深度文章", language="en"),

        # ── GitHub ──
        Source(name="GitHub Trending AI", url="https://github.com/trending",
               type="github_trending", category="开源动态", language="en"),

        # ── ProductHunt ──
        Source(name="ProductHunt AI", url="https://www.producthunt.com/topics/ai",
               type="producthunt", category="AI工具", language="en"),

        # ── InfoQ (直接 RSS) ──
        Source(name="InfoQ AI/ML", url="https://www.infoq.com/ai-ml-data-engineering/",
               feed_url="https://feed.infoq.com/",
               type="rss", category="深度文章", language="en"),

        # ═══════════════ 中文源 (直接网站抓取，不依赖 RSSHub) ═══════════════
        # 36氪 - 直接有 RSS
        Source(name="36氪 AI", url="https://36kr.com/information/AI/",
               feed_url="https://36kr.com/feed",
               type="rss", category="行业新闻", language="zh"),
        # 机器之心 - 直接抓网页
        Source(name="机器之心", url="https://www.jiqizhixin.com/",
               type="generic_html", category="深度文章", language="zh"),
        # 量子位 - 直接抓网页
        Source(name="量子位", url="https://www.qbitai.com/",
               type="generic_html", category="行业新闻", language="zh"),
        # 少数派
        Source(name="少数派 AI", url="https://sspai.com/tag/AI",
               feed_url="https://sspai.com/feed",
               type="rss", category="AI工具", language="zh"),
        # ═══════════════ AI 公司官方博客 ═══════════════
        Source(name="Together AI Blog", url="https://www.together.ai/blog",
               feed_url="https://www.together.ai/blog/rss.xml",
               type="rss", category="LLM", language="en"),
        Source(name="LangChain Blog", url="https://blog.langchain.com",
               feed_url="https://blog.langchain.com/rss.xml",
               type="rss", category="Agent", language="en"),

        # ═══════════════ 中国 AI 公司 ═══════════════
        Source(name="智谱 AI", url="https://open.bigmodel.cn/",
               feed_url="https://open.bigmodel.cn/blog",
               type="generic_html", category="LLM", language="zh"),
        Source(name="MiniMax 技术博客", url="https://www.minimaxi.com/blog",
               type="generic_html", category="LLM", language="zh"),
        Source(name="DeepSeek 动态", url="https://api-docs.deepseek.com/news",
               type="generic_html", category="LLM", language="zh"),

        # ═══════════════ AI 硬件新闻 ═══════════════
        Source(name="Tom's Hardware", url="https://www.tomshardware.com/",
               feed_url="https://www.tomshardware.com/feeds/all",
               type="rss", category="AI硬件", language="en"),
        Source(name="Serve The Home", url="https://www.servethehome.com/",
               feed_url="https://www.servethehome.com/feed/",
               type="rss", category="AI硬件", language="en"),
        Source(name="TechPowerUp", url="https://www.techpowerup.com/",
               feed_url="https://www.techpowerup.com/rss/news",
               type="rss", category="AI硬件", language="en"),
        Source(name="Phoronix", url="https://www.phoronix.com/",
               feed_url="https://www.phoronix.com/rss.php",
               type="rss", category="AI硬件", language="en"),
        Source(name="SemiAnalysis", url="https://www.semianalysis.com/",
               feed_url="https://www.semianalysis.com/feed/",
               type="rss", category="AI硬件", language="en"),
        Source(name="超能网", url="https://www.expreview.com/",
               feed_url="https://www.expreview.com/rss.php",
               type="rss", category="AI硬件", language="zh"),
        Source(name="Chiphell", url="https://www.chiphell.com/",
               type="generic_html", category="AI硬件", language="zh"),

        # ═══════════════ 财经政经资讯 ═══════════════
        Source(name="中国新闻网财经", url="https://www.chinanews.com.cn/finance/",
               feed_url="https://www.chinanews.com.cn/rss/finance.xml",
               type="rss", category="财经政经", language="zh"),
        Source(name="中国新闻网时政", url="https://www.chinanews.com.cn/china/",
               feed_url="https://www.chinanews.com.cn/rss/china.xml",
               type="rss", category="财经政经", language="zh"),
        Source(name="BBC Business", url="https://www.bbc.com/news/business",
               feed_url="https://feeds.bbci.co.uk/news/business/rss.xml",
               type="rss", category="财经政经", language="en"),
        Source(name="BBC World", url="https://www.bbc.com/news/world",
               feed_url="https://feeds.bbci.co.uk/news/world/rss.xml",
               type="rss", category="财经政经", language="en"),

        # ═══════════════ 游戏资讯 ═══════════════
        Source(name="Eurogamer News", url="https://www.eurogamer.net/news",
               feed_url="https://www.eurogamer.net/feed/news",
               type="rss", category="游戏资讯", language="en"),
        Source(name="GamesIndustry.biz", url="https://www.gamesindustry.biz/",
               feed_url="https://www.gamesindustry.biz/feed",
               type="rss", category="游戏资讯", language="en"),
        Source(name="PC Gamer", url="https://www.pcgamer.com/news/",
               feed_url="https://www.pcgamer.com/rss/",
               type="rss", category="游戏资讯", language="en"),
        Source(name="IGN", url="https://www.ign.com/news",
               feed_url="https://feeds.feedburner.com/ign/all",
               type="rss", category="游戏资讯", language="en"),

        # ═══════════════ 重大社会新闻 ═══════════════
        Source(name="中国新闻网社会", url="https://www.chinanews.com.cn/sh/",
               feed_url="https://www.chinanews.com.cn/rss/society.xml",
               type="rss", category="社会要闻", language="zh"),
        Source(name="人民网社会", url="http://society.people.com.cn/",
               feed_url="https://www.people.com.cn/rss/society.xml",
               type="rss", category="社会要闻", language="zh"),
        Source(name="中央社社会", url="https://www.cna.com.tw/list/asoc.aspx",
               feed_url="https://feeds.feedburner.com/rsscna/social",
               type="rss", category="社会要闻", language="zh"),
        Source(name="BBC Top Stories", url="https://www.bbc.com/news",
               feed_url="https://feeds.bbci.co.uk/news/rss.xml",
               type="rss", category="社会要闻", language="en"),
    ]


def init_db():
    """初始化数据库和默认数据"""
    # 删除旧表重建 (开发阶段)
    # Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)

    # ─── FTS5 全文搜索虚拟表 ──────────────────────────
    try:
        import sqlite3
        if IS_SQLITE:
            raw = sqlite3.connect(db_path)
            raw.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
                    title, summary, content_snippet, tags,
                    content='articles', content_rowid='id',
                    tokenize='trigram'
                );
            """)
            # 触发器：插入/更新/删除时自动同步
            raw.executescript("""
                CREATE TRIGGER IF NOT EXISTS articles_fts_insert AFTER INSERT ON articles BEGIN
                    INSERT INTO articles_fts(rowid, title, summary, content_snippet, tags)
                    VALUES (new.id, new.title, new.summary, new.content_snippet, new.tags);
                END;
                CREATE TRIGGER IF NOT EXISTS articles_fts_delete AFTER DELETE ON articles BEGIN
                    INSERT INTO articles_fts(articles_fts, rowid, title, summary, content_snippet, tags)
                    VALUES ('delete', old.id, old.title, old.summary, old.content_snippet, old.tags);
                END;
                CREATE TRIGGER IF NOT EXISTS articles_fts_update AFTER UPDATE ON articles BEGIN
                    INSERT INTO articles_fts(articles_fts, rowid, title, summary, content_snippet, tags)
                    VALUES ('delete', old.id, old.title, old.summary, old.content_snippet, old.tags);
                    INSERT INTO articles_fts(rowid, title, summary, content_snippet, tags)
                    VALUES (new.id, new.title, new.summary, new.content_snippet, new.tags);
                END;
            """)
            # 将已有数据填充 FTS 索引
            raw.execute("INSERT INTO articles_fts(articles_fts) VALUES('rebuild');")
            raw.commit()
            raw.close()
            print("✓ FTS5 全文搜索索引已就绪")
    except Exception as e:
        print(f"⚠ FTS5 初始化: {e}")

    session = SessionLocal()
    try:
        existing = session.query(Source).count()
        if existing == 0:
            sources = get_default_sources()
            session.add_all(sources)
            session.commit()
            print(f"✓ 已初始化 {len(sources)} 个数据源")
        else:
            print(f"✓ 已有 {existing} 个数据源")
    finally:
        session.close()

    # 初始化默认硬件产品（容错：表可能还未创建）
    try:
        seed_default_products()
    except Exception as e:
        print(f"⚠ 硬件产品初始化跳过: {e}")


def seed_default_products():
    """初始化默认追踪的硬件产品列表"""
    session = SessionLocal()
    try:
        if session.query(HardwareProduct).count() > 0:
            return
        products = [
            # ── GPU ──
            HardwareProduct(name="NVIDIA GeForce RTX 5090", product_type="gpu",
                            brand="NVIDIA", model="RTX 5090",
                            spec_summary="32GB GDDR7, 21760 CUDA Cores",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="NVIDIA GeForce RTX 5080", product_type="gpu",
                            brand="NVIDIA", model="RTX 5080",
                            spec_summary="16GB GDDR7, 10752 CUDA Cores",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="NVIDIA GeForce RTX 4090", product_type="gpu",
                            brand="NVIDIA", model="RTX 4090",
                            spec_summary="24GB GDDR6X, 16384 CUDA Cores",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="NVIDIA GeForce RTX 4070 Ti Super", product_type="gpu",
                            brand="NVIDIA", model="RTX 4070 Ti Super",
                            spec_summary="16GB GDDR6X, 8448 CUDA Cores",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="AMD Radeon RX 7900 XTX", product_type="gpu",
                            brand="AMD", model="RX 7900 XTX",
                            spec_summary="24GB GDDR6, 6144 Stream Processors",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="AMD Radeon RX 9070 XT", product_type="gpu",
                            brand="AMD", model="RX 9070 XT",
                            spec_summary="16GB GDDR6, RDNA 4 Architecture",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="NVIDIA GeForce RTX 5070 Ti", product_type="gpu",
                            brand="NVIDIA", model="RTX 5070 Ti",
                            spec_summary="16GB GDDR7, 8960 CUDA Cores, Blackwell",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="AMD Radeon RX 9060 XT", product_type="gpu",
                            brand="AMD", model="RX 9060 XT",
                            spec_summary="16GB GDDR6, RDNA 4 Architecture",
                            source_site="PCPartPicker", currency="USD"),
            # ── CPU ──
            HardwareProduct(name="AMD Ryzen 9 9950X3D", product_type="cpu",
                            brand="AMD", model="Ryzen 9 9950X3D",
                            spec_summary="16C/32T, 3D V-Cache, AM5",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="AMD Ryzen 7 9800X3D", product_type="cpu",
                            brand="AMD", model="Ryzen 7 9800X3D",
                            spec_summary="8C/16T, 3D V-Cache, AM5",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="AMD Ryzen 7 7800X3D", product_type="cpu",
                            brand="AMD", model="Ryzen 7 7800X3D",
                            spec_summary="8C/16T, 3D V-Cache, AM5",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="Intel Core Ultra 9 285K", product_type="cpu",
                            brand="Intel", model="Ultra 9 285K",
                            spec_summary="24C/24T, LGA1851, Arrow Lake",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="Intel Core i9-14900K", product_type="cpu",
                            brand="Intel", model="i9-14900K",
                            spec_summary="24C/32T, LGA1700, Raptor Lake Refresh",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="Intel Core i7-14700K", product_type="cpu",
                            brand="Intel", model="i7-14700K",
                            spec_summary="20C/28T, LGA1700, Raptor Lake Refresh",
                            source_site="PCPartPicker", currency="USD"),
            # ── 内存 ──
            HardwareProduct(name="G.Skill Trident Z5 DDR5-6000 32GB", product_type="memory",
                            brand="G.Skill", model="DDR5-6000 CL30",
                            spec_summary="2x16GB, DDR5-6000, CL30-38-38-96",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="Corsair Vengeance DDR5-6000 32GB", product_type="memory",
                            brand="Corsair", model="DDR5-6000 CL30",
                            spec_summary="2x16GB, DDR5-6000, CL30-36-36-76",
                            source_site="PCPartPicker", currency="USD"),
            HardwareProduct(name="Kingston Fury Beast DDR5-6000 32GB", product_type="memory",
                            brand="Kingston", model="DDR5-6000 CL30",
                            spec_summary="2x16GB, DDR5-6000, CL30",
                            source_site="PCPartPicker", currency="USD"),
        ]
        session.add_all(products)
        session.commit()
        print(f"✓ 已初始化 {len(products)} 个默认硬件产品")
    finally:
        session.close()
