"""硬件价格追踪器 v2 — 中关村在线 (ZOL) + 太平洋电脑网 (PConline) 多源比价"""
import asyncio
import logging
import random
import re
from datetime import datetime, timedelta
from typing import Optional

from curl_cffi import requests as cffi_requests
from bs4 import BeautifulSoup

from models import SessionLocal, HardwareProduct, PriceRecord

logger = logging.getLogger(__name__)


# ─── ZOL 产品 → 分类页映射 ──────────────────────────────

ZOL_CATEGORY_URLS = {
    # GPU - NVIDIA
    "NVIDIA GeForce RTX 5090": "https://detail.zol.com.cn/vga/s11096/",
    "NVIDIA GeForce RTX 5080": "https://detail.zol.com.cn/vga/s11094/",
    "NVIDIA GeForce RTX 5070 Ti": "https://detail.zol.com.cn/vga/s11069/",
    "NVIDIA GeForce RTX 4090": "https://detail.zol.com.cn/vga/s10074/",
    "NVIDIA GeForce RTX 4070 Ti Super": "https://detail.zol.com.cn/vga/s11035/",
    # GPU - AMD
    "AMD Radeon RX 7900 XTX": "https://detail.zol.com.cn/vga/s10741/",
    "AMD Radeon RX 9070 XT": "https://detail.zol.com.cn/vga/s11098/",
    "AMD Radeon RX 9060 XT": "https://detail.zol.com.cn/vga/s11097/",
    # CPU - AMD
    "AMD Ryzen 9 9950X3D": "https://detail.zol.com.cn/cpu/s8259/",
    "AMD Ryzen 7 9800X3D": "https://detail.zol.com.cn/cpu/s7274/",
    "AMD Ryzen 7 7800X3D": "https://detail.zol.com.cn/cpu/s7274/",
    # CPU - Intel
    "Intel Core Ultra 9 285K": "https://detail.zol.com.cn/cpu/s11027/",
    "Intel Core i9-14900K": "https://detail.zol.com.cn/cpu/s7313/",
    "Intel Core i7-14700K": "https://detail.zol.com.cn/cpu/s1584/",
    # Memory
    "G.Skill Trident Z5 DDR5-6000 32GB": "https://detail.zol.com.cn/memory/",
    "Corsair Vengeance DDR5-6000 32GB": "https://detail.zol.com.cn/memory/",
    "Kingston Fury Beast DDR5-6000 32GB": "https://detail.zol.com.cn/memory/",
}


# ─── 关键词匹配（在 ZOL 页面中定位具体产品）─────────────

PRODUCT_KEYWORDS = {
    "NVIDIA GeForce RTX 5090": [r'RTX\s*5090\s*D?\s*(?!FE|公版)', r'RTX\s*5090\s*FE|RTX\s*5090\s*公版', r'RTX\s*5090'],
    "NVIDIA GeForce RTX 5080": [r'RTX\s*5080\s*(?!FE|公版)', r'RTX\s*5080'],
    "NVIDIA GeForce RTX 5070 Ti": [r'RTX\s*5070\s*Ti'],
    "NVIDIA GeForce RTX 4090": [r'RTX\s*4090\s*(?!D)', r'RTX\s*4090'],
    "NVIDIA GeForce RTX 4070 Ti Super": [r'RTX\s*4070\s*Ti\s*Super'],
    "AMD Radeon RX 7900 XTX": [r'RX\s*7900\s*XTX|7900\s*XTX'],
    "AMD Radeon RX 9070 XT": [r'RX\s*9070\s*XT|9070\s*XT'],
    "AMD Radeon RX 9060 XT": [r'RX\s*9060\s*XT|9060\s*XT'],
    "AMD Ryzen 9 9950X3D": [r'9950X3D'],
    "AMD Ryzen 7 9800X3D": [r'9800X3D'],
    "AMD Ryzen 7 7800X3D": [r'7800X3D'],
    "Intel Core Ultra 9 285K": [r'Ultra\s*9\s*285K?'],
    "Intel Core i9-14900K": [r'i9[-\s]14900K(?!F|S)', r'i9[-\s]14900K'],
    "Intel Core i7-14700K": [r'i7[-\s]14700K(?!F)', r'i7[-\s]14700K'],
}


# ─── ZOL 页面抓取 ──────────────────────────────────────

