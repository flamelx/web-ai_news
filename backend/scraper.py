"""多源新闻爬虫引擎 v3 — 30+ 数据源，增强反爬 + URL 规范化"""
import asyncio
import hashlib
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Optional
from urllib.parse import quote, urlencode, urljoin, urlparse

import feedparser
import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func

from models import SessionLocal, Source, Article, ScrapeLog

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════
# 反爬配置
# ═══════════════════════════════════════════════════════

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
]

# 搜狗微信专用 cookie jar（全局共享）
_sogou_cookie_jar = None
_sogou_cookie_time = 0
SOGOU_COOKIE_TTL = 600  # 10 分钟


def random_ua() -> str:
    return random.choice(USER_AGENTS)


async def ensure_sogou_cookie(client: httpx.AsyncClient) -> None:
    """确保搜狗微信有有效的 SUV cookie"""
    global _sogou_cookie_jar, _sogou_cookie_time
    now = time.time()
    if _sogou_cookie_jar and (now - _sogou_cookie_time) < SOGOU_COOKIE_TTL:
        # 复用已有 cookie
        for name, value in _sogou_cookie_jar.items():
            client.cookies.set(name, value, domain="weixin.sogou.com")
        return

    # 首次访问搜狗首页获取 cookie
    try:
        resp = await client.get(
            "https://weixin.sogou.com/",
            headers={"User-Agent": random_ua(), "Accept": "text/html,application/xhtml+xml,*/*",
                     "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
            timeout=15.0,
        )
        if resp.status_code == 200:
            cookies = dict(resp.cookies)
            if "SUV" in cookies:
                _sogou_cookie_jar = cookies
                _sogou_cookie_time = now
                logger.info(f"✓ 获取搜狗 SUV cookie: {cookies['SUV'][:20]}...")
            else:
                # 即使没 SUV，也保存其他 cookie
                _sogou_cookie_jar = cookies
                _sogou_cookie_time = now
                logger.warning("搜狗未返回 SUV cookie，可能触发验证码")
    except Exception as e:
        logger.warning(f"获取搜狗 cookie 失败: {e}")


# ═══════════════════════════════════════════════════════
# 关键词 + 分类权重 (保持不变)
# ═══════════════════════════════════════════════════════

AI_CORE_PATTERN = re.compile(
    r'\bai\b|\bllm\b|\bartificial intelligence\b|\bmachine learning\b|'
    r'\bdeep learning\b|\bneural\b|\btransformer\b', re.IGNORECASE
)

ENTITY_PATTERNS = {
    "GPT": re.compile(r'\bGPT-?[45o]?\b|ChatGPT|GPT\s?4o', re.IGNORECASE),
    "Claude": re.compile(r'\bClaude\b|Anthropic', re.IGNORECASE),
    "Gemini": re.compile(r'\bGemini\b', re.IGNORECASE),
    "DeepSeek": re.compile(r'\bDeepSeek\b|Deep.?Seek', re.IGNORECASE),
    "Llama": re.compile(r'\bLlama\b|LLaMA', re.IGNORECASE),
    "Qwen": re.compile(r'\bQwen\b', re.IGNORECASE),
    "Mistral": re.compile(r'\bMistral\b', re.IGNORECASE),
    "OpenAI": re.compile(r'\bOpenAI\b', re.IGNORECASE),
    "Meta": re.compile(r'\bMeta\s?AI\b', re.IGNORECASE),
    "Google": re.compile(r'\bGoogle\b|\bAlphabet\b', re.IGNORECASE),
    "Microsoft": re.compile(r'\bMicrosoft\b|\bMSFT\b', re.IGNORECASE),
    "Agent": re.compile(r'\b[Aa]gent\b|agentic|multi.?agent|Agent.?AI', re.IGNORECASE),
    "论文": re.compile(r'paper|benchmark|survey|arxiv|SOTA|state.of.the.art|论文|基准', re.IGNORECASE),
    "开源": re.compile(r'open.?source|release|开源|weights|checkpoint|hugging\s?face', re.IGNORECASE),
    "融资": re.compile(r'funding|startup|acquisition|IPO|融资|收购|上市|估值', re.IGNORECASE),
    "Hardware": re.compile(r'\bGPU\b|\bNPU\b|\bTPU\b|NVIDIA|AMD|Intel|Radeon|GeForce|RTX|'
                           r'Blackwell|Hopper|CUDA|显卡|芯片|算力|显存|处理器', re.IGNORECASE),
}

KEYWORDS_WEIGHT = {
    "llm": (0.3, "LLM"), "large language model": (0.3, "LLM"),
    "gpt": (0.3, "LLM"), "claude": (0.25, "LLM"), "gemini": (0.25, "LLM"),
    "transformer": (0.2, "LLM"), "chatgpt": (0.3, "LLM"), "llama": (0.2, "LLM"),
    "mistral": (0.2, "LLM"), "qwen": (0.2, "LLM"), "deepseek": (0.25, "LLM"),
    "openai": (0.25, "LLM"),
    "agent": (0.3, "Agent"), "agentic": (0.3, "Agent"),
    "multi-agent": (0.35, "Agent"), "tool use": (0.25, "Agent"),
    "function calling": (0.25, "Agent"), "agent framework": (0.35, "Agent"),
    "open source": (0.2, "开源动态"), "open-source": (0.2, "开源动态"),
    "release": (0.15, "开源动态"), "github": (0.15, "开源动态"),
    "weights": (0.15, "开源动态"), "hugging face": (0.2, "开源动态"),
    "funding": (0.1, "行业新闻"), "startup": (0.1, "行业新闻"),
    "acquisition": (0.1, "行业新闻"), "regulation": (0.1, "行业新闻"),
    "launch": (0.1, "行业新闻"),
    "paper": (0.15, "深度文章"), "research": (0.15, "深度文章"),
    "benchmark": (0.2, "深度文章"), "survey": (0.2, "深度文章"), "arxiv": (0.2, "深度文章"),
    "大模型": (0.3, "LLM"), "人工智能": (0.15, "LLM"), "深度学习": (0.2, "LLM"),
    "智能体": (0.3, "Agent"), "模型开源": (0.25, "开源动态"),
    "融资": (0.15, "行业新闻"), "发布": (0.1, "行业新闻"),
    "论文": (0.2, "深度文章"), "基准测试": (0.2, "深度文章"),
    "tool": (0.15, "AI工具"), "product": (0.15, "AI工具"),
    "app": (0.1, "AI工具"), "ranking": (0.15, "榜单"), "leaderboard": (0.15, "榜单"),
    "arena": (0.15, "榜单"),
    # ── AI 硬件 ──
    "gpu": (0.3, "AI硬件"), "nvidia": (0.25, "AI硬件"), "rtx": (0.3, "AI硬件"),
    "amd": (0.2, "AI硬件"), "intel": (0.15, "AI硬件"),
    "graphics card": (0.3, "AI硬件"), "ai chip": (0.35, "AI硬件"),
    "npu": (0.35, "AI硬件"), "tpu": (0.3, "AI硬件"),
    "cuda": (0.2, "AI硬件"), "edge computing": (0.2, "AI硬件"),
    "ai pc": (0.25, "AI硬件"), "ai processor": (0.3, "AI硬件"),
    "hopper": (0.25, "AI硬件"), "blackwell": (0.35, "AI硬件"),
    "neural processor": (0.25, "AI硬件"), "inference chip": (0.3, "AI硬件"),
    "显卡": (0.3, "AI硬件"), "芯片": (0.25, "AI硬件"), "算力": (0.2, "AI硬件"),
    "处理器": (0.15, "AI硬件"), "显存": (0.2, "AI硬件"),
    "h100": (0.25, "AI硬件"), "b200": (0.25, "AI硬件"), "a100": (0.2, "AI硬件"),
    "radeon": (0.25, "AI硬件"), "ryzen": (0.2, "AI硬件"),
    "geforce": (0.2, "AI硬件"), "数据中心": (0.15, "行业新闻"),
}


def compute_relevance(title: str, summary: str = "") -> tuple[float, Optional[str]]:
    text = f"{title} {summary}".lower()
    score = 0.0
    category_scores = {}
    for keyword, (weight, category) in KEYWORDS_WEIGHT.items():
        if keyword in text:
            score += weight
            category_scores[category] = category_scores.get(category, 0) + weight
    if AI_CORE_PATTERN.search(text):
        score += 0.15
    score = min(score, 1.0)
    inferred = max(category_scores, key=category_scores.get) if category_scores else None
    return score, inferred


def extract_tags(title: str, summary: str = "") -> list[str]:
    text = f"{title} {summary}"
    tags = []
    for tag_name, pattern in ENTITY_PATTERNS.items():
        if pattern.search(text):
            tags.append(tag_name)
    return tags


def cross_source_dedup(title: str, session, language: str = None) -> Optional[Article]:
    """查重：按语言 + 3 天窗口预过滤，LIMIT 100 避免全表扫描"""
    if not title:
        return None
    normalized = title.lower().strip()[:100]

    # 缩小范围：同语言 + 近 3 天（重复通常发生在 48h 内）
    query = session.query(Article).filter(
        Article.fetched_at >= datetime.utcnow() - timedelta(days=3)
    )
    if language:
        query = query.filter(Article.language == language)

    candidates = query.limit(100).all()

    for article in candidates:
        ratio = SequenceMatcher(
            None, normalized,
            (article.title or "").lower().strip()[:100]
        ).ratio()
        if ratio > 0.72:
            return article
    return None


# ═══════════════════════════════════════════════════════
# URL 规范化 — 解析跳转链，拒绝中间页/代理 URL
# ═══════════════════════════════════════════════════════

# 已知的跳转/短链接域名 — 这些域名的链接必须跟随重定向
REDIRECT_DOMAINS = {
    "weixin.sogou.com", "mp.weixin.qq.com", "sogou.com",
    "t.cn", "url.cn", "dwz.cn", "suo.im", "short.url",
    "rsshub.app", "link.zhihu.com",
}

# 非文章域名 — 即使爬到了也拒绝存储
REJECT_DOMAINS = {
    "localhost", "127.0.0.1", "0.0.0.0",
    "example.com", "test.com",
}

# 已知的 IP 跳转服务器 — 必须 resolve
REDIRECT_IP_PREFIXES = ("43.138.", "43.139.",)  # Tencent Cloud proxy IPs


def is_redirect_url(url: str) -> bool:
    """判断是否为需要跟随跳转的 URL"""
    if not url:
        return True
    parsed = urlparse(url)
    host = (parsed.hostname or "")

    # IP 地址开头是跳转
    for prefix in REDIRECT_IP_PREFIXES:
        if host.startswith(prefix):
            return True

    # 纯 IP 地址（非标准文章站点）
    if re.match(r'^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$', host):
        return True

    # 路径包含 /link 通常是跳转
    if '/link' in (parsed.path or '') or '/redirect' in (parsed.path or '') or '/jump' in (parsed.path or ''):
        return True

    # 已知跳转域名
    for d in REDIRECT_DOMAINS:
        if d in host:
            return True

    return False


def should_reject_url(url: str) -> bool:
    """是否应该拒绝存储这个 URL"""
    if not url:
        return True
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()

    for d in REJECT_DOMAINS:
        if d in host:
            return True

    # 必须是 http/https
    if parsed.scheme not in ("http", "https"):
        return True

    return False


def normalize_url(url: str) -> str:
    """基础 URL 规范化：去 query 参数（保留必要的），确保 https"""
    if not url:
        return url
    parsed = urlparse(url)
    # 微信文章 URL: 去掉 chksm、scene、token 等追踪参数
    if 'mp.weixin.qq.com' in (parsed.hostname or ''):
        # 保留 __biz, mid, idx, sn（必要参数）
        keep_params = ['__biz', 'mid', 'idx', 'sn']
        new_query = '&'.join(
            f'{k}={v}' for k, v in [p.split('=', 1) for p in (parsed.query or '').split('&') if '=' in p]
            if k in keep_params
        )
        return f"https://{parsed.hostname}{parsed.path}" + (f"?{new_query}" if new_query else "")
    return url


# ═══════════════════════════════════════════════════════
# HTML / Feed utils
# ═══════════════════════════════════════════════════════

def clean_html(raw: str) -> str:
    if not raw:
        return ""
    soup = BeautifulSoup(raw, "html.parser")
    return soup.get_text(separator=" ", strip=True)[:600]


def extract_summary(entry, max_len: int = 350) -> str:
    raw = getattr(entry, 'summary', '') or getattr(entry, 'description', '')
    summary = clean_html(raw) if raw else ""
    if summary and len(summary) > max_len:
        summary = summary[:max_len].rsplit(" ", 1)[0] + "..."
    return summary or "(暂无摘要)"


def parse_date(entry) -> Optional[datetime]:
    for field in ["published_parsed", "updated_parsed"]:
        val = getattr(entry, field, None)
        if val:
            try:
                return datetime(*val[:6], tzinfo=timezone.utc)
            except Exception:
                pass
    for field in ["published", "updated"]:
        val = getattr(entry, field, None)
        if val:
            try:
                return datetime.fromisoformat(str(val).replace("Z", "+00:00"))
            except Exception:
                pass
    return None


# ═══════════════════════════════════════════════════════
# Fetch 方法
# ═══════════════════════════════════════════════════════

async def fetch_rss(client: httpx.AsyncClient, source: Source) -> tuple[list[dict], str, Optional[str]]:
    """标准 RSS/Atom Feed"""
    entries = []
    url = source.feed_url or source.url
    try:
        resp = await client.get(url, follow_redirects=True, timeout=30.0)
        if resp.status_code == 200:
            feed = feedparser.parse(resp.text)
            for e in feed.entries[:80]:
                link = getattr(e, 'link', '').strip()
                entries.append({
                    "title": getattr(e, 'title', '').strip(),
                    "url": link,
                    "summary": extract_summary(e),
                    "published_at": parse_date(e),
                    "author": getattr(e, 'author', '') or '',
                })
            return entries, "success", None
        return [], "error", f"HTTP {resp.status_code}"
    except Exception as e:
        return [], "error", str(e)[:500]


async def fetch_arxiv(client: httpx.AsyncClient, source: Source) -> tuple[list[dict], str, Optional[str]]:
    """ArXiv API (cs.AI / cs.CL / cs.LG 今日新论文)"""
    entries = []
    categories = ["cs.AI", "cs.CL", "cs.LG"]
    for cat in categories:
        try:
            api_url = f"http://export.arxiv.org/api/query?search_query=cat:{cat}&sortBy=submittedDate&sortOrder=descending&max_results=30"
            resp = await client.get(api_url, timeout=30.0)
            if resp.status_code == 200:
                feed = feedparser.parse(resp.text)
                for e in feed.entries[:30]:
                    entries.append({
                        "title": getattr(e, 'title', '').replace('\n', ' ').strip(),
                        "url": getattr(e, 'link', '').strip(),
                        "summary": extract_summary(e, 400),
                        "published_at": parse_date(e),
                        "author": getattr(e, 'author', '') or '',
                    })
        except Exception as e:
            logger.warning(f"ArXiv {cat} fetch error: {e}")
    return entries, "success", None


async def fetch_github_trending(client: httpx.AsyncClient, source: Source) -> tuple[list[dict], str, Optional[str]]:
    """GitHub Trending AI 项目 — 使用 trending page + 多选择器"""
    entries = []
    seen = set()
    try:
        url = "https://github.com/trending?since=daily&spoken_language_code=zh"
        resp = await client.get(url, timeout=30.0,
            headers={"Accept": "text/html", "User-Agent": random_ua()})
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            # GitHub trending repos
            repos = soup.select('article.Box-row')[:15]
            for repo in repos:
                try:
                    h2 = repo.select_one('h2')
                    if not h2:
                        continue
                    a_tag = h2.select_one('a')
                    if not a_tag:
                        continue
                    href = a_tag.get('href', '').strip()
                    name = href.strip('/')
                    if not name or name in seen:
                        continue
                    seen.add(name)

                    desc_el = repo.select_one('p')
                    desc = desc_el.get_text(strip=True)[:400] if desc_el else ''

                    lang_el = repo.select_one('[itemprop="programmingLanguage"]')
                    lang = lang_el.get_text(strip=True) if lang_el else ''

                    entries.append({
                        "title": f"[GitHub] {name}",
                        "url": f"https://github.com/{name}",
                        "summary": (desc or f"GitHub Trending 项目: {name}") + (f" ({lang})" if lang else ""),
                        "published_at": datetime.now(timezone.utc),
                        "author": "",
                    })
                except Exception:
                    continue
        # Fallback: AI topic pages
        for topic in ["artificial-intelligence", "llm"]:
            try:
                topic_url = f"https://github.com/topics/{topic}"
                resp2 = await client.get(topic_url, timeout=20.0,
                    headers={"Accept": "text/html", "User-Agent": random_ua()})
                if resp2.status_code == 200:
                    soup2 = BeautifulSoup(resp2.text, "html.parser")
                    for a in soup2.select('a[data-testid="list-view-item-title"]')[:8]:
                        href = a.get('href', '').strip('/')
                        if href and href not in seen:
                            seen.add(href)
                            entries.append({
                                "title": f"[GitHub] {href}",
                                "url": f"https://github.com/{href}",
                                "summary": f"AI 开源项目: {href}",
                                "published_at": datetime.now(timezone.utc),
                                "author": "",
                            })
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"GitHub Trending: {e}")
    return entries, "success", None


