"""python -m surebet_scanner"""

from __future__ import annotations

import argparse
import logging
import time

from .config import Settings
from .scanner import build
from .sink import attach_match_log
from .web import start_live_page


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Goldbet × Pinnacle 라이브 슈어벳 스캐너")
    parser.add_argument("--once", action="store_true", help="한 주기만 돌고 끝낸다")
    parser.add_argument("--goldbet", help="goldbet-live 스냅샷 JSON 경로")
    parser.add_argument("--aliases", help="별칭 JSON 경로")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    attach_match_log()
    settings = Settings.from_env()
    updates = {}
    if args.goldbet:
        updates["goldbet_path"] = args.goldbet
    if args.aliases:
        updates["alias_path"] = args.aliases
    if updates:
        from dataclasses import replace

        settings = replace(settings, **updates)

    scanner = build(settings)
    page = None
    try:
        if args.once:
            scanner.run_once()
            return 0
        page = start_live_page(scanner.sink)
        while True:
            scanner.run_once()
            time.sleep(scanner.sleep_seconds())
    except KeyboardInterrupt:
        return 0
    finally:
        if page is not None:
            page.stop()
        scanner.close()


if __name__ == "__main__":
    raise SystemExit(main())