async def fetch_zol_prices(product_name: str, url: str) -> list[dict]:
    """抓取 ZOL 分类页中匹配产品的价格列表"""
    entries = []
    try:
        # 使用 curl_cffi 模拟 Chrome TLS 指纹绕过反爬
        r = cffi_requests.get(
            url,
            impersonate="chrome131",
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Referer": "https://detail.zol.com.cn/",
            },
            timeout=20,
        )

        if r.status_code != 200 or len(r.text) < 5000:
            logger.warning(f"  ZOL [{product_name}]: HTTP {r.status_code}, len={len(r.text)}")
            return entries

        soup = BeautifulSoup(r.text, "html.parser")

        # 获取关键词列表
        keywords = PRODUCT_KEYWORDS.get(product_name, [product_name])

        # 遍历所有 <li> 元素找价格
        for li in soup.select("li"):
            text = li.get_text()

            # 检查是否匹配目标产品
            matched = False
            for kw in keywords:
                if re.search(kw, text, re.IGNORECASE):
                    matched = True
                    break
            if not matched:
                continue

            # 提取参考价
            price_match = re.search(r'参考价[：:]\s*[¥￥](\d[\d,]*)', text)
            if not price_match:
                # 也尝试直接找 ¥ 价格
                price_match = re.search(r'[¥￥](\d[\d,]*\.?\d*)\s*万', text)
                if price_match:
                    price = float(price_match.group(1).replace(",", "")) * 10000
                else:
                    continue
            else:
                price = float(price_match.group(1).replace(",", ""))

            if price <= 0:
                continue

            # 提取产品名
            name_el = li.select_one("h3 a, h3")
            item_name = name_el.get_text(strip=True) if name_el else text.strip()[:60]

            # 提取链接
            link_el = li.select_one("a[href*='index']")
            item_url = link_el.get("href", "") if link_el else ""
            if item_url and not item_url.startswith("http"):
                item_url = "https://detail.zol.com.cn" + item_url

            entries.append({
                "name": item_name,
                "price": price,
                "url": item_url,
                "source_site": "中关村在线",
                "currency": "CNY",
            })

        logger.info(f"  ZOL [{product_name}]: {len(entries)} listings found")

    except Exception as e:
        logger.error(f"  ZOL [{product_name}] error: {e}")

    return entries


# ─── 价格合理性过滤 ─────────────────────────────────────

MIN_VALID_PRICES = {
    "gpu": 1500,    # 显卡至少 ¥1500（排除配件/支架）
    "cpu": 500,     # CPU 至少 ¥500
    "memory": 150,  # 内存至少 ¥150
    "motherboard": 300,
    "storage": 150,
    "psu": 150,
    "case": 80,
}


# ─── 获取 USD/CNY 汇率 ─────────────────────────────────

async def get_usd_cny_rate() -> float:
    """获取实时汇率"""
    try:
        import httpx
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                "https://api.exchangerate-api.com/v4/latest/USD",
                headers={"User-Agent": "AI-News-Hub/1.0"},
            )
            if r.status_code == 200:
                rate = r.json().get("rates", {}).get("CNY")
                if rate:
                    logger.info(f"USD/CNY 汇率: {rate}")
                    return rate
    except Exception:
        pass
    return 7.25  # fallback


# ─── 主更新流程 ─────────────────────────────────────────

async def _process_one_product(product, usd_cny_rate: float, sem: asyncio.Semaphore) -> dict:
    """处理单个产品的价格抓取（在 semaphore 内运行，可并行）"""
    async with sem:
        result = {"product": product.name, "source": "ZOL", "found": 0}

        zol_url = ZOL_CATEGORY_URLS.get(product.name)
        if not zol_url:
            logger.info(f"  [{product.name}]: 无 ZOL 映射，跳过")
            return result

        # 抓取 ZOL 价格
        entries = await fetch_zol_prices(product.name, zol_url)
        if not entries:
            return result

        # 价格合理性过滤
        min_valid = MIN_VALID_PRICES.get(product.product_type, 100)
        valid_entries = [e for e in entries if e["price"] >= min_valid]
        if not valid_entries:
            logger.info(f"  [{product.name}]: {len(entries)} 条结果全部低于 ¥{min_valid}，过滤")
            result["found"] = len(entries)
            result["filtered"] = True
            return result

        result["found"] = len(valid_entries)
        prices = [e["price"] for e in valid_entries]
        lowest_price = min(prices)

        ref_entries = [e for e in valid_entries
                      if any(kw in e["name"] for kw in ["公版", "FE", "Founders", "NVIDIA RTX", "NVIDIA GeForce RTX", "AMD Radeon RX", "AMD Ryzen", "Intel 酷睿"])]
        ref_price = min([e["price"] for e in ref_entries]) if ref_entries else lowest_price

        result["lowest"] = lowest_price
        result["ref"] = ref_price
        result["samples"] = [e["name"][:30] for e in valid_entries[:3]]
        result["valid_entries"] = valid_entries
        result["zol_url"] = zol_url
        return result