async def fetch_sogou_wechat(client: httpx.AsyncClient, source: Source) -> tuple[list[dict], str, Optional[str]]:
    """搜狗微信搜索 — 完整 cookie 流程 + 正确的重定向解析"""
    entries = []
    seen_urls = set()

    keywords = (source.meta_info.get("keywords", ["大模型", "AI Agent", "LLM", "人工智能"])
                if source.meta_info else ["大模型", "AI Agent", "LLM", "人工智能"])

    # 第一步：获取搜狗 cookie（SUV）
    await ensure_sogou_cookie(client)

    for kw in keywords[:4]:  # 限制关键词数量，减少被封风险
        try:
            search_url = f"https://weixin.sogou.com/weixin?type=2&query={quote(kw)}"
            headers = {
                "User-Agent": random_ua(),
                "Referer": "https://weixin.sogou.com/",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Accept-Encoding": "gzip, deflate, br",
                "Cache-Control": "no-cache",
            }
            resp = await client.get(search_url, timeout=20.0, headers=headers)

            if resp.status_code == 200:
                # 检查是否触发了验证码
                if "请输入验证码" in resp.text or "antispider" in resp.text.lower():
                    logger.warning(f"搜狗微信触发反爬 [{kw}]，等待后重试...")
                    await asyncio.sleep(random.uniform(5, 10))
                    continue

                soup = BeautifulSoup(resp.text, "html.parser")

                # 搜狗微信搜索结果项 — 多种可能的 HTML 结构
                items = (
                    soup.select('ul.news-list li') or
                    soup.select('li.news-list2') or
                    soup.select('.news-list li') or
                    soup.select('ul.news-list2 li') or
                    soup.select('li:has(.txt-box)') or
                    soup.select('li:has(h3 a)')
                )

                for item in items:
                    try:
                        # 找标题和链接
                        title_el = (
                            item.select_one('h3 a') or
                            item.select_one('.txt-box h3 a') or
                            item.select_one('a[href*="/link"]') or
                            item.select_one('h3')
                        )
                        if not title_el:
                            continue

                        title = title_el.get_text(strip=True)
                        raw_url = title_el.get('href', '')

                        # 有些情况下链接在父级
                        if not raw_url or '/link' not in raw_url:
                            parent_a = item.select_one('a[href*="/link"]')
                            if parent_a:
                                raw_url = parent_a.get('href', '')

                        if not raw_url or not title:
                            continue

                        # 描述
                        desc_el = (
                            item.select_one('.txt-info') or
                            item.select_one('.s-p') or
                            item.select_one('p.info') or
                            item.select_one('p')
                        )
                        desc = desc_el.get_text(strip=True)[:400] if desc_el else ''

                        # 解析最终 URL — 关键步骤
                        final_url = raw_url

                        # 搜狗链接格式：/link?url=... 或 https://weixin.sogou.com/link?url=...
                        if '/link' in raw_url or 'sogou.com/link' in raw_url:
                            try:
                                # 构造完整 URL
                                if raw_url.startswith('/'):
                                    full_url = f"https://weixin.sogou.com{raw_url}"
                                elif raw_url.startswith('http'):
                                    full_url = raw_url
                                else:
                                    full_url = f"https://weixin.sogou.com/{raw_url}"

                                # 跟随搜狗重定向到真实微信 URL
                                redir = await client.get(
                                    full_url,
                                    follow_redirects=True,  # ← 改为 True，自动跟随所有跳转
                                    timeout=15.0,
                                    headers={
                                        "User-Agent": random_ua(),
                                        "Referer": search_url,
                                        "Accept-Language": "zh-CN,zh;q=0.9",
                                    }
                                )
                                final = str(redir.url)

                                # 验证最终 URL 是微信文章
                                if 'mp.weixin.qq.com' in final:
                                    final_url = normalize_url(final)
                                elif '/link' in final or is_redirect_url(final):
                                    # 还在跳转链中，取 Location header
                                    location = redir.headers.get('Location', '')
                                    if 'mp.weixin.qq.com' in location:
                                        final_url = normalize_url(location)
                                    else:
                                        # 最后一搏：从响应内容中提取
                                        from bs4 import BeautifulSoup as BS
                                        s = BS(redir.text, 'html.parser')
                                        js_redirect = s.select_one('script')
                                        if js_redirect and 'mp.weixin.qq.com' in (js_redirect.string or ''):
                                            import re as _re
                                            m = _re.search(r'(https?://mp\.weixin\.qq\.com[^\'"]+)', js_redirect.string)
                                            if m:
                                                final_url = normalize_url(m.group(1))
                                        if final_url == raw_url or '/link' in str(final_url):
                                            logger.debug(f"无法解析搜狗跳转: {raw_url[:80]}")
                                            continue  # 跳过无法解析的
                                else:
                                    # 得到的是其他 URL，也接受
                                    final_url = normalize_url(final)
                            except Exception as e:
                                logger.debug(f"搜狗跳转解析失败 [{raw_url[:60]}]: {e}")
                                continue

                        # 最终验证
                        if should_reject_url(final_url):
                            continue
                        if final_url in seen_urls:
                            continue
                        seen_urls.add(final_url)

                        entries.append({
                            "title": title,
                            "url": final_url,
                            "summary": desc if desc else f"微信公众号文章: {title}",
                            "published_at": datetime.now(timezone.utc),
                            "author": "",
                        })
                    except Exception as e:
                        logger.debug(f"解析搜狗条目失败: {e}")
                        continue

            elif resp.status_code in (403, 429):
                logger.warning(f"搜狗微信返回 {resp.status_code} [{kw}]，可能被限流")
                await asyncio.sleep(random.uniform(3, 8))
                continue

            # 关键词之间加延迟，避免被 ban
            await asyncio.sleep(random.uniform(1.5, 3.0))

        except Exception as e:
            logger.warning(f"Sogou WeChat [{kw}]: {e}")

    logger.info(f"[微信搜索] 获取到 {len(entries)} 篇有效文章")
    return entries, "success", None


