"""python -m surebet_scanner"""

from __future__ import annotations

import argparse
import logging
import time

from .config import Settings, load_env_file
from .diag import DropStats, attach_console_log, attach_drop_log, attach_funnel_log
from .clv import attach_clv_audit
from .ev_audit import attach_ev_audit
from .middle_audit import attach_middle_audit
from .scanner import build
from .sink import attach_match_log
from .web import start_live_page


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Goldbet × Pinnacle live surebet scanner")
    parser.add_argument("--once", action="store_true", help="run a single cycle and exit")
    parser.add_argument("--goldbet", help="path to a goldbet-live snapshot JSON")
    parser.add_argument("--aliases", help="path to the aliases JSON")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    attach_console_log()
    load_env_file()
    attach_match_log()
    attach_drop_log()
    attach_funnel_log()
    attach_ev_audit()
    attach_middle_audit()
    attach_clv_audit()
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
    scanner.engine.stats = scanner.sink.stats = DropStats()
    page = None
    try:
        if args.once:
            scanner.run_once()
            return 0
        page = start_live_page(scanner.sink, port=settings.page_port)
        while True:
            try:
                scanner.run_once()
            except Exception:
                # One bad cycle must not end a live session; the next cycle starts clean.
                logging.getLogger("surebet").exception("scan cycle failed")
            time.sleep(scanner.sleep_seconds())
    except KeyboardInterrupt:
        return 0
    finally:
        if page is not None:
            page.stop()
        scanner.close()


if __name__ == "__main__":
    raise SystemExit(main())
