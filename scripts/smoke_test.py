#!/usr/bin/env python3
"""AI News Hub 在线烟雾测试；只读，不触发抓取或账号绑定。"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


@dataclass
class Check:
    name: str
    path: str
    validate: Callable[[dict], None]
    timeout: int = 20


def require_envelope(payload: dict) -> None:
    assert payload.get("code") == 0, payload.get("message", "invalid response envelope")
    assert "data" in payload, "missing data field"


def require_health(payload: dict) -> None:
    assert payload.get("status") in {"ok", "degraded", "critical"}, "invalid health status"
    stats = payload.get("stats", {})
    assert stats.get("active_sources", 0) > 0, "no active sources"
    assert stats.get("healthy_sources", 0) + stats.get("unhealthy_sources", 0) == stats["active_sources"]


def require_probe(payload: dict) -> None:
    assert payload == {"status": "ok"}, "probe is not healthy"


def require_articles(payload: dict) -> None:
    require_envelope(payload)
    data = payload["data"]
    assert isinstance(data.get("items"), list) and data["items"], "article list is empty"
    assert "pagination" in data, "missing article pagination"


def require_architecture(payload: dict) -> None:
    require_envelope(payload)
    data = payload["data"]
    assert data.get("nodes") and data.get("connections"), "architecture topology is empty"
    status = data.get("status", {})
    assert status.get("source") == "kubernetes", "live Kubernetes status unavailable"
    api = status.get("components", {}).get("api", {})
    assert api.get("ready", 0) == api.get("desired", -1) > 0, "API replicas are not ready"
    redis = status.get("components", {}).get("redis", {})
    assert redis.get("ready", 0) == redis.get("desired", -1) > 0, "Redis is not ready"


def require_analytics(payload: dict) -> None:
    require_envelope(payload)
    assert payload["data"].get("performance", {}).get("redis_up") is True, "Redis cache is unavailable"


def fetch_json(base_url: str, check: Check) -> tuple[int, int]:
    started = time.perf_counter()
    request = Request(base_url.rstrip("/") + check.path, headers={"Accept": "application/json"})
    with urlopen(request, timeout=check.timeout) as response:
        body = response.read()
        assert response.status == 200, f"HTTP {response.status}"
    payload = json.loads(body)
    check.validate(payload)
    return round((time.perf_counter() - started) * 1000), len(body)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run read-only smoke tests against AI News Hub")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--full", action="store_true", help="also test configured PSN and optional Steam profile")
    parser.add_argument("--steam-user", help="Steam ID/name used only with --full")
    parser.add_argument("--psn-user", default="me", help="PSN user used only with --full")
    args = parser.parse_args()

    checks = [
        Check("liveness", "/health/live", require_probe),
        Check("readiness", "/health/ready", require_probe),
        Check("health", "/api/health", require_health),
        Check("architecture", "/api/v1/system/architecture", require_architecture),
        Check("stats", "/api/v1/stats", require_envelope),
        Check("analytics", "/api/v1/analytics/dashboard?days=7", require_analytics),
        Check("articles", "/api/v1/articles?page_size=2", require_articles),
        Check("categories", "/api/v1/categories", require_envelope),
        Check("tags", "/api/v1/tags?limit=5", require_envelope),
        Check("top", "/api/v1/top?limit=2", require_envelope),
        Check("clusters", "/api/v1/clusters?limit=2", require_envelope),
        Check("sources", "/api/v1/sources", require_envelope),
        Check("prices", "/api/v1/prices/products?page_size=2", require_envelope),
        Check("price stats", "/api/v1/prices/stats", require_envelope),
        # Cold cache may query several external Steam endpoints sequentially.
        Check("Steam games", "/api/v1/steam/games", require_envelope, 120),
        Check("Nintendo status", "/api/v1/nintendo/status", require_envelope),
    ]
    if args.full:
        checks.append(Check("PSN archive", "/api/v1/psn/archive?" + urlencode({"user": args.psn_user}), require_envelope, 60))
        if args.steam_user:
            checks.append(Check("Steam profile", "/api/v1/steam/profile?" + urlencode({"user": args.steam_user}), require_envelope, 60))
            checks.append(Check("gaming archive", "/api/v1/gaming/archive?" + urlencode({"steam_user": args.steam_user, "psn_user": args.psn_user}), require_envelope, 90))

    failures = []
    for check in checks:
        try:
            elapsed, size = fetch_json(args.base_url, check)
            print(f"PASS  {check.name:<18} {elapsed:>6} ms  {size:>7} B")
        except (AssertionError, HTTPError, URLError, TimeoutError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            failures.append(check.name)
            print(f"FAIL  {check.name:<18} {type(error).__name__}: {error}")

    print(f"\n{len(checks) - len(failures)}/{len(checks)} checks passed")
    if failures:
        print("Failed: " + ", ".join(failures), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
