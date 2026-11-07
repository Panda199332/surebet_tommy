"""Run this on the computer in Italy, from the repository folder.

    python italy_quarter_moneyline.py
    python italy_quarter_moneyline.py --seconds 240

Goldbet is opened directly in Edge. The socks proxy in the project settings
is skipped unless SUREBET_GOLDBET_PROXY is set. Pinnacle uses PINNAPI_KEY
from the environment, or the key already configured for this project.

The run waits until both books have a live basketball quarter moneyline and
the scanner compares that same quarter. Exit 0 is a compare. Exit 2 means
both books parsed a quarter winner and no shared game appeared before the
time limit. Exit 3 means one book produced no quarter winner. Exit 1 is a
setup problem.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from dataclasses import replace

from surebet_scanner.config import Settings
from surebet_scanner.goldbet_live import find_edge
from surebet_scanner.models import MONEYLINE
from surebet_scanner.scanner import _QUARTER_PERIODS, _is_quarter_moneyline, build

log = logging.getLogger("surebet")


def decide(goldbet_quotes: int, pinnacle_quotes: int, compares: int) -> int:
    if goldbet_quotes > 0 and pinnacle_quotes > 0 and compares > 0:
        return 0
    if goldbet_quotes > 0 and pinnacle_quotes > 0:
        return 2
    if goldbet_quotes == 0 or pinnacle_quotes == 0:
        return 3
    return 1


def _keep(record: logging.LogRecord) -> bool:
    message = record.getMessage()
    return (
        message.startswith("step=")
        or message.startswith("italy ")
        or message.startswith("goldbet collect")
        or record.levelno >= logging.ERROR
    )


def _samples(quotes: dict, limit: int = 4) -> list[str]:
    rows = list(quotes.values())[:limit]
    return [
        f"#{quote.source_event_id} {quote.home}/{quote.away} {quote.period} {quote.side} {quote.odds} score={quote.score}"
        for quote in rows
    ]


def _watch(scanner, seconds: float) -> tuple[dict, dict, dict]:
    goldbet: dict = {}
    pinnacle: dict = {}
    compares: dict = {}
    deadline = time.monotonic() + seconds
    next_note = time.monotonic()
    while time.monotonic() < deadline:
        result = scanner.run_once()
        now = scanner.clock()
        for quote in scanner.board.active(now, scanner.settings.max_leg_age):
            if not _is_quarter_moneyline(quote):
                continue
            key = (quote.source_event_id, quote.period, quote.side)
            if quote.book == "goldbet":
                goldbet[key] = quote
            elif quote.book == "pinnacle":
                pinnacle[key] = quote
        for row in result.compares:
            books = {leg.book for leg in row.legs}
            if (
                row.sport == "Basketball"
                and row.market == MONEYLINE
                and row.period in _QUARTER_PERIODS
                and {"goldbet", "pinnacle"} <= books
            ):
                compares[row.id] = row
        if compares:
            break
        if time.monotonic() >= next_note:
            status = " ".join(scanner.board.status_lines())
            log.info(
                "italy waiting goldbet=%s pinnacle=%s compares=%s %s",
                len(goldbet),
                len(pinnacle),
                len(compares),
                status,
            )
            next_note = time.monotonic() + 15
        time.sleep(scanner.sleep_seconds())
    return goldbet, pinnacle, compares


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live basketball quarter moneyline check for the Italy computer")
    parser.add_argument("--seconds", type=float, default=float(os.environ.get("QUARTER_TEST_SECONDS", "180")))
    args = parser.parse_args(argv)

    handler = logging.StreamHandler()
    handler.addFilter(_keep)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])

    if find_edge() is None:
        log.error("italy Microsoft Edge was not found")
        return 1
    settings = Settings.from_env()
    if not settings.pinnacle_key:
        log.error("italy PINNAPI_KEY is missing")
        return 1
    if "SUREBET_GOLDBET_PROXY" not in os.environ:
        settings = replace(settings, goldbet_proxy="")
    log.info("italy direct goldbet=%s seconds=%s", not settings.goldbet_proxy, args.seconds)

    scanner = build(settings)
    try:
        goldbet, pinnacle, compares = _watch(scanner, args.seconds)
    except KeyboardInterrupt:
        return 1
    finally:
        scanner.close()

    for line in _samples(goldbet):
        log.info("italy goldbet %s", line)
    for line in _samples(pinnacle):
        log.info("italy pinnacle %s", line)
    for row in list(compares.values())[:4]:
        legs = ", ".join(f"{leg.book} {leg.side} {leg.odds}" for leg in row.legs)
        log.info("italy compare %s %s %s", row.home, row.period, legs)
    code = decide(len(goldbet), len(pinnacle), len(compares))
    log.info(
        "italy result code=%s goldbet=%s pinnacle=%s compares=%s",
        code,
        len(goldbet),
        len(pinnacle),
        len(compares),
    )
    return code


if __name__ == "__main__":
    sys.exit(main())
