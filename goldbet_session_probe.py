"""Same cookies, same URL, three clients: browser fetch, Python TLS, Chrome-impersonated TLS.

This is the A/B the scanner cannot answer on its own: CdpSession.fetch_overviews falls
back to the browser as soon as the HTTP path fails, so the two answers are never seen
side by side for one session.

Run: python goldbet_session_probe.py
"""

from __future__ import annotations

import argparse
import json
import sys
import time

from curl_cffi import requests as cffi

from surebet_scanner.goldbet_live import (
    FETCH_DETAILS,
    FETCH_OVERVIEWS,
    HOME_URL,
    CdpSession,
    GoldbetBlocked,
    _goldbet_blocked,
    _goldbet_get,
    _overview_url,
    http_overviews,
)

EDGE_UA_FALLBACK = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)


def headers(cookies: list[tuple[str, str]], agent: str) -> dict:
    """The FETCH_OVERVIEWS headers, with the session cookies and the browser user agent."""
    return {
        "accept": "application/json, text/plain, */*",
        "accept-language": "en-US,en;q=0.9",
        "content-type": "application/json",
        "x-acceptconsent": "true",
        "x-brand": "1",
        "x-idcanale": "1",
        "x-verticale": "8",
        "user-agent": agent or EDGE_UA_FALLBACK,
        "cookie": "; ".join(f"{name}={value}" for name, value in cookies),
    }


def curl_proxies(proxy: str) -> dict | None:
    """libcurl needs socks5h to resolve the host at the proxy, the scanner's socks5 resolves locally."""
    if not proxy:
        return None
    text = proxy
    if text.casefold().startswith("socks5://"):
        text = "socks5h://" + text[len("socks5://") :]
    return {"https": text, "http": text}


def first_event(body: str) -> tuple[str, str] | None:
    """First (sid, eid) pair in the overview payload, used for the detail comparison."""

    def walk(node):
        if isinstance(node, dict):
            sid = str(node.get("sid") or "")
            eid = str(node.get("eid") or "")
            if sid and eid:
                return (sid, eid)
            for value in node.values():
                found = walk(value)
                if found:
                    return found
        elif isinstance(node, list):
            for value in node:
                found = walk(value)
                if found:
                    return found
        return None

    try:
        return walk(json.loads(body))
    except json.JSONDecodeError:
        return None


def plain_detail(
    url: str, cookies: list[tuple[str, str]], agent: str, proxy: str
) -> tuple[int, str]:
    """The scanner's own direct request, so the detail answer is comparable to the overview."""
    try:
        return _goldbet_get(url, cookies, agent, proxy)
    except Exception as error:  # noqa: BLE001 - the probe reports failures
        return 0, f"{type(error).__name__}: {error}"


def row(label: str, status: int, body: str) -> str:
    mark = "BLOCK" if _goldbet_blocked(status, body) else "ok   "
    keys = ""
    try:
        payload = json.loads(body)
        if isinstance(payload, dict):
            keys = ",".join(list(payload)[:5])
    except json.JSONDecodeError:
        keys = body[:60].replace("\n", " ")
    return f"{label:<20} {mark} status={status:<4} bytes={len(body):<7} {keys}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Goldbet browser vs Python TLS probe")
    parser.add_argument("--proxy", default="", help="proxy used by every client, e.g. socks5://127.0.0.1:1080")
    parser.add_argument("--sport-id", default="1", help="idDiscipline sent to the overview")
    parser.add_argument("--repeat", type=int, default=0, help="extra overview requests, one per second")
    args = parser.parse_args()
    sports = [args.sport_id]

    session = CdpSession(args.proxy, lambda *a, **k: None)
    try:
        session.open()
        session.goto(HOME_URL)
        cookies, agent = session._copy_auth()
    except Exception as error:  # noqa: BLE001 - the probe reports failures instead of raising
        print(f"browser session failed: {type(error).__name__}: {error}")
        return 1
    try:
        names = [name for name, _ in cookies]
        print(f"proxy: {args.proxy or '(none)'}")
        print(f"cookies ({len(cookies)}): {', '.join(names)}")
        print(f"user agent: {agent[:90]}")

        url = _overview_url(str(sports[0]))

        value = session._evaluate(
            f"({FETCH_OVERVIEWS})({json.dumps(sports)})", await_promise=True
        )
        first = value[0] if isinstance(value, list) and value else {}
        browser_body = str(first.get("body") or "")
        print(row("browser fetch()", 200 if first.get("ok") else 403, browser_body))

        try:
            looked = http_overviews(sports, cookies, agent, args.proxy)
        except GoldbetBlocked:
            print(row("python http.client", 403, "Access Denied"))
        else:
            first = looked[0] if looked else {}
            print(
                row(
                    "python http.client",
                    200 if first.get("ok") else 403,
                    str(first.get("body") or ""),
                )
            )

        for target in ("chrome", "edge101"):
            try:
                response = cffi.get(
                    url,
                    headers=headers(cookies, agent),
                    impersonate=target,
                    timeout=15,
                    proxies=curl_proxies(args.proxy),
                )
            except Exception as error:  # noqa: BLE001 - the probe reports failures
                print(f"{'curl_cffi ' + target:<20} ERROR  {type(error).__name__}: {str(error)[:90]}")
                continue
            print(row(f"curl_cffi {target}", response.status_code, response.text))
            if target == "chrome" and not _goldbet_blocked(response.status_code, response.text):
                print(f"{'payload':<20} {'same as browser' if response.text == browser_body else 'DIFFERS from browser'}")

        event = first_event(browser_body)
        if event:
            detail = (
                "https://www.goldbet.it/api/sport/live/getDetailsEventLive/"
                + event[0]
                + "/"
                + event[1]
            )
            print(f"detail id: {event[0]}/{event[1]}")
            detail_browser = session._evaluate(
                f"({FETCH_DETAILS})({json.dumps([{'sid': event[0], 'eid': event[1]}])})",
                await_promise=True,
            )
            first = detail_browser[0] if isinstance(detail_browser, list) and detail_browser else {}
            print(row("browser detail", 200 if first.get("ok") else 403, str(first.get("body") or "")))
            responses = [("python http.client", plain_detail(detail, cookies, agent, args.proxy))]
            responses.append(
                (
                    "curl_cffi detail",
                    cffi.get(
                        detail,
                        headers=headers(cookies, agent),
                        impersonate="chrome",
                        timeout=15,
                        proxies=curl_proxies(args.proxy),
                    ),
                )
            )
            for label, answer in responses:
                status, text = answer if isinstance(answer, tuple) else (answer.status_code, answer.text)
                print(row(label, status, text))

        for index in range(args.repeat):
            started = time.monotonic()
            response = cffi.get(
                url,
                headers=headers(cookies, agent),
                impersonate="chrome",
                timeout=15,
                proxies=curl_proxies(args.proxy),
            )
            print(
                f"burst {index + 1}/{args.repeat:<12} status={response.status_code} "
                f"bytes={len(response.text):<7} {round(time.monotonic() - started, 2)}s"
            )
            time.sleep(1.0)
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