async def fetch_generic_html(client: httpx.AsyncClient, source: Source) -> tuple[list[dict], str, Optional[str]]:
    """通用 HTML 页面解析 — 支持中文科技网站"""
    entries = []
    url = source.feed_url or source.url
    seen = set()
    try:
        resp = await client.get(url, follow_redirects=True, timeout=30.0,
            headers={
                "User-Agent": random_ua(),
                "Accept": "text/html,application/xhtml+xml,*/*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            })
        if resp.status_code != 200:
            return [], "error", f"HTTP {resp.status_code}"

        soup = BeautifulSoup(resp.text, "html.parser")

        # 1. 尝试找 h2/h3 标签中的链接（最常见的中文文章列表模式）
        for heading in soup.select('h2 a, h3 a, h4 a'):
            href = heading.get('href', '')
            text = heading.get_text(strip=True)
            if text and len(text) >= 10 and href and not href.startswith('#'):
                full_url = urljoin(str(resp.url), href)
                if full_url in seen:
                    continue
                seen.add(full_url)

                # 找父级中的描述
                desc = ''
                parent = heading.find_parent(['article', 'div', 'li', 'section', 'a'])
                if parent:
                    desc_el = (
                        parent.select_one('p') or
                        parent.select_one('[class*="desc"]') or
                        parent.select_one('[class*="summary"]') or
                        parent.select_one('[class*="intro"]')
                    )
                    if desc_el:
                        desc = desc_el.get_text(strip=True)[:300]

                entries.append({
                    "title": text[:500],
                    "url": full_url,
                    "summary": desc or f"来自 {source.name}: {text[:200]}",
                    "published_at": datetime.now(timezone.utc),
                    "author": "",
                })

        # 2. 如果没找到 h2/h3 链接，尝试 article/li 模式
        if not entries:
            for container in soup.select('article, li, .item, .post, .news-item, [class*="article"], [class*="post-item"]'):
                try:
                    a_tag = container.select_one('a[href]')
                    if not a_tag:
                        continue
                    href = a_tag.get('href', '')
                    text = a_tag.get_text(strip=True)
                    if not text or len(text) < 8 or href.startswith('#') or href.startswith('javascript:'):
                        continue
                    full_url = urljoin(str(resp.url), href)
                    if full_url in seen:
                        continue
                    seen.add(full_url)

                    desc = container.get_text(strip=True).replace(text, '')[:300] if container else ''

                    entries.append({
                        "title": text[:500],
                        "url": full_url,
                        "summary": desc or f"来自 {source.name}: {text[:200]}",
                        "published_at": datetime.now(timezone.utc),
                        "author": "",
                    })
                except Exception:
                    continue

        # 3. Fallback: 找所有 >= 15 字符的链接
        if not entries:
            for a in soup.select('a[href]'):
                href = a.get('href', '')
                text = a.get_text(strip=True)
                if text and len(text) >= 15 and not href.startswith('#') and not href.startswith('javascript:'):
                    full_url = urljoin(str(resp.url), href)
                    parsed = urlparse(full_url)
                    if any(s in (parsed.path or '') for s in ['/tag/', '/category/', '/author/', '/search', '/login', '/about']):
                        continue
                    if full_url in seen:
                        continue
                    seen.add(full_url)
                    entries.append({
                        "title": text[:500],
                        "url": full_url,
                        "summary": f"来自 {source.name}",
                        "published_at": datetime.now(timezone.utc),
                        "author": "",
                    })

        return entries[:30], "success", None  # 限制 30 条
    except Exception as e:
        return [], "error", str(e)[:500]


async def fetch_producthunt(client: httpx.AsyncClient, source: Source) -> tuple[list[dict], str, Optional[str]]:
    """ProductHunt AI 产品 — 多种抓取策略"""
    entries = []
    seen = set()
    try:
        # 策略 1: 使用 og:image/title 等方式抓首页
        for topic in ["ai", "developer-tools"]:
            try:
                url = f"https://www.producthunt.com/topics/{topic}"
                resp = await client.get(url, timeout=30.0,
                    headers={"User-Agent": random_ua(), "Accept": "text/html",
                             "Accept-Language": "en-US,en;q=0.9"})
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    # 多套选择器
                    items = (
                        soup.select('a[href^="/posts/"]') or
                        soup.select('[data-test="post-item"]') or
                        soup.select('div:has(> a[href^="/posts/"])')
                    )
                    for item in items[:20]:
                        try:
                            a_tag = item if item.name == 'a' else item.select_one('a[href^="/posts/"]')
                            if not a_tag:
                                continue
                            href = a_tag.get('href', '')
                            if not href.startswith('/posts/'):
                                continue
                            if href in seen:
                                continue
                            seen.add(href)

                            title_text = ''
                            title_el = item.select_one('h3, strong, [class*="title"], [class*="name"]')
                            if title_el:
                                title_text = title_el.get_text(strip=True)
                            if not title_text:
                                title_text = href.split('/')[-1].replace('-', ' ')

                            desc = ''
                            desc_el = item.select_one('p, [class*="tagline"], [class*="description"]')
                            if desc_el:
                                desc = desc_el.get_text(strip=True)[:300]

                            entries.append({
                                "title": f"[ProductHunt] {title_text[:300]}",
                                "url": f"https://www.producthunt.com{href}",
                                "summary": desc or f"ProductHunt AI 产品: {title_text[:200]}",
                                "published_at": datetime.now(timezone.utc),
                                "author": "",
                            })
                        except Exception:
                            continue
            except Exception as e:
                logger.debug(f"ProductHunt {topic}: {e}")

        if not entries:
            # 策略 2: 直接抓首页
            resp = await client.get("https://www.producthunt.com/", timeout=30.0,
                headers={"User-Agent": random_ua(), "Accept": "text/html"})
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.text, "html.parser")
                for a in soup.select('a[href^="/posts/"]')[:15]:
                    href = a.get('href', '')
                    if href in seen:
                        continue
                    seen.add(href)
                    text = a.get_text(strip=True)
                    if text and len(text) > 5:
                        entries.append({
                            "title": f"[ProductHunt] {text[:300]}",
                            "url": f"https://www.producthunt.com{href}",
                            "summary": f"ProductHunt 产品: {text[:200]}",
                            "published_at": datetime.now(timezone.utc),
                            "author": "",
                        })
    except Exception as e:
        logger.warning(f"ProductHunt: {e}")
    return entries, "success", None


async def fetch_huggingface_daily(client: httpx.AsyncClient, source: Source) -> tuple[list[dict], str, Optional[str]]:
    """HuggingFace Daily Papers — 使用 huggingface daily papers api"""
    entries = []
    seen = set()
    try:
        # HF Daily Papers API
        api_url = "https://huggingface.co/api/daily_papers"
        resp = await client.get(api_url, timeout=30.0,
            headers={"User-Agent": random_ua(), "Accept": "application/json"})
        if resp.status_code == 200:
            papers = resp.json()
            for p in papers[:20]:
                try:
                    pid = p.get('paper', {}).get('id', '')
                    title = p.get('paper', {}).get('title', '') or p.get('title', '')
                    if not title or pid in seen:
                        continue
                    seen.add(pid)
                    paper_url = f"https://huggingface.co/papers/{pid}"
                    entries.append({
                        "title": title[:500],
                        "url": paper_url,
                        "summary": (p.get('paper', {}).get('summary', '') or '')[:400],
                        "published_at": datetime.now(timezone.utc),
                        "author": "",
                    })
                except Exception:
                    continue
        else:
            # Fallback: scrape the papers page
            resp2 = await client.get("https://huggingface.co/papers", timeout=30.0,
                headers={"User-Agent": random_ua(), "Accept": "text/html"})
            if resp2.status_code == 200:
                soup = BeautifulSoup(resp2.text, "html.parser")
                for a in soup.select('a[href*="/papers/"]')[:20]:
                    href = a.get('href', '')
                    if '/papers/' not in href or href in seen:
                        continue
                    seen.add(href)
                    title = a.get_text(strip=True)[:500]
                    if title and len(title) > 10:
                        full_url = f"https://huggingface.co{href}" if href.startswith('/') else href
                        entries.append({
                            "title": title,
                            "url": full_url,
                            "summary": "",
                            "published_at": datetime.now(timezone.utc),
                            "author": "",
                        })
    except Exception as e:
        logger.warning(f"HF Papers: {e}")
    return entries, "success", None


async def fetch_reddit_rss(client: httpx.AsyncClient, source: Source) -> tuple[list[dict], str, Optional[str]]:
    """Reddit 子版块 (RSS Feed — 更稳定)"""
    entries = []
    subreddits = (source.meta_info.get("subreddits", ["MachineLearning"])
                  if source.meta_info else ["MachineLearning"])
    for sub in subreddits:
        try:
            url = f"https://www.reddit.com/r/{sub}/.rss?limit=25"
            resp = await client.get(url, timeout=30.0,
                headers={"User-Agent": f"AI-News-Hub/3.0", "Accept": "application/rss+xml, application/xml"})
            if resp.status_code == 200:
                feed = feedparser.parse(resp.text)
                for e in feed.entries[:25]:
                    link = getattr(e, 'link', '').strip()
                    entries.append({
                        "title": getattr(e, 'title', '').strip(),
                        "url": link,
                        "summary": extract_summary(e, 400),
                        "published_at": parse_date(e),
                        "author": getattr(e, 'author', '') or '',
                    })
            else:
                logger.warning(f"Reddit r/{sub} RSS: HTTP {resp.status_code}")
        except Exception as e:
            logger.warning(f"Reddit r/{sub} RSS: {e}")
    return entries, "success", None


# ═══════════════════════════════════════════════════════
# Fetch dispatcher
# ═══════════════════════════════════════════════════════

FETCH_DISPATCH = {
    "rss": fetch_rss,
    "arxiv": fetch_arxiv,
    "github_trending": fetch_github_trending,
    "sogou_wechat": fetch_sogou_wechat,
    "producthunt": fetch_producthunt,
    "huggingface_daily": fetch_huggingface_daily,
    "reddit_rss": fetch_reddit_rss,
    "generic_html": fetch_generic_html,
}


# ═══════════════════════════════════════════════════════
# 主抓取流程
# ═══════════════════════════════════════════════════════

async def scrape_source(source: Source, client: httpx.AsyncClient, retries: int = 3) -> dict:
    """抓取单个数据源（带重试 + 反爬延迟），复用传入的共享 client"""
    stats = {"source": source.name, "found": 0, "new": 0, "status": "success", "retries": 0}

    fetcher = FETCH_DISPATCH.get(source.type or "rss", fetch_rss)
    source_id = source.id

    # 随机初始延迟，避免同时发起所有请求
    await asyncio.sleep(random.uniform(0.1, 1.5))

    for attempt in range(retries):
        try:
            entries, status, error_msg = await fetcher(client, source)

            if status != "success":
                if attempt < retries - 1:
                    stats["retries"] += 1
                    wait = 5 * (attempt + 1) + random.uniform(0, 3)
                    logger.info(f"[{source.name}] 重试 {attempt + 1}/{retries}，等待 {wait:.0f}s...")
                    await asyncio.sleep(wait)
                    continue

                # 记录错误日志
                session = SessionLocal()
                try:
                    log = ScrapeLog(source_id=source_id, status="error",
                                    items_found=0, items_new=0, error_message=error_msg)
                    session.add(log)
                    db_src = session.query(Source).filter(Source.id == source_id).first()
                    if db_src:
                        db_src.last_fetched = datetime.utcnow()
                    session.commit()
                finally:
                    session.close()
                stats["status"] = "error"
                return stats

            stats["found"] = len(entries)
            session = SessionLocal()
            try:
                for entry in entries:
                    try:
                        if not entry.get("url"):
                            continue

                        raw_url = entry["url"]

                        if should_reject_url(raw_url):
                            continue
                        if raw_url.startswith("/"):
                            continue

                        # URL 解析复用共享 client（不再创建新 client）
                        if is_redirect_url(raw_url):
                            if 'mp.weixin.qq.com' not in raw_url and '/link' in raw_url:
                                try:
                                    r = await client.get(raw_url, timeout=10.0)
                                    if 200 <= r.status_code < 400:
                                        final = str(r.url)
                                        if not should_reject_url(final) and not final.startswith("/"):
                                            entry["url"] = normalize_url(final)
                                        else:
                                            continue
                                    else:
                                        continue
                                except Exception:
                                    continue
                            elif '/link' in raw_url:
                                continue

                        final_url = entry["url"]
                        if not final_url.startswith("http"):
                            continue

                        existing_url = session.query(Article).filter(Article.url == final_url).first()
                        if existing_url:
                            continue

                        similar = cross_source_dedup(entry["title"], session, source.language)
                        if similar:
                            continue

                        relevance, inferred_cat = compute_relevance(entry["title"], entry.get("summary", ""))
                        if relevance < 0.08:
                            continue

                        tags = extract_tags(entry["title"], entry.get("summary", ""))
                        category = inferred_cat or source.category or "行业新闻"

                        article = Article(
                            title=entry["title"][:1000],
                            url=final_url,
                            summary=(entry.get("summary", "") or "")[:500],
                            content_snippet=(entry.get("summary", "") or "")[:600],
                            source_id=source_id,
                            category=category,
                            author=entry.get("author", ""),
                            published_at=entry.get("published_at") or datetime.utcnow(),
                            fetched_at=datetime.utcnow(),
                            relevance_score=round(relevance, 3),
                            language=source.language or "en",
                            tags=",".join(tags) if tags else None,
                            meta_info={"source_name": source.name},
                        )

                        # 批量 flush，只在冲突时 savepoint 回滚单条
                        try:
                            session.add(article)
                            session.flush()
                            stats["new"] += 1
                        except Exception:
                            session.rollback()
                            continue
                    except Exception:
                        continue

                log = ScrapeLog(source_id=source_id, status="success",
                                items_found=stats["found"], items_new=stats["new"])
                session.add(log)
                db_src = session.query(Source).filter(Source.id == source_id).first()
                if db_src:
                    db_src.last_fetched = datetime.utcnow()
                session.commit()
            except Exception as e:
                session.rollback()
                raise e
            finally:
                session.close()
            break  # success

        except Exception as e:
            if attempt < retries - 1:
                stats["retries"] += 1
                await asyncio.sleep(5 * (attempt + 1) + random.uniform(0, 3))
                continue
            stats["status"] = "error"
            logger.error(f"[{source.name}] 抓取失败: {e}")
            session = SessionLocal()
            try:
                log = ScrapeLog(source_id=source_id, status="error", items_found=0,
                                items_new=0, error_message=str(e)[:500])
                session.add(log)
                db_src = session.query(Source).filter(Source.id == source_id).first()
                if db_src:
                    db_src.last_fetched = datetime.utcnow()
                session.commit()
            finally:
                session.close()

    return stats


async def scrape_all_sources(force: bool = False) -> list[dict]:
    """并发抓取所有活跃源 — 共享一个 httpx client 复用连接池

    Args:
        force: True 时忽略 fetch_interval 强制全量抓取（手动触发）
    """
    session = SessionLocal()
    try:
        all_sources = session.query(Source).filter(Source.is_active == True).all()
    finally:
        session.close()

    if not all_sources:
        logger.warning("没有可用数据源")
        return []

    # 过滤：跳过未到抓取间隔的源
    now = datetime.utcnow()
    sources = []
    skipped = []
    for s in all_sources:
        if force or not s.last_fetched:
            sources.append(s)
        else:
            interval = s.fetch_interval or 120  # 分钟
            due_time = s.last_fetched + timedelta(minutes=interval)
            if now >= due_time:
                sources.append(s)
            else:
                skipped.append(s.name)

    if skipped:
        logger.info(f"跳过 {len(skipped)} 个未到抓取间隔的源: {', '.join(skipped[:5])}"
                    + (f" ...等" if len(skipped) > 5 else ""))

    if not sources:
        logger.info("没有需要抓取的源")
        return []

    logger.info(f"开始抓取 {len(sources)} 个数据源...")
    sem = asyncio.Semaphore(4)

    async with httpx.AsyncClient(
        timeout=30.0,
        follow_redirects=True,
        headers={
            "User-Agent": random_ua(),
            "Accept": "application/rss+xml, application/xml, text/xml, application/json, text/html, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
    ) as shared_client:
        async def limited(s):
            async with sem:
                return await scrape_source(s, shared_client)

        tasks = [limited(s) for s in sources]
        results = await asyncio.gather(*tasks, return_exceptions=True)

    clean = []
    for i, r in enumerate(results):
        if isinstance(r, Exception):
            clean.append({"source": sources[i].name if i < len(sources) else "?", "found": 0, "new": 0,
                          "status": "error", "error": str(r)})
        else:
            clean.append(r)

    total_new = sum(r["new"] for r in clean)
    total_found = sum(r["found"] for r in clean)
    logger.info(f"抓取完成: {len(sources)} 源, 发现 {total_found} 篇, 新增 {total_new} 篇")
    return clean


# ═══════════════════════════════════════════════════════
# 热点话题聚类
# ═══════════════════════════════════════════════════════

# 标题中的停用词（干扰聚类）
CLUSTER_STOP_WORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "could",
    "should", "may", "might", "can", "shall", "to", "of", "in", "for",
    "on", "with", "at", "by", "from", "as", "into", "through", "during",
    "before", "after", "above", "below", "between", "under", "again",
    "further", "then", "once", "here", "there", "when", "where", "why",
    "how", "all", "both", "each", "few", "more", "most", "other", "some",
    "such", "no", "nor", "not", "only", "own", "same", "so", "than",
    "too", "very", "just", "now", "its", "it", "this", "that", "these",
    "those", "and", "but", "or", "yet", "new", "use", "using", "used",
    "one", "two", "way", "also", "like", "make", "made", "ai",
}


def _extract_keywords(title: str) -> set[str]:
    """从标题提取关键词（长度>=3的非停用词）"""
    words = re.findall(r'[a-zA-Z0-9一-鿿㐀-䶿]{3,}', title.lower())
    return {w for w in words if w not in CLUSTER_STOP_WORDS}


def cluster_articles(articles: list, min_similarity: float = 0.58, min_cluster_size: int = 2) -> list[list]:
    """将文章按标题相似度聚合成话题簇。

    先按共享关键词预分组，再用 SequenceMatcher 确认相似度。
    只有 >= min_cluster_size 篇文章的簇才会被返回。

    Returns:
        list of clusters, each cluster is a list of article dicts,
        sorted by cluster size (descending)
    """
    if len(articles) < 2:
        return []

    n = len(articles)
    # 预计算关键词集合
    keywords = [_extract_keywords(a["title"]) for a in articles]

    # 邻接表 — 先通过共享关键词找候选对，再验证相似度
    adj = {i: set() for i in range(n)}
    for i in range(n):
        ki = keywords[i]
        if len(ki) < 2:
            continue
        t1 = articles[i]["title"].lower()[:80]
        for j in range(i + 1, n):
            kj = keywords[j]
            if len(kj) < 2:
                continue
            # 至少共享 2 个关键词才进入相似度验证
            if len(ki & kj) < 2:
                continue
            t2 = articles[j]["title"].lower()[:80]
            ratio = SequenceMatcher(None, t1, t2).ratio()
            if ratio >= min_similarity:
                adj[i].add(j)
                adj[j].add(i)

    # 连通分量 BFS
    visited = set()
    clusters = []
    for i in range(n):
        if i in visited:
            continue
        # BFS
        component = []
        queue = [i]
        visited.add(i)
        while queue:
            node = queue.pop(0)
            component.append(node)
            for neighbor in adj[node]:
                if neighbor not in visited:
                    visited.add(neighbor)
                    queue.append(neighbor)

        if len(component) >= min_cluster_size:
            clusters.append([articles[idx] for idx in component])

    # 簇内按时间排序，簇间按来源多样性+大小综合排序
    for c in clusters:
        c.sort(key=lambda a: a.get("published_at", ""), reverse=True)
    # 来源越多越热，来源数相同时按文章数
    clusters.sort(key=lambda c: (-len({a.get("source") for a in c if a.get("source")}), -len(c)))

    return clusters


def cleanup_old_articles(days: int = 30):
    session = SessionLocal()
    try:
        cutoff = datetime.utcnow() - timedelta(days=days)
        total = session.query(Article).count()
        if total > 5000:
            deleted = session.query(Article).filter(Article.fetched_at < cutoff).delete()
            session.commit()
            logger.info(f"清理 {deleted} 篇旧文章")
    finally:
        session.close()
