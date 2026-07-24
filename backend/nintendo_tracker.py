"""通过 nxapi CLI 安全完成 Nintendo Account 登录并读取 NSO 资料。"""
import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import urllib.parse

import httpx

ROOT = os.path.dirname(os.path.dirname(__file__))
CLI = os.path.join(ROOT, ".nintendo", "node_modules", "nxapi", "bin", "nxapi.js")
DATA = os.getenv("NINTENDO_DATA_DIR", os.path.join(ROOT, ".nintendo-data"))
ZNC_PROXY = "https://nxapi-znca-api.fancy.org.uk/api/znca"
_login_state = None


async def start_login() -> str:
    global _login_state
    async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
        config_response = await client.get("https://fancy.org.uk/api/nxapi/config")
        config = config_response.json() if config_response.status_code == 200 else {}
    proxy_provider = (config.get("coral_auth") or {}).get("default")
    if config.get("coral") is None and not proxy_provider:
        raise RuntimeError("Nintendo Switch Online 认证目前不可用，请稍后再试")
    if config.get("coral") is None:
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            proxy_health = await client.get(ZNC_PROXY)
        if proxy_health.status_code >= 500:
            raise RuntimeError("nxapi 公共 ZNC 代理当前返回 503，暂时无法绑定；无需重复登录")
    state = secrets.token_urlsafe(36)
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    _login_state = {"state": state, "verifier": verifier}
    params = {"state": state, "redirect_uri": "npf71b963c1b7b6d119://auth",
              "client_id": "71b963c1b7b6d119", "scope": "openid user user.birthday user.mii user.screenName",
              "response_type": "session_token_code", "session_token_code_challenge": challenge,
              "session_token_code_challenge_method": "S256", "theme": "login_form"}
    return "https://accounts.nintendo.com/connect/1.0.0/authorize?" + urllib.parse.urlencode(params)


async def complete_login(callback_url: str) -> dict:
    global _login_state
    if not _login_state:
        raise RuntimeError("登录会话已过期，请重新开始")
    if not callback_url.startswith("npf71b963c1b7b6d119://auth"):
        raise RuntimeError("回调链接格式不正确")
    parsed = urllib.parse.urlparse(callback_url.strip())
    values = urllib.parse.parse_qs(parsed.fragment)
    if values.get("state", [""])[0] != _login_state["state"]:
        raise RuntimeError("登录状态不匹配，请重新开始")
    code = values.get("session_token_code", [""])[0]
    if not code:
        raise RuntimeError("回调中没有 session_token_code")
    async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
        response = await client.post("https://accounts.nintendo.com/connect/1.0.0/api/session_token",
            headers={"Content-Type": "application/x-www-form-urlencoded", "X-Platform": "Android",
                     "X-ProductVersion": "2.0.0", "User-Agent": "NASDKAPI; Android"},
            data={"client_id": "71b963c1b7b6d119", "session_token_code": code,
                  "session_token_code_verifier": _login_state["verifier"]})
    token = response.json().get("session_token") if response.status_code == 200 else None
    _login_state = None
    if not token:
        raise RuntimeError(f"Nintendo Token 交换失败（HTTP {response.status_code}）")
    env = {**os.environ, "NXAPI_DATA_PATH": DATA, "NO_COLOR": "1"}
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(key, None)
    proc = await asyncio.create_subprocess_exec("node", CLI, "nso", "--znc-proxy-url", ZNC_PROXY, "token",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env)
    output, _ = await asyncio.wait_for(proc.communicate((token + "\n").encode()), timeout=90)
    if proc.returncode != 0:
        lines = output.decode(errors="ignore").strip().splitlines()
        safe = re.sub(r"eyJ[A-Za-z0-9._-]+", "[token]", " · ".join(lines[-6:]))[:600]
        raise RuntimeError(f"Nintendo 账号绑定失败：{safe}")
    return await get_user()


async def _run_json(*args: str) -> dict:
    env = {**os.environ, "NXAPI_DATA_PATH": DATA, "NO_COLOR": "1"}
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(key, None)
    proc = await asyncio.create_subprocess_exec(
        "node", CLI, "nso", "--znc-proxy-url", ZNC_PROXY, *args[1:], "--json", stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=env)
    out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("Nintendo 账号尚未连接或登录已过期")
    return json.loads(out)


async def get_user() -> dict:
    data = await _run_json("nso", "user")
    user = data.get("user", data)
    return {"id": user.get("id"), "name": user.get("name", "Nintendo Player"),
            "image": user.get("imageUri", ""), "friend_code": user.get("friendCode", ""),
            "membership": user.get("membership", {})}


async def get_status() -> dict:
    try:
        return {"connected": True, "user": await get_user()}
    except Exception:
        return {"connected": False, "user": None}
