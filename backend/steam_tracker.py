"""Steam 公开数据聚合：商店详情、中国区价格、在线人数和评价。"""
import asyncio
import hashlib
import os
import re

import httpx
from cache_store import acquire_lock, available as cache_available, get_json, release_lock, set_json


# 覆盖常年热门、国产热门和近期高关注游戏；在线人数用于动态排序。
POPULAR_APP_IDS = [
    730, 570, 578080, 1172470, 2767030, 271590, 252490, 2358720,
    1245620, 2357570, 1091500, 1623730, 1174180, 1085660, 230410,
    359550, 381210, 413150, 1811260, 1938090, 1604030, 431960,
]

_lock = asyncio.Lock()


class SteamProfileError(Exception):
    """可安全返回给前端的 Steam 资料查询错误。"""


async def _steam_json(client: httpx.AsyncClient, url: str, params: dict, attempts: int = 4) -> dict:
    """Steam 偶尔会在大响应时断连；使用短退避重试瞬时网络错误。"""
    last_error = None
    for attempt in range(attempts):
        try:
            response = await client.get(url, params=params)
            response.raise_for_status()
            return response.json()
        except (httpx.TransportError, httpx.HTTPStatusError, ValueError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                await asyncio.sleep(0.5 * (2 ** attempt))
    raise last_error


async def get_steam_profile(user: str) -> dict:
    """通过 SteamID64、个性 URL 名称或个人主页 URL 获取公开游戏履历。"""
    api_key = os.getenv("STEAM_API_KEY", "").strip()
    if not api_key:
        raise SteamProfileError("服务端尚未配置 STEAM_API_KEY")
    value = user.strip().rstrip("/")
    if not value:
        raise SteamProfileError("请输入 Steam ID 或个人主页地址")
    id_match = re.search(r"steamcommunity\.com/profiles/(\d{17})", value)
    vanity_match = re.search(r"steamcommunity\.com/id/([^/?#]+)", value)
    steamid = id_match.group(1) if id_match else (value if re.fullmatch(r"\d{17}", value) else "")
    vanity = vanity_match.group(1) if vanity_match else ("" if steamid else value)

    cache_key = steamid or vanity.lower()
    shared_key = f"steam:profile:{hashlib.sha256(cache_key.encode()).hexdigest()[:32]}"
    cached = get_json(shared_key)
    if cached is not None:
        return cached
    lock_name = f"steam-profile:{hashlib.sha256(cache_key.encode()).hexdigest()[:32]}"
    lock_token = acquire_lock(lock_name, ttl=60)
    if not lock_token and cache_available():
        for _ in range(80):
            await asyncio.sleep(.25)
            cached = get_json(shared_key)
            if cached is not None:
                return cached

    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0), follow_redirects=True, trust_env=False) as client:
        if not steamid:
            resolved = await _steam_json(client,
                "https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/",
                {"key": api_key, "vanityurl": vanity},
            )
            result = resolved.get("response", {})
            steamid = result.get("steamid", "")
            if not steamid:
                raise SteamProfileError("没有找到该 Steam 用户")
        common = {"key": api_key, "steamid": steamid, "format": "json"}
        summary_r, owned_r, owned_en_r, recent_r = await asyncio.gather(
            _steam_json(client, "https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/", {"key": api_key, "steamids": steamid}),
            _steam_json(client, "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/", {**common, "include_appinfo": 1, "include_played_free_games": 1, "language": "schinese"}),
            _steam_json(client, "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/", {**common, "include_appinfo": 1, "include_played_free_games": 1, "language": "english"}),
            _steam_json(client, "https://api.steampowered.com/IPlayerService/GetRecentlyPlayedGames/v1/", {**common, "language": "schinese"}),
        )
        players = summary_r.get("response", {}).get("players", [])
        if not players:
            raise SteamProfileError("无法读取该用户资料")
        profile = players[0]
        owned_payload = owned_r.get("response", {})
        if "games" not in owned_payload:
            raise SteamProfileError("该用户的游戏详情为私密，请在 Steam 隐私设置中公开“游戏详情”")
        games = owned_payload.get("games", [])
        english_names = {g.get("appid"): g.get("name", "") for g in owned_en_r.get("response", {}).get("games", [])}
        recent = recent_r.get("response", {}).get("games", [])
        games.sort(key=lambda g: g.get("playtime_forever", 0), reverse=True)
        recent.sort(key=lambda g: g.get("playtime_2weeks", 0), reverse=True)
        def present(g: dict) -> dict:
            appid = g.get("appid")
            return {
                "appid": appid, "name": g.get("name", f"App {appid}"),
                "english_name": english_names.get(appid, g.get("name", f"App {appid}")),
                "playtime_hours": round(g.get("playtime_forever", 0) / 60, 1),
                "recent_hours": round(g.get("playtime_2weeks", 0) / 60, 1),
                "last_played": g.get("rtime_last_played", 0),
                "icon": f"https://media.steampowered.com/steamcommunity/public/images/apps/{appid}/{g.get('img_icon_url')}.jpg" if g.get("img_icon_url") else "",
                "cover": f"/api/v1/steam/image/{appid}",
                "store_url": f"https://store.steampowered.com/app/{appid}/?l=schinese",
            }
        total_minutes = sum(g.get("playtime_forever", 0) for g in games)
        played = sum(1 for g in games if g.get("playtime_forever", 0) > 0)
        result = {
            "steamid": steamid, "personaname": profile.get("personaname", "Steam Player"),
            "avatar": profile.get("avatarfull", ""), "profile_url": profile.get("profileurl", ""),
            "country": profile.get("loccountrycode"), "status": profile.get("personastate", 0),
            "member_since": profile.get("timecreated"), "last_logoff": profile.get("lastlogoff"),
            "game_count": len(games), "played_count": played,
            "total_hours": round(total_minutes / 60, 1),
            "recent_hours": round(sum(g.get("playtime_2weeks", 0) for g in recent) / 60, 1),
            "recent": [present(g) for g in recent[:8]],
            "games": [present(g) for g in games],
        }
        set_json(shared_key, result, 300)
        set_json(f"steam:profile:{hashlib.sha256(steamid.encode()).hexdigest()[:32]}", result, 300)
        release_lock(lock_name, lock_token)
        return result