async def update_product_prices() -> dict:
    """主入口：并行遍历产品 → ZOL 抓取 → 更新数据库

    Returns:
        dict: {"checked": int, "updated": int, "errors": int, "details": [...]}
    """
    stats = {"checked": 0, "updated": 0, "errors": 0, "details": []}

    session = SessionLocal()
    try:
        products = session.query(HardwareProduct).filter(
            HardwareProduct.is_active == True
        ).all()

        if not products:
            logger.warning("数据库中没有活跃产品")
            return stats

        logger.info(f"=== 价格抓取开始：{len(products)} 个产品 (并行) ===")

        # 获取汇率（只获取一次）
        usd_cny_rate = await get_usd_cny_rate()

        # 并行抓取所有产品（最多 3 个并发，避免被 ZOL 限流）
        sem = asyncio.Semaphore(3)
        tasks = [_process_one_product(p, usd_cny_rate, sem) for p in products]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # 处理结果 + 写入数据库
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                stats["errors"] += 1
                stats["details"].append({"product": products[i].name, "error": str(result)[:200]})
                continue

            stats["details"].append(result)
            valid_entries = result.pop("valid_entries", None)
            zol_url = result.pop("zol_url", None)
            lowest_price = result.get("lowest")
            ref_price = result.get("ref")

            if not valid_entries or lowest_price is None:
                continue

            product = products[i]
            stats["checked"] += 1
            old_price_cny = product.price_cny

            # 更新产品价格
            product.price_cny = lowest_price
            product.current_price = round(lowest_price / usd_cny_rate, 2)
            product.price_usd = product.current_price
            product.currency = "USD"
            product.source_site = "中关村在线"
            product.last_updated = datetime.utcnow()

            if old_price_cny and old_price_cny > 0:
                change_pct = ((lowest_price - old_price_cny) / old_price_cny) * 100
                product.price_change_pct = round(change_pct, 2)
                if change_pct < -1:
                    product.price_trend = "down"
                elif change_pct > 1:
                    product.price_trend = "up"
                else:
                    product.price_trend = "stable"

            product.multi_source = {
                "中关村在线": {
                    "price": ref_price,
                    "currency": "CNY",
                    "url": zol_url,
                    "label": "参考价",
                    "updated": datetime.utcnow().isoformat(),
                },
                "市场最低": {
                    "price": lowest_price,
                    "currency": "CNY",
                    "url": zol_url,
                    "label": f"共{len(valid_entries)}款在售",
                    "updated": datetime.utcnow().isoformat(),
                },
            }

            record = PriceRecord(
                product_id=product.id,
                price=lowest_price,
                currency="CNY",
                recorded_at=datetime.utcnow(),
                source_site="中关村在线",
                source_url=zol_url,
            )
            session.add(record)
            stats["updated"] += 1

            logger.info(f"  [{product.name}]: 最低 ¥{lowest_price:,.0f}, "
                       f"参考 ¥{ref_price:,.0f}, "
                       f"约 ${product.price_usd:,.0f} "
                       f"({len(valid_entries)}款)")

        session.commit()

    except Exception as e:
        session.rollback()
        stats["errors"] += 1
        logger.error(f"update_product_prices error: {e}")
        stats["details"].append({"error": str(e)[:200]})
    finally:
        session.close()

    logger.info(f"价格更新完成: {stats['checked']} 检查, {stats['updated']} 更新, {stats['errors']} 错误")
    return stats


def cleanup_old_price_records(days: int = 365):
    """清理旧价格记录"""
    session = SessionLocal()
    try:
        cutoff = datetime.utcnow() - timedelta(days=days)
        deleted = session.query(PriceRecord).filter(PriceRecord.recorded_at < cutoff).delete()
        session.commit()
        logger.info(f"清理 {deleted} 条旧价格记录")
    finally:
        session.close()
