"""Anonymous HTTP reads of TauCeti's public Lake cache (cache.taucetiproject.org) from Python.

Cloudflare fronts the cache and answers HTTP 403 to urllib's default `Python-urllib/x.y` User-Agent
(a bot rule), for every path, published or not. curl and Lake, which identify themselves, get the
real 200 or 404. Every Python request to the cache therefore goes through `request` or `urlopen`
here, which identify the client.
"""

from __future__ import annotations

import urllib.request

USER_AGENT = "tauceti-worker (+https://github.com/TauCetiProject/TauCetiWorker)"


def request(url: str, *, method: str = "GET") -> urllib.request.Request:
    """A request for `url` that the cache's CDN answers on its merits."""
    return urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})


def urlopen(url: str, *, method: str = "GET", timeout: float, context=None):
    """`urllib.request.urlopen` of `request(url, method=method)`; raises what urlopen raises."""
    return urllib.request.urlopen(request(url, method=method), timeout=timeout, context=context)
