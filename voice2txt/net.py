"""
网络直连辅助模块
确保 DashScope WebSocket/HTTP 请求及本地服务探测绕过系统代理与 VPN 代理环境变量
"""

import os
import urllib.request

_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

_DIRECT_NO_PROXY_HOSTS = (
    "dashscope.aliyuncs.com",
    ".aliyuncs.com",
    "127.0.0.1",
    "localhost",
    "::1",
)

# 显式空代理处理器：在 Windows/macOS/Linux 上均绕过系统代理与环境变量代理
DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def build_direct_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """返回移除代理变量并补充 NO_PROXY 后的环境变量副本"""
    env = dict(os.environ if base_env is None else base_env)
    for key in _PROXY_ENV_KEYS:
        env.pop(key, None)

    existing = env.get("NO_PROXY") or env.get("no_proxy") or ""
    parts = [p.strip() for p in existing.split(",") if p.strip()]
    for host in _DIRECT_NO_PROXY_HOSTS:
        if host not in parts:
            parts.append(host)
    merged = ",".join(parts)
    env["NO_PROXY"] = merged
    env["no_proxy"] = merged
    return env


def disable_proxy_env() -> None:
    """在当前进程中禁用代理环境变量，避免 aiohttp / dashscope / urllib 走代理"""
    for key in _PROXY_ENV_KEYS:
        os.environ.pop(key, None)

    existing = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    parts = [p.strip() for p in existing.split(",") if p.strip()]
    for host in _DIRECT_NO_PROXY_HOSTS:
        if host not in parts:
            parts.append(host)
    merged = ",".join(parts)
    os.environ["NO_PROXY"] = merged
    os.environ["no_proxy"] = merged