async def _fetch_game(client: httpx.AsyncClient, appid: int, sem: asyncio.Semaphore):
    async with sem:
        try:
            detail_url = f"https://store.steampowered.com/api/appdetails?appids={appid}&cc=cn&l=schinese"
            players_url = (
                "https://api.steampowered.com/ISteamUserStats/"
                f"GetNumberOfCurrentPlayers/v1/?appid={appid}"
            )
            reviews_url = (
                f"https://store.steampowered.com/appreviews/{appid}"
                "?json=1&language=all&purchase_type=all&num_per_page=0"
            )
            detail_r, players_r, reviews_r = await asyncio.gather(
                client.get(detail_url), client.get(players_url), client.get(reviews_url),
                return_exceptions=True,
            )
            if isinstance(detail_r, Exception):
                return None
            payload = detail_r.json().get(str(appid), {})
            if not payload.get("success"):
                return None
            data = payload.get("data", {})
            if data.get("type") != "game":
                return None
            price = data.get("price_overview") or {}
            review = reviews_r.json().get("query_summary", {}) if not isinstance(reviews_r, Exception) and reviews_r.status_code == 200 else {}
            total_reviews = review.get("total_reviews", 0) or 0
            positive = review.get("total_positive", 0) or 0
            return {
                "appid": appid,
                "name": data.get("name", ""),
                "header_image": data.get("header_image", ""),
                "is_free": bool(data.get("is_free")),
                "price": price.get("final", 0) / 100 if price else 0,
                "original_price": price.get("initial", 0) / 100 if price else 0,
                "discount_percent": price.get("discount_percent", 0) if price else 0,
                "currency": price.get("currency", "CNY") if price else "CNY",
                "players_now": players_r.json().get("response", {}).get("player_count", 0) if not isinstance(players_r, Exception) else 0,
                "review_percent": round(positive * 100 / total_reviews) if total_reviews else None,
                "review_count": total_reviews,
                "review_desc": review.get("review_score_desc", ""),
                "genres": [g.get("description", "") for g in data.get("genres", [])[:3]],
                "release_date": (data.get("release_date") or {}).get("date", ""),
                "store_url": f"https://store.steampowered.com/app/{appid}/?cc=cn&l=schinese",
            }
        except Exception:
            return None


async def get_steam_games(force: bool = False) -> list[dict]:
    """返回热门游戏；缓存 30 分钟，避免频繁请求 Steam。"""
    stale = get_json("steam:games:stale") or []
    if not force:
        cached = get_json("steam:games")
        if cached is not None:
            return cached
    lock_token = acquire_lock("steam-games", ttl=60)
    if not force and not lock_token and cache_available():
        for _ in range(80):
            await asyncio.sleep(.25)
            cached = get_json("steam:games")
            if cached is not None:
                return cached
    async with _lock:
        if not force:
            cached = get_json("steam:games")
            if cached is not None:
                release_lock("steam-games", lock_token)
                return cached
        sem = asyncio.Semaphore(8)
        async with httpx.AsyncClient(
            timeout=8.0, follow_redirects=True, trust_env=False,
            headers={"User-Agent": "AI-News-Hub/1.0", "Accept-Language": "zh-CN,zh;q=0.9"},
        ) as client:
            results = await asyncio.gather(
                *(_fetch_game(client, appid, sem) for appid in POPULAR_APP_IDS)
            )
        games = [g for g in results if g]
        games.sort(key=lambda g: g["players_now"], reverse=True)
        if games:
            set_json("steam:games", games, 1800)
            set_json("steam:games:stale", games, 86400)
        elif stale:
            games = stale
        else:
            set_json("steam:games", [], 60)
        release_lock("steam-games", lock_token)
        return games
