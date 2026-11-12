"""Compares Goldbet responses from plain Python TLS and a Chrome-impersonated client.

The scanner already prefers a direct Python request (goldbet_live._goldbet_get) and
falls back to the browser when that fails. This probe keeps the request identical and
changes only the TLS/HTTP2 fingerprint, so a difference in the answer points at
fingerprinting rather than at a missing session or a geo block.

Run:  python goldbet_tls_probe.py
      python goldbet_tls_probe.py --cookies "name=value; other=value" --user-agent "..."
"""

from __future__ import annotations

import argparse
import http.client
import json
import ssl
import time
from urllib.parse import urlparse

HOME_URL = "https://www.goldbet.it/"
API_URL = (
    "https://www.goldbet.it/api/sport/live/getOverviewLive"
    "?idDiscipline=1&idTab=0&isFromUser=false"
)

EDGE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)


def blocked(status: int, body: str) -> bool:
    """Same rule as goldbet_live._goldbet_blocked."""
    if status == 403:
        return True
    head = body[:400].casefold()
    return "access denied" in head or "edgesuite" in head


def headers(agent: str, cookies: str) -> dict:
    """Header set of FETCH_OVERVIEWS, plus the bits a browser adds on its own."""
    rows = {
        "accept": "application/json, text/plain, */*",
        "accept-language": "en-US,en;q=0.9",
        "content-type": "application/json",
        "x-acceptconsent": "true",
        "x-brand": "1",
        "x-idcanale": "1",
        "x-verticale": "8",
        "user-agent": agent,
        "sec-ch-ua": '"Microsoft Edge";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "referer": "https://www.goldbet.it/scommesse/live",
    }
    if cookies:
        rows["cookie"] = cookies
    return rows


def plain(url: str, agent: str, cookies: str, timeout: float = 15) -> tuple[int, str]:
    """The current scanner path: http.client with Python's OpenSSL and no ALPN."""
    parsed = urlparse(url)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    conn = http.client.HTTPSConnection(
        parsed.hostname or "", timeout=timeout, context=ssl.create_default_context()
    )
    try:
        conn.request("GET", path, headers=headers(agent, cookies))
        response = conn.getresponse()
        return response.status, response.read().decode("utf-8", "replace")
    finally:
        conn.close()


def impersonated(
    url: str, agent: str, cookies: str, target: str, timeout: float = 15
) -> tuple[int, str, str]:
    """The same request through curl_cffi, which copies a real browser's TLS and HTTP2."""
    from curl_cffi import requests as cffi

    response = cffi.get(
        url,
        headers=headers(agent, cookies),
        impersonate=target,
        timeout=timeout,
    )
    return response.status_code, response.text, response.http_version


def describe(label: str, url: str, run) -> dict:
    started = time.monotonic()
    try:
        result = run()
    except Exception as error:  # noqa: BLE001 - the probe reports, it does not raise
        return {
            "client": label,
            "url": url,
            "error": f"{type(error).__name__}: {error}",
        }
    status, body = result[0], result[1]
    row = {
        "client": label,
        "url": url,
        "status": status,
        "seconds": round(time.monotonic() - started, 2),
        "bytes": len(body),
        "blocked": blocked(status, body),
        "json": _json_keys(body),
        "head": body[:120].replace("\n", " ").strip(),
    }
    if len(result) > 2:
        row["http"] = _http_name(result[2])
    return row


def _http_name(version) -> str:
    """curl_cffi reports libcurl's enum: 2 is HTTP/1.1, 3 is HTTP/2."""
    return {1: "1.0", 2: "1.1", 3: "2", 30: "3"}.get(version, str(version))


def _json_keys(body: str) -> str:
    try:
        value = json.loads(body)
    except json.JSONDecodeError:
        return ""
    if isinstance(value, dict):
        return ",".join(list(value)[:6])
    return type(value).__name__


def main() -> int:
    parser = argparse.ArgumentParser(description="Goldbet TLS fingerprint probe")
    parser.add_argument("--cookies", default="", help="cookie header copied from the browser")
    parser.add_argument("--user-agent", default=EDGE_UA, help="user agent sent with every request")
    parser.add_argument("--only", default="", help="api or home")
    args = parser.parse_args()

    targets = [("api", API_URL)]
    if args.only != "api":
        targets.insert(0, ("home", HOME_URL))

    rows = []
    for name, url in targets:
        rows.append(describe("python-http.client", url, lambda u=url: plain(u, args.user_agent, args.cookies)))
        rows.append(
            describe(
                "curl_cffi chrome",
                url,
                lambda u=url: impersonated(u, args.user_agent, args.cookies, "chrome"),
            )
        )
        rows.append(
            describe(
                "curl_cffi edge101",
                url,
                lambda u=url: impersonated(u, args.user_agent, args.cookies, "edge101"),
            )
        )

    width = max(len(row["client"]) for row in rows)
    for row in rows:
        if "error" in row:
            print(f"{row['client']:<{width}}  ERROR  {row['error'][:110]}")
            continue
        mark = "BLOCK" if row["blocked"] else "ok   "
        print(
            f"{row['client']:<{width}}  {mark}  status={row['status']:<4} "
            f"http={row.get('http', '1.1'):<4} bytes={row['bytes']:<7} {row['seconds']}s  {row['json'] or row['head'][:70]}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
