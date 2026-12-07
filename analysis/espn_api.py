"""ESPN 多主機容錯層
====================
2026-12-06 實證（Railway 容器內 SSH 探測）：
  site.api.espn.com        → HTTP 403（WAF 封 Railway 出口 IP）
  site.web.api.espn.com    → HTTP 200 ✅（同一份資料、相同 JSON schema）
  sports.core.api.espn.com → HTTP 200 ✅

因此所有 ESPN 請求一律走 espn_get()：主機失敗自動換另一台，
全數失敗才拋錯（錯誤訊息保留 HTTP 403 字樣，上層熔斷邏輯可直接辨識）。
"""
import requests
from urllib.parse import urlsplit, urlunsplit

_PRIMARY = "site.web.api.espn.com"
_KNOWN_HOSTS = ("site.web.api.espn.com", "site.api.espn.com")


def espn_urls(url: str):
    """回傳候選 URL：[原主機, 另一台]。非 ESPN 雙主機的 URL 原樣回傳。"""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host not in _KNOWN_HOSTS:
        return [url]
    alt = "site.api.espn.com" if host == _PRIMARY else _PRIMARY
    netloc = parts.netloc.replace(host, alt)
    return [url, urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))]


def espn_get(url: str, session=None, timeout=20, **kwargs):
    """GET ESPN 資源；主機 403/連線失敗時自動切換另一台。

    session 可傳 requests.Session（沿用其 headers/連線池）。
    回傳第一個 HTTP 200 的 Response；全部失敗則拋最後一個例外。
    """
    getter = (session or requests).get
    last_err = None
    for candidate in espn_urls(url):
        try:
            resp = getter(candidate, timeout=timeout, **kwargs)
        except Exception as e:  # 連線/逾時 → 換主機
            last_err = e
            continue
        if resp.status_code == 200:
            return resp
        last_err = RuntimeError(f"ESPN HTTP {resp.status_code} ({candidate})")
    raise last_err or RuntimeError("ESPN fetch failed")
