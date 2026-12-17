"""Human-readable Goldbet to Pinnacle comparison log for overview matching."""

from __future__ import annotations

import threading
from pathlib import Path

from .match import AUTO, REVIEW, PairComparison, RawEvent

LOG_PATH = Path("logs") / "match-compare.txt"
_lock = threading.Lock()
_call_no = 0
ENABLED = False


def enable_match_compare_log() -> None:
    global ENABLED
    ENABLED = True


def _clean(value: object) -> str:
    return str(value or "").replace("|", "/").replace("\r", " ").replace("\n", " ").strip()


def _result(item: PairComparison) -> str:
    if item.marker:
        return "marker_mismatch"
    if not item.agree:
        return "score_disagree"
    if item.score < REVIEW:
        return "name_below_review"
    if item.score < AUTO:
        return "REVIEW"
    return "MATCH"


def _goldbet_and_pinnacle(item: PairComparison):
    if item.left.book == "goldbet" and item.right.book == "pinnacle":
        return item.left, item.right
    if item.right.book == "goldbet" and item.left.book == "pinnacle":
        return item.right, item.left
    return None, None


def log_match_comparisons(
    comparisons: list[PairComparison],
    goldbet_events,
    when,
    mode: str = "first overview",
    path: Path | None = None,
) -> None:
    global _call_no
    if path is None:
        if not ENABLED:
            return
        path = LOG_PATH
    goldbet = {}
    for event in goldbet_events:
        if isinstance(event, RawEvent) and event.book == "goldbet":
            goldbet[event.uid] = event
    grouped: dict[str, list[PairComparison]] = {}
    for item in comparisons:
        gold, pin = _goldbet_and_pinnacle(item)
        if gold is None or pin is None:
            continue
        goldbet.setdefault(gold.uid, gold)
        grouped.setdefault(gold.uid, []).append(item)
    if not goldbet:
        return
    stamp = when.strftime("%H:%M:%S")
    with _lock:
        _call_no += 1
        call_no = _call_no
        rows = [f"=== [{call_no}] {stamp} | {mode} ==="]
        ordered = sorted(
            goldbet.values(),
            key=lambda event: (event.sport, event.home, event.away, event.source_event_id),
        )
        for number, gold in enumerate(ordered, start=1):
            rows.append(f"{number}. {_clean(gold.home)} vs {_clean(gold.away)}")
            candidates = grouped.get(gold.uid, [])
            if not candidates:
                rows.append(" - (no Pinnacle events)")
                continue
            candidates.sort(
                key=lambda item: (
                    -item.score,
                    _goldbet_and_pinnacle(item)[1].home,
                    _goldbet_and_pinnacle(item)[1].away,
                    _goldbet_and_pinnacle(item)[1].source_event_id,
                )
            )
            for item in candidates:
                _gold, pin = _goldbet_and_pinnacle(item)
                flip = "yes" if item.flipped else "no"
                agree = "yes" if item.agree else "no"
                gold_score = _clean(gold.score) or "-"
                pin_score = _clean(pin.score) or "-"
                rows.append(
                    f" - {_clean(pin.home)} vs {_clean(pin.away)} | "
                    f"score={item.score:.3f} | flip={flip} | "
                    f"score {gold_score} / {pin_score} | agree={agree} | {_result(item)}"
                )
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(rows) + "\n\n")


def log_pinnacle_comparisons(
    pinnacle: RawEvent,
    comparisons: list[PairComparison],
    when,
    mode: str = "new pinnacle",
    path: Path | None = None,
) -> None:
    global _call_no
    if path is None:
        if not ENABLED:
            return
        path = LOG_PATH
    rows_for_pin = []
    for item in comparisons:
        gold, pin = _goldbet_and_pinnacle(item)
        if gold is None or pin is None or pin.uid != pinnacle.uid:
            continue
        flip = "yes" if item.flipped else "no"
        agree = "yes" if item.agree else "no"
        gold_score = _clean(gold.score) or "-"
        pin_score = _clean(pin.score) or "-"
        rows_for_pin.append(
            f" - {_clean(gold.home)} vs {_clean(gold.away)} | "
            f"score={item.score:.3f} | flip={flip} | "
            f"score {gold_score} / {pin_score} | agree={agree} | {_result(item)}"
        )
    if not rows_for_pin:
        return
    stamp = when.strftime("%H:%M:%S")
    with _lock:
        _call_no += 1
        call_no = _call_no
        rows = [
            f"=== [{call_no}] {stamp} | {mode} ===",
            f"1. Pinnacle: {_clean(pinnacle.home)} vs {_clean(pinnacle.away)}",
            *rows_for_pin,
        ]
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(rows) + "\n\n")
