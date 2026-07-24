"""PlayStation Network 奖杯数据聚合（NPSSO 仅在服务端使用）。"""
import asyncio
import base64
import hashlib
import json
import os
import time
import urllib.parse

import httpx
from cache_store import acquire_lock, available as cache_available, get_json, release_lock, set_json

AUTH_URL = "https://ca.account.sony.com/api/authz/v3/oauth"
CLIENT_ID = "09515159-7237-4370-9b40-3806e67c0891"
REDIRECT = "com.scee.psxandroid.scecompcall://redirect"
BASIC_AUTH = "Basic MDk1MTUxNTktNzIzNy00MzcwLTliNDAtMzgwNmU2N2MwODkxOnVjUGprYTV0bnRCMktxc1A="
_auth = {"expires": 0.0, "access": "", "account_id": "", "online_id": ""}
_icon_urls: dict[tuple[str, int], str] = {}


class PSNError(Exception):
    pass


def _payload(token: str) -> dict:
    return json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "==="))


async def _authorize(client: httpx.AsyncClient) -> dict:
    if _auth["access"] and time.time() < _auth["expires"]:
        return _auth
    npsso = os.getenv("PSN_NPSSO", "").strip()
    if not npsso:
        raise PSNError("服务端尚未配置 PSN_NPSSO")
    params = {"access_type": "offline", "client_id": CLIENT_ID, "redirect_uri": REDIRECT,
              "response_type": "code", "scope": "psn:mobile.v2.core psn:clientapp"}
    response = await client.get(f"{AUTH_URL}/authorize", params=params,
                                headers={"Cookie": f"npsso={npsso}"})
    location = response.headers.get("location", "")
    code = urllib.parse.parse_qs(urllib.parse.urlparse(location).query).get("code", [""])[0]
    if not code:
        raise PSNError("NPSSO 已失效，请重新生成")
    token_r = await client.post(f"{AUTH_URL}/token", headers={"Authorization": BASIC_AUTH},
        data={"code": code, "redirect_uri": REDIRECT, "grant_type": "authorization_code", "token_format": "jwt"})
    tokens = token_r.json()
    if not tokens.get("access_token"):
        raise PSNError("无法获取 PSN Access Token")
    access_data, id_data = _payload(tokens["access_token"]), _payload(tokens["id_token"])
    _auth.update(access=tokens["access_token"], account_id=str(access_data["account_id"]),
                 online_id=id_data.get("online_id", "PlayStation Player"),
                 expires=time.time() + max(60, tokens.get("expires_in", 3600) - 120))
    return _auth


async def get_psn_archive(user: str = "me", force: bool = False) -> dict:
    requested = user.strip() or "me"
    cache_key = requested.lower()
    digest = hashlib.sha256(cache_key.encode()).hexdigest()[:32]
    shared_key = f"psn:archive:{digest}"
    if not force:
        cached = get_json(shared_key)
        if cached is not None:
            icons = get_json(f"psn:icons:{digest}") or []
            for index, url in enumerate(icons):
                _icon_urls[(cache_key, index)] = url
            return cached
    lock_name = f"psn-archive:{digest}"
    lock_token = acquire_lock(lock_name, ttl=60)
    if not force and not lock_token and cache_available():
        for _ in range(80):
            await asyncio.sleep(.25)
            cached = get_json(shared_key)
            if cached is not None:
                icons = get_json(f"psn:icons:{digest}") or []
                for index, url in enumerate(icons):
                    _icon_urls[(cache_key, index)] = url
                return cached
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False, trust_env=False) as client:
        auth = await _authorize(client)
        headers = {"Authorization": f"Bearer {auth['access']}", "Accept-Language": "zh-CN"}
        account_id, online_id, avatar = auth["account_id"], auth["online_id"], ""
        if requested.lower() != "me" and requested.lower() != auth["online_id"].lower():
            fields = "npId,onlineId,accountId,avatarUrls,plus,aboutMe,trophySummary(@default,level,progress,earnedTrophies)"
            profile_r = await client.get(
                f"https://us-prof.np.community.playstation.net/userProfile/v1/users/{urllib.parse.quote(requested)}/profile2",
                params={"fields": fields}, headers=headers)
            profile = profile_r.json().get("profile", {}) if profile_r.status_code == 200 else {}
            if not profile.get("accountId"):
                raise PSNError("没有找到该 PSN 玩家")
            account_id, online_id = str(profile["accountId"]), profile.get("onlineId", requested)
            avatars = profile.get("avatarUrls", [])
            avatar = avatars[-1].get("avatarUrl", "") if avatars else ""
        base = f"https://m.np.playstation.com/api/trophy/v1/users/{account_id}"
        summary_r = await client.get(f"{base}/trophySummary", headers=headers)
        titles_r = await client.get(f"{base}/trophyTitles", params={"limit": 800, "offset": 0}, headers=headers)
        if summary_r.status_code != 200 or titles_r.status_code != 200:
            raise PSNError("无法读取 PSN 奖杯资料，请检查隐私设置")
        summary, title_data = summary_r.json(), titles_r.json()
        titles = title_data.get("trophyTitles", [])
        for index, title in enumerate(titles):
            _icon_urls[(cache_key, index)] = title.get("trophyTitleIconUrl", "")
        games = [{
            "name": t.get("trophyTitleName", "Unknown Game"), "icon": f"/api/v1/psn/image/{index}?user={urllib.parse.quote(requested)}",
            "platforms": t.get("trophyTitlePlatform", []), "progress": t.get("progress", 0),
            "updated_at": t.get("lastUpdatedDateTime"), "defined": t.get("definedTrophies", {}),
            "earned": t.get("earnedTrophies", {}), "service": t.get("npServiceName"),
            "communication_id": t.get("npCommunicationId"),
        } for index, t in enumerate(titles)]
        earned = summary.get("earnedTrophies", {})
        result = {
            "online_id": online_id, "account_id": account_id, "avatar": avatar,
            "level": summary.get("trophyLevel", 0), "tier": summary.get("tier", 0),
            "level_progress": summary.get("progress", 0), "earned": earned,
            "total_trophies": sum(earned.get(k, 0) for k in ("bronze", "silver", "gold", "platinum")),
            "game_count": len(games), "completed_count": sum(1 for g in games if g["progress"] == 100),
            "average_progress": round(sum(g["progress"] for g in games) / len(games)) if games else 0,
            "games": games,
        }
        set_json(shared_key, result, 300)
        set_json(f"psn:icons:{digest}", [t.get("trophyTitleIconUrl", "") for t in titles], 300)
        release_lock(lock_name, lock_token)
        return result


async def get_psn_icon(index: int, user: str = "me") -> tuple[bytes, str]:
    cache_key = (user.strip().lower() or "me", index)
    if cache_key not in _icon_urls:
        await get_psn_archive(user)
    url = _icon_urls.get(cache_key, "")
    if not url:
        raise PSNError("图片不存在")
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, trust_env=False) as client:
        response = await client.get(url)
        response.raise_for_status()
    return response.content, response.headers.get("content-type", "image/png")
