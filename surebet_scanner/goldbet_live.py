"""Reads the Goldbet live board from installed Microsoft Edge and passes it on as Quotes.

After Edge opens the session, it reads the overview and details with the same cookies,
either through the page itself (browser mode) or with a direct request whose TLS and
HTTP/2 fingerprint is copied from a browser (tls mode). The site refuses a plain Python
request with 403, so tls mode falls back to the page as soon as the direct client fails.
tls mode keeps a single Edge for the cookies of every sport and runs one overview+detail
worker per sport on that session, while browser mode gives each sport its own Edge and page.
The overview refreshes on its own interval, and only events matched to Pinnacle are topped up from details.
The result is the goldbet-live items that parse_goldbet reads.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import queue
import re
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import urllib.error
import urllib.request
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from pathlib import Path
from urllib.parse import unquote, urlparse

from .board import QuoteBoard
from . import markets
from .config import DEFAULT_GOLDBET_FETCH, DEFAULT_GOLDBET_IMPERSONATE, FETCH_TLS, GOLDBET_FETCH_MODES
from .diag import log_drop
from .event_log import append_event_log
from .goldbet import parse_goldbet
from .models import LINE_QUANT, ODDS_QUANT, SPORTS, line_token, parse_decimal

logger = logging.getLogger("surebet")
RAW_LOG_PATH = Path("logs") / "goldbet.log"
TIMING_LOG_PATH = Path("logs") / "goldbet-timing.log"
OLD_LOGS_ENABLED = True


def disable_old_logs() -> None:
    global OLD_LOGS_ENABLED
    OLD_LOGS_ENABLED = False
_raw_lock = threading.Lock()
_raw_logger: logging.Logger | None = None
_raw_queue: queue.Queue = queue.Queue(maxsize=8)
_raw_thread: threading.Thread | None = None
_raw_thread_lock = threading.Lock()
_timing_lock = threading.Lock()
_timing_logger: logging.Logger | None = None

HOME_URL = "https://www.goldbet.it/"
LIVE_URL = "https://www.goldbet.it/scommesse/live"
OVERVIEW_IDS = (1, 2)
BASKETBALL_OVERVIEW_IDS = (2,)
OTHER_OVERVIEW_IDS = (1,)
BASKETBALL_OVERVIEW_PAUSE = 10.0
OVERVIEW_PAUSE = 10.0
INTERVAL_MAX = 60.0
# A detail round is paced by the time it takes, not by a fixed hour budget: the
# boards need every wanted market, so the batch is as large as the last round allows
# and shrinks on its own when a round is slow. Basketball and tennis totals live on
# the detail payload and move in seconds, so the target cycle stays near 2 s.
DETAIL_BATCH = 10
DETAIL_BATCH_MIN = 4
DETAIL_BATCH_STEP = 2
# Keep a detail round plus its pause near one second so matched Goldbet legs
# stay inside the tip freshness window more often.
DETAIL_TARGET = 1.0
DETAIL_PAUSE_FLOOR = 0.15
DETAIL_FAST = 0.6
DETAIL_SLOW = 1.2
# Which sports say where their payload went, and how often at most.
FUNNEL_SPORTS = frozenset({"Soccer"})
FUNNEL_SECONDS = 10.0
# How often an event is asked again: sooner while a market the boards may hold is
# still missing; once complete, re-ask on a sport cadence so odds do not freeze.
DETAIL_OPEN = 1.0
DETAIL_DONE = 5.0
DETAIL_DONE_BY_SPORT = {
    "Basketball": 1.0,
    # Kept for parser/unit tests; live SPORTS no longer requests Tennis.
    "Tennis": 0.75,
    "Soccer": 1.0,
}
DETAIL_MISS_CAP = 30.0
# Clock jump used by tests to clear an open/miss backoff (not the done cadence).
DETAIL_REFRESH = timedelta(seconds=6)
# Soccer first among wanted events so EH/DC tips stay fresh.
_SPORT_DETAIL_PRIORITY = {"Soccer": -1, "Basketball": 0, "Tennis": 1}
FRESH_HOLD = timedelta(seconds=8)
REOPEN_PAUSE = 2

CLICK_STARS = (
    "document.querySelectorAll('.row--teams_live_star.material-icons')"
    ".forEach(el => el.click());"
)
CLICK_PREFERITI = (
    "Array.from(document.getElementsByClassName('item__description accapoText'))"
    ".find(el => el.innerText.trim().toLowerCase() === 'preferiti')?.click();"
)
FETCH_OVERVIEWS = """
async (ids) => {
  const headers = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "en-US,en;q=0.9",
    "content-type": "application/json",
    "x-acceptconsent": "true",
    "x-brand": "1",
    "x-idcanale": "1",
    "x-verticale": "8"
  };
  const out = [];
  await Promise.all(ids.map(async (id) => {
    const url = "https://www.goldbet.it/api/sport/live/getOverviewLive?idDiscipline="
      + id + "&idTab=0&isFromUser=false";
    try {
      const res = await fetch(url, {headers, method: "GET", credentials: "include"});
      out.push({
        id: String(id),
        ok: res.ok,
        status: res.status,
        body: await res.text()
      });
    } catch (err) {
      out.push({
        id: String(id),
        ok: false,
        status: null,
        body: "",
        error: String(err && err.name ? err.name : err || "fetch_failed")
      });
    }
  }));
  return out;
}
"""
FETCH_DETAILS = """
async (jobs) => {
  const headers = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "en-US,en;q=0.9",
    "content-type": "application/json",
    "x-acceptconsent": "true",
    "x-brand": "1",
    "x-idcanale": "1",
    "x-verticale": "8"
  };
  const out = [];
  await Promise.all(jobs.map(async (job) => {
    const url = "https://www.goldbet.it/api/sport/live/getDetailsEventLive/"
      + job.sid + "/" + job.eid;
    try {
      const res = await fetch(url, {headers, method: "GET", credentials: "include"});
      out.push({
        eid: String(job.eid),
        ok: res.ok,
        status: res.status,
        body: await res.text()
      });
    } catch (err) {
      out.push({
        eid: String(job.eid),
        ok: false,
        status: null,
        body: "",
        error: String(err && err.name ? err.name : err || "fetch_failed")
      });
    }
  }));
  return out;
}
"""

_SPORT_BY_NAME = {"calcio": "Soccer", "basket": "Basketball", "tennis": "Tennis"}
_SPORT_BY_SID = {"1": "Soccer", "2": "Basketball", "5": "Tennis"}
_NAME_SPLIT = re.compile(r"\s+(?:-|–|—|vs\.?|v)\s+", re.IGNORECASE)
_PERIOD_RULES = tuple(
    (name, re.compile(pattern, re.IGNORECASE))
    for name, pattern in (
        ("Q1", r"1\s*(?:st|°|º)?\s*(?:quarto|quarter)|primo\s+quarto|first\s+quarter|\bq1\b"),
        ("Q2", r"2\s*(?:nd|°|º)?\s*(?:quarto|quarter)|secondo\s+quarto|second\s+quarter|\bq2\b"),
        ("Q3", r"3\s*(?:rd|°|º)?\s*(?:quarto|quarter)|terzo\s+quarto|third\s+quarter|\bq3\b"),
        ("Q4", r"4\s*(?:th|°|º)?\s*(?:quarto|quarter)|quarto\s+quarto|fourth\s+quarter|\bq4\b"),
        ("1H", r"1\s*(?:st|°|º)?\s*tempo|1\s*°\s*t\b|primo\s+tempo|1st\s+half|first\s+half|\b1h\b"),
        ("2H", r"2\s*(?:nd|°|º)?\s*tempo|secondo\s+tempo|2nd\s+half|second\s+half|\b2h\b"),
        ("Set1", r"1\s*(?:st|°|º)?\s*set|primo\s+set|first\s+set|set\s*1"),
        ("Set2", r"2\s*(?:nd|°|º)?\s*set|secondo\s+set|second\s+set|set\s*2"),
        ("Set3", r"3\s*(?:rd|°|º)?\s*set|terzo\s+set|third\s+set|set\s*3"),
        ("Set4", r"4\s*(?:th|°|º)?\s*set|quarto\s+set|fourth\s+set|set\s*4"),
        ("Set5", r"5\s*(?:th|°|º)?\s*set|quinto\s+set|fifth\s+set|set\s*5"),
    )
)
_MONEY_SIDE = {
    "1": "1",
    "casa": "1",
    "home": "1",
    "x": "X",
    "pareggio": "X",
    "draw": "X",
    "2": "2",
    "ospite": "2",
    "away": "2",
    "trasferta": "2",
}
_DC_SIDE = {"1x": "1X", "x2": "X2", "12": "12"}
_TOTAL_SIDE = {
    "over": "Over",
    "piu": "Over",
    "più": "Over",
    "under": "Under",
    "meno": "Under",
}
_SPREAD_SIDE = {
    "1": "Home",
    "casa": "Home",
    "home": "Home",
    "2": "Away",
    "ospite": "Away",
    "away": "Away",
    "trasferta": "Away",
}


@dataclass
class LiveEvent:
    sport: str
    sid: str
    event_id: str
    league: str
    home: str
    away: str
    score: str = ""
    list_items: list[dict] = field(default_factory=list)
    detail_items: list[dict] | None = None
    detail_at: datetime | None = None
    # What the loaded table wants and what this event still lacks, so the detail
    # loop reads the same markets the boards read.
    keys_stamp: tuple = ()
    keys_present: frozenset = frozenset()
    missing: frozenset = frozenset()
    detail_misses: int = 0
    aams_id: str = ""
    tournament_id: str = ""
    event_name: str = ""
    sport_name: str = ""
    first_team: str = ""
    second_team: str = ""


@dataclass
class LeoParse:
    events: list[LiveEvent]
    unknown_labels: list[str]
    bad_names: list[str]


def split_event_name(name: str) -> tuple[str, str] | None:
    parts = [part.strip() for part in _NAME_SPLIT.split(str(name or "").strip()) if part.strip()]
    if len(parts) != 2:
        return None
    return parts[0], parts[1]


def parse_leo(payload: object) -> LeoParse:
    rows = payload.get("leo") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return LeoParse([], [], [])
    events: list[LiveEvent] = []
    unknown: list[str] = []
    bad_names: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        sport_name = str(row.get("snm") or "").casefold()
        sport = _SPORT_BY_NAME.get(sport_name)
        if sport is None:
            continue
        sid = str(row.get("sid") or "")
        if _SPORT_BY_SID.get(sid) != sport:
            continue
        event_id = str(row.get("eid") or "")
        raw_name = str(row.get("enm") or "")
        names = split_event_name(raw_name)
        if names is None or not event_id:
            bad_names.append(raw_name or event_id or "(empty)")
            continue
        event = LiveEvent(
            sport=sport,
            sid=sid,
            event_id=event_id,
            league=str(row.get("tdsc") or ""),
            home=names[0],
            away=names[1],
            score=_score_text(row),
            **_event_facts(row, names[0], names[1]),
        )
        items, labels = markets_to_items(row.get("mktWbG"), event)
        event.list_items = items
        events.append(event)
        unknown.extend(labels)
    return LeoParse(events, unknown, bad_names)


def apply_detail(event: LiveEvent, payload: object) -> tuple[str, list[dict], list[str]] | None:
    if not isinstance(payload, dict) or "mktWbD" not in payload:
        return None
    nested = payload.get("event") if isinstance(payload.get("event"), dict) else {}
    score = _score_text(payload) or _score_text(nested) or event.score
    facts = _event_facts(payload, event.home, event.away)
    scored = LiveEvent(
        sport=event.sport,
        sid=str(payload.get("sid") or event.sid),
        event_id=str(payload.get("eid") or event.event_id),
        league=str(payload.get("tdsc") or event.league),
        home=event.home,
        away=event.away,
        score=score,
        aams_id=facts["aams_id"] or event.aams_id,
        tournament_id=facts["tournament_id"] or event.tournament_id,
        event_name=facts["event_name"] or event.event_name,
        sport_name=facts["sport_name"] or event.sport_name,
        first_team=facts["first_team"] or event.first_team,
        second_team=facts["second_team"] or event.second_team,
    )
    items, labels = markets_to_items(payload.get("mktWbD"), scored)
    return score, items, labels


def markets_to_items(container: object, event: LiveEvent) -> tuple[list[dict], list[str]]:
    """The items this payload may add, and the names the allowlist refused.

    The name table decides everything: a name that is not written down there is
    refused and reported, whatever the selections look like. That is why a corner
    market or a combined market can never be read as a full time Total.
    """
    found: list[dict] = []
    refused: list[str] = []
    seen: set[str] = set()

    def push_unknown(label: str) -> None:
        if label and label not in seen:
            seen.add(label)
            refused.append(label)

    for market in _market_nodes(container):
        name = str(market.get("mn") or "").strip()
        rules = markets.goldbet_label(event.sport, name)
        if rules is None:
            push_unknown(name or "(empty)")
            continue
        kind, hint, scope = rules
        for line, selections, group_key in _selection_groups(market):
            period = _period_of(hint, selections, group_key)
            if period is None:
                push_unknown(name)
                continue
            group_kind = kind
            if kind == "spread" and event.sport == "Soccer" and _has_draw_selection(selections):
                # A handicap that prices the draw is a European handicap, not a spread.
                group_kind = "european"
            if group_kind == "double":
                rows = _double_rows(selections, push_unknown, name)
            elif group_kind == "dnb":
                rows = _dnb_rows(selections, push_unknown, name)
            elif group_kind == "european":
                rows = _european_rows(line, selections, push_unknown, name)
            elif group_kind in {"home_total", "away_total"}:
                rows = _team_total_rows(group_kind, line, selections, push_unknown, name)
            else:
                rows = _rows_for_group(group_kind, line, selections, push_unknown, name)
            for outcome, odds, pick in rows:
                found.append(_item(event, period, outcome, odds, scope, name, pick))
    return _drop_tennis_collisions(found, event.sport), refused


def _sports_for_ids(sport_ids: tuple[int, ...]) -> set[str]:
    return {
        sport
        for sport_id in sport_ids
        if (sport := _SPORT_BY_SID.get(str(sport_id))) is not None
    }


def _edge_specs(source: "GoldbetLiveSource") -> tuple[tuple[tuple[int, ...], float], ...]:
    specs = []
    for sport, sport_id in (("Soccer", 1), ("Basketball", 2), ("Tennis", 5)):
        if sport not in source.sports:
            continue
        floor = BASKETBALL_OVERVIEW_PAUSE if sport == "Basketball" else source.interval
        specs.append(((sport_id,), floor))
    return tuple(specs)


def _id_groups(source: "GoldbetLiveSource") -> tuple[tuple[tuple[int, ...], float], ...]:
    """The overview loops of one Edge: basketball keeps its own faster cadence."""
    groups = []
    for ids, floor in (
        (BASKETBALL_OVERVIEW_IDS, BASKETBALL_OVERVIEW_PAUSE),
        (OTHER_OVERVIEW_IDS, source.interval),
    ):
        kept = tuple(sport_id for sport_id in ids if _SPORT_BY_SID.get(str(sport_id)) in source.sports)
        if kept:
            groups.append((kept, floor))
    return tuple(groups)


def run_session(
    source: "GoldbetLiveSource",
    session,
    sleep,
    sport_ids: tuple[int, ...] | None = None,
    loop_floor: float | None = None,
    *,
    skip_nav: bool = False,
) -> None:
    if not skip_nav:
        _step(session.goto, HOME_URL)
        if source.stopped():
            return
        while not source.stopped() and not _step(session.goto, LIVE_URL):
            source._stop.wait(1)
    detail_sports = None if sport_ids is None else _sports_for_ids(tuple(sport_ids))
    if sport_ids is None:
        groups = _id_groups(source)
        if not groups:
            return
    else:
        groups = ((tuple(sport_ids), source.interval if loop_floor is None else loop_floor),)
    done = threading.Event()
    pace_key = "*" if detail_sports is None else ",".join(sorted(detail_sports))

    def details() -> None:
        while not source.stopped() and not done.is_set() and not source.session_needs_recover():
            started = time.monotonic()
            jobs = 0
            detail_ok = True
            try:
                jobs = source.refresh_details(session, detail_sports)
            except GoldbetBlocked:
                detail_ok = False
                # A block is answered with a long pause and the smallest batch, so the
                # page is not hammered while it is refusing.
                source.block_detail(key=pace_key)
                source.reopen_live(session)
            except GoldbetSessionDead:
                detail_ok = False
                done.set()
                spent = time.monotonic() - started
                pause = source.detail_pause(spent, jobs, key=pace_key)
                state = source.detail_state(key=pace_key)
                timing = {
                    "loop": "detail",
                    "mode": getattr(source, "fetch_mode", ""),
                    "sports": sorted(detail_sports) if detail_sports else [],
                    "detail_s": round(spent, 3),
                    "detail_jobs": jobs,
                    "detail_ok": detail_ok,
                    "detail_pause_s": round(pause, 3),
                    "detail_batch": state["batch"],
                    "detail_pending": state["pending"],
                    "detail_blocked": state["blocked"],
                }
                timing.update(source.take_detail_diag())
                log_timing(timing)
                return
            except Exception:
                detail_ok = False
                logger.warning("goldbet detail loop failed")
            spent = time.monotonic() - started
            pause = source.detail_pause(spent, jobs, key=pace_key)
            state = source.detail_state(key=pace_key)
            if source.stopped() or done.is_set() or source.session_needs_recover():
                return
            timing = {
                "loop": "detail",
                "mode": getattr(source, "fetch_mode", ""),
                "sports": sorted(detail_sports) if detail_sports else [],
                "detail_s": round(spent, 3),
                "detail_jobs": jobs,
                "detail_ok": detail_ok,
                "detail_pause_s": round(pause, 3),
                "detail_batch": state["batch"],
                "detail_pending": state["pending"],
                "detail_blocked": state["blocked"],
            }
            timing.update(source.take_detail_diag())
            if timing.get("error"):
                timing["detail_ok"] = False
            log_timing(timing)
            if done.wait(pause):
                return

    def overview_loop(sport_ids: tuple[int, ...], loop_floor: float) -> None:
        interval = loop_floor
        while not source.stopped():
            if source.session_needs_recover():
                raise GoldbetSessionDead("recover")
            started = time.monotonic()
            overview_ok = False
            try:
                overview_ok = source.refresh_overview(session, sport_ids)
            except GoldbetBlocked:
                source.reopen_live(session)
                overview_ok = False
            except GoldbetSessionDead:
                raise
            overview_s = time.monotonic() - started
            pause = pause_after(overview_s, interval)
            nxt = next_interval(interval, loop_floor, overview_ok)
            timing = {
                "loop": "overview",
                "mode": getattr(source, "fetch_mode", ""),
                "sports": list(sport_ids),
                "overview_s": round(overview_s, 3),
                "elapsed_s": round(overview_s, 3),
                "sleep_s": round(pause, 3),
                "interval_s": round(interval, 3),
                "next_s": round(nxt, 3),
                "overview_ok": overview_ok,
            }
            timing.update(source.take_overview_diag())
            log_timing(timing)
            logger.info(
                "goldbet interval overview=%.3f sleep=%.3f next=%.3f ok=%s sports=%s",
                overview_s,
                pause,
                nxt,
                overview_ok,
                ",".join(str(sport_id) for sport_id in sport_ids),
            )
            interval = nxt
            if source.stopped():
                return
            if source.session_needs_recover():
                raise GoldbetSessionDead("recover")
            sleep(session, pause)

    def overview_worker(sport_ids: tuple[int, ...], loop_floor: float) -> None:
        try:
            overview_loop(sport_ids, loop_floor)
        except GoldbetSessionDead:
            source.mark_session_dead("recover")

    detail_name = "goldbet-detail" if pace_key == "*" else f"goldbet-detail-{pace_key.lower()}"
    thread = threading.Thread(target=details, name=detail_name, daemon=True)
    workers = [
        threading.Thread(
            target=overview_worker,
            args=group,
            name="goldbet-overview-" + "-".join(str(sport_id) for sport_id in group[0]),
            daemon=True,
        )
        for group in groups[:-1]
    ]
    thread.start()
    for worker in workers:
        worker.start()
    try:
        overview_loop(*groups[-1])
    except GoldbetSessionDead:
        source.mark_session_dead("recover")
        raise
    finally:
        done.set()
        for worker in workers:
            worker.join(timeout=5)
        thread.join(timeout=5)
    if source.session_needs_recover() and not source.stopped():
        raise GoldbetSessionDead("recover")


def _step(action, *args) -> bool:
    try:
        action(*args)
        return True
    except Exception:
        logger.warning("goldbet page action failed")
        return False


def _run_one_edge(source: "GoldbetLiveSource", sport_ids: tuple[int, ...] | None, loop_floor: float | None) -> None:
    """One Edge process reads its sports until the scanner stops."""
    sports = ",".join(sorted(source.sports if sport_ids is None else _sports_for_ids(sport_ids)))
    logger.info("goldbet edge start sports=%s", sports)
    session = None
    try:
        while not source.stopped():
            try:
                if session is None or not session.process_alive():
                    if session is not None:
                        source.clear_session(session)
                        session.close()
                        session = None
                    session = CdpSession(
                        source.proxy,
                        source.ingest_leo,
                        fetch_mode=source.fetch_mode,
                        impersonate=source.impersonate,
                    )
                    session.open()
                else:
                    session.reconnect()
                source.bind_session(session)
                run_session(source, session, source.sleep_with_odds, sport_ids, loop_floor)
            except FileNotFoundError:
                logger.warning("no edge found so goldbet live will not start")
                source.mark_failed()
                return
            except ProxyAuthError as exc:
                logger.warning("could not open the goldbet proxy: %s", exc)
                source.mark_failed()
                return
            except GoldbetSessionDead as exc:
                logger.warning("goldbet session ended (%s), reopening Edge", exc)
                source.mark_failed()
                if session is not None:
                    session.drop_sockets()
                if not source.stopped():
                    source._stop.wait(REOPEN_PAUSE)
            except Exception:
                logger.exception("goldbet collection stopped")
                source.mark_failed()
                if session is not None:
                    session.drop_sockets()
                if not source.stopped():
                    source._stop.wait(REOPEN_PAUSE)
    finally:
        if session is not None:
            source.clear_session(session)
            session.close()


def _run_tls_shared_edge(source: "GoldbetLiveSource") -> None:
    """One Edge for cookies; one overview+detail worker per sport sharing that session."""
    sports = ",".join(sorted(source.sports))
    logger.info("goldbet tls edge start sports=%s", sports)
    session = None
    try:
        while not source.stopped():
            try:
                if session is None or not session.process_alive():
                    if session is not None:
                        source.clear_session(session)
                        session.close()
                        session = None
                    session = CdpSession(
                        source.proxy,
                        source.ingest_leo,
                        fetch_mode=source.fetch_mode,
                        impersonate=source.impersonate,
                    )
                    session.open()
                else:
                    session.reconnect()
                source.bind_session(session)
                _step(session.goto, HOME_URL)
                if source.stopped():
                    return
                while not source.stopped() and not _step(session.goto, LIVE_URL):
                    source._stop.wait(1)
                if source.stopped():
                    return
                specs = _edge_specs(source)
                if not specs:
                    return
                bound = session

                def sport_worker(sport_ids: tuple[int, ...], loop_floor: float) -> None:
                    try:
                        run_session(
                            source,
                            bound,
                            source.sleep_with_odds,
                            sport_ids,
                            loop_floor,
                            skip_nav=True,
                        )
                    except GoldbetSessionDead:
                        source.mark_session_dead("recover")

                workers = [
                    threading.Thread(
                        target=sport_worker,
                        args=(sport_ids, loop_floor),
                        name="goldbet-tls-"
                        + "-".join(str(sport_id) for sport_id in sport_ids),
                        daemon=True,
                    )
                    for sport_ids, loop_floor in specs
                ]
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join()
                if source.session_needs_recover() and not source.stopped():
                    raise GoldbetSessionDead("recover")
            except FileNotFoundError:
                logger.warning("no edge found so goldbet live will not start")
                source.mark_failed()
                return
            except ProxyAuthError as exc:
                logger.warning("could not open the goldbet proxy: %s", exc)
                source.mark_failed()
                return
            except GoldbetSessionDead as exc:
                logger.warning("goldbet session ended (%s), reopening Edge", exc)
                source.mark_failed()
                if session is not None:
                    session.drop_sockets()
                if not source.stopped():
                    source._stop.wait(REOPEN_PAUSE)
            except Exception:
                logger.exception("goldbet collection stopped")
                source.mark_failed()
                if session is not None:
                    session.drop_sockets()
                if not source.stopped():
                    source._stop.wait(REOPEN_PAUSE)
    finally:
        if session is not None:
            source.clear_session(session)
            session.close()


def run_browser(source: "GoldbetLiveSource") -> None:
    """One Edge per sport, or a single Edge when a direct client sends the requests.

    The tls client opens its own connections, so one Edge is enough to keep the
    cookies fresh. Sport overview and detail loops still run as one worker each.
    """
    if source.fetch_mode == FETCH_TLS:
        _run_tls_shared_edge(source)
        return
    specs = _edge_specs(source)
    threads = [
        threading.Thread(
            target=_run_one_edge,
            args=(source, sport_ids, loop_floor),
            name="goldbet-edge-"
            + ("all" if sport_ids is None else "-".join(str(sport_id) for sport_id in sport_ids)),
            daemon=True,
        )
        for sport_ids, loop_floor in specs
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


class ProxyAuthError(Exception):
    pass


class GoldbetBlocked(Exception):
    """Cookies were rejected. Reopen the live page with Edge."""


class GoldbetSessionDead(Exception):
    """Edge CDP is unusable. Drop the run_session loop so Edge is reattached."""


def _session_dead_error(exc: BaseException) -> bool:
    """True when the page socket or Edge process must be opened again."""
    if isinstance(exc, GoldbetSessionDead):
        return True
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, RuntimeError):
        text = str(exc).strip().casefold()
        return text in {"cdp", "cdp page", "closed", "edge exited"} or text.startswith("cdp")
    return False


def _goldbet_blocked(status: int, body: str) -> bool:
    if status == 403:
        return True
    head = body[:400].casefold()
    return "access denied" in head or "edgesuite" in head


def _cookie_header(cookies: list[tuple[str, str]]) -> str:
    return "; ".join(f"{name}={value}" for name, value in cookies)


def _socks_recv(sock: socket.socket, count: int) -> bytes:
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise OSError("socks closed")
        data += chunk
    return data


def _socks5_connect(host: str, port: int, dest_host: str, dest_port: int, username: str, password: str, timeout: float) -> socket.socket:
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        if username or password:
            sock.sendall(b"\x05\x01\x02")
            if _socks_recv(sock, 2) != b"\x05\x02":
                raise OSError("socks auth")
            user = username.encode()
            secret = password.encode()
            sock.sendall(bytes([1, len(user)]) + user + bytes([len(secret)]) + secret)
            if _socks_recv(sock, 2)[1] != 0:
                raise OSError("socks auth")
        else:
            sock.sendall(b"\x05\x01\x00")
            if _socks_recv(sock, 2) != b"\x05\x00":
                raise OSError("socks greeting")
        encoded = dest_host.encode("idna")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(encoded)]) + encoded + struct.pack("!H", dest_port))
        head = _socks_recv(sock, 4)
        if head[1] != 0:
            raise OSError("socks connect")
        kind = head[3]
        if kind == 1:
            _socks_recv(sock, 4)
        elif kind == 3:
            _socks_recv(sock, _socks_recv(sock, 1)[0])
        elif kind == 4:
            _socks_recv(sock, 16)
        _socks_recv(sock, 2)
        return sock
    except Exception:
        sock.close()
        raise


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, proxy_cfg: dict, timeout: float):
        super().__init__(host, timeout=timeout, context=ssl.create_default_context())
        self._proxy_cfg = proxy_cfg

    def connect(self) -> None:
        cfg = self._proxy_cfg
        raw = _socks5_connect(
            cfg["host"],
            int(cfg["port"]),
            self.host,
            443,
            cfg.get("username") or "",
            cfg.get("password") or "",
            self.timeout,
        )
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


def _goldbet_connection(host: str, proxy: str, timeout: float) -> http.client.HTTPSConnection:
    if not proxy or not str(proxy).strip():
        return http.client.HTTPSConnection(host, timeout=timeout, context=ssl.create_default_context())
    cfg = proxy_extension_config(proxy)
    if cfg["scheme"] == "http":
        conn = http.client.HTTPSConnection(cfg["host"], int(cfg["port"]), timeout=timeout, context=ssl.create_default_context())
        tunnel = {}
        if cfg["username"] or cfg["password"]:
            token = base64.b64encode(f"{cfg['username']}:{cfg['password']}".encode()).decode()
            tunnel["Proxy-Authorization"] = f"Basic {token}"
        conn.set_tunnel(host, 443, tunnel)
        return conn
    if cfg["scheme"] == "socks5":
        return _SocksHTTPSConnection(host, cfg, timeout)
    raise OSError("goldbet proxy")


def _goldbet_headers(cookies: list[tuple[str, str]], user_agent: str) -> dict:
    return {
        "accept": "application/json, text/plain, */*",
        "accept-language": "en-US,en;q=0.9",
        "content-type": "application/json",
        "x-acceptconsent": "true",
        "x-brand": "1",
        "x-idcanale": "1",
        "x-verticale": "8",
        "user-agent": user_agent or "surebet-scanner",
        "cookie": _cookie_header(cookies),
    }


def curl_proxy(proxy: str) -> str:
    """curl resolves the host name on the proxy itself only for socks5h."""
    text = (proxy or "").strip()
    scheme, sep, rest = text.partition("://")
    if not sep:
        return text
    if scheme.casefold() == "socks5":
        return "socks5h://" + rest
    return text


def normalize_fetch_mode(value: object) -> str:
    """The mode that decides who sends the api request."""
    text = str(value or "").strip().casefold()
    if text in GOLDBET_FETCH_MODES:
        return text
    if text:
        logger.warning("unknown goldbet fetch mode %r, reading via the browser", value)
    return DEFAULT_GOLDBET_FETCH


_TLS_AVAILABLE: bool | None = None


def tls_available() -> bool:
    """True when curl_cffi can be imported, asked once."""
    global _TLS_AVAILABLE
    if _TLS_AVAILABLE is None:
        try:
            from curl_cffi import requests  # noqa: F401
        except ImportError:
            _TLS_AVAILABLE = False
        else:
            _TLS_AVAILABLE = True
    return _TLS_AVAILABLE


_TLS_POOL_LOCK = threading.Lock()
_TLS_POOLS: dict[tuple[str, str], queue.LifoQueue] = {}
# How many connections one proxy and fingerprint keep warm at the same time. It has
# to cover the detail workers, or a busy round pays a handshake again.
TLS_POOL_SIZE = 16
# The browser asks for compressed answers, so the direct client does too.
TLS_ACCEPT_ENCODING = "gzip, deflate, br"
# How many detail requests one round sends at the same time.
DETAIL_WORKERS = 16
# How long a looked-up address is reused before the name is resolved again.
DNS_TTL = 300.0
_DNS_LOCK = threading.Lock()
_DNS_CACHE: dict[str, tuple[float, tuple[str, ...]]] = {}


def resolve_host(host: str, ttl: float = DNS_TTL) -> tuple[str, ...]:
    """The addresses of a host, kept for a while so a request skips the lookup."""
    if not host:
        return ()
    now = time.monotonic()
    with _DNS_LOCK:
        hit = _DNS_CACHE.get(host)
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        return ()
    addresses = tuple(sorted({str(info[4][0]) for info in infos if info[4]}))
    with _DNS_LOCK:
        _DNS_CACHE[host] = (now, addresses)
    return addresses


def _dns_pin(host: str) -> dict:
    """The curl option that hands an address instead of a name, when that is safe.

    A socks5h proxy resolves the name itself, and this machine answers a name with
    the fake address of its proxy client, so pinning is skipped there: the address
    would be unroutable. curl's own lookup cache is still switched on for the
    direct case, where the name really is resolved here.
    """
    from curl_cffi import CurlOpt

    addresses = resolve_host(host)
    if not addresses:
        return {CurlOpt.DNS_CACHE_TIMEOUT: int(DNS_TTL)}
    return {CurlOpt.RESOLVE: [f"{host}:443:{address}" for address in addresses]}


def _curl_options(proxy: str, host: str) -> dict:
    """The curl options of one session: a pinned address, or curl's own dns cache."""
    from curl_cffi import CurlOpt

    if proxy.casefold().startswith("socks5"):
        # The proxy does the lookup, so there is nothing here to cache or pin.
        return {CurlOpt.DNS_CACHE_TIMEOUT: int(DNS_TTL)}
    return _dns_pin(host)


def _tls_pool(proxy: str, impersonate: str, host: str) -> queue.LifoQueue:
    """The warmed sessions of one proxy, fingerprint and host."""
    key = (proxy, impersonate, host)
    with _TLS_POOL_LOCK:
        pool = _TLS_POOLS.get(key)
        if pool is None:
            pool = queue.LifoQueue(maxsize=TLS_POOL_SIZE)
            _TLS_POOLS[key] = pool
        return pool


def _tls_borrow(pool: queue.LifoQueue, proxy: str, impersonate: str, timeout: float, host: str):
    """A warm session when one is free, otherwise a new one, with the dns options set."""
    from curl_cffi import requests as cffi

    try:
        return pool.get_nowait()
    except queue.Empty:
        options: dict = {"impersonate": impersonate, "timeout": timeout}
        if proxy:
            options["proxy"] = proxy
        options["curl_options"] = _curl_options(proxy, host)
        return cffi.Session(**options)


def _tls_give_back(pool: queue.LifoQueue, session) -> None:
    """Hands the connection back, or closes it when the pool is already full."""
    try:
        pool.put_nowait(session)
    except queue.Full:
        session.close()


def _goldbet_get_tls(
    url: str,
    cookies: list[tuple[str, str]],
    user_agent: str,
    proxy: str,
    timeout: float = 10,
    impersonate: str = DEFAULT_GOLDBET_IMPERSONATE,
) -> tuple[int, str]:
    """One request through curl_cffi, which copies a real browser's TLS and HTTP/2.

    The site answers a plain Python client with 403 while the bytes are identical,
    so the fingerprint is what it reads. The session is reused between requests to
    keep the connection open, and the answer is compressed like the browser's.
    Cookies come from Edge on every call, so the session's own jar is discarded.
    The name is looked up once per TTL and pinned, so the proxy receives an
    address instead of resolving the name on every request.
    """
    host = urlparse(url).hostname or ""
    target = curl_proxy(proxy)
    who = impersonate or DEFAULT_GOLDBET_IMPERSONATE
    pool = _tls_pool(target, who, host)
    session = _tls_borrow(pool, target, who, timeout, host)
    reusable = False
    options: dict = {
        "headers": _goldbet_headers(cookies, user_agent),
        "timeout": timeout,
        "accept_encoding": TLS_ACCEPT_ENCODING,
        "discard_cookies": True,
    }
    try:
        response = session.get(url, **options)
        reusable = True
        return int(response.status_code), response.text
    finally:
        if reusable:
            _tls_give_back(pool, session)
        else:
            session.close()


def _goldbet_get(url: str, cookies: list[tuple[str, str]], user_agent: str, proxy: str, timeout: float = 10) -> tuple[int, str]:
    parsed = urlparse(url)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    headers = _goldbet_headers(cookies, user_agent)
    conn = _goldbet_connection(parsed.hostname or "", proxy, timeout)
    try:
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        body = response.read().decode("utf-8", "replace")
        return response.status, body
    finally:
        conn.close()


def http_overviews(sport_ids, cookies, user_agent: str, proxy: str, get=None, *, on_row=None, issue=None) -> list:
    """Reads the three sports concurrently. One sport's failure does not cancel the rest."""
    fetch = get or _goldbet_get
    ids = list(sport_ids)

    def one(sport_id) -> dict:
        seq = issue(sport_id) if issue else None
        url = _overview_url(str(sport_id))
        try:
            status, body = fetch(url, cookies, user_agent, proxy)
        except Exception as exc:
            row = {
                "id": str(sport_id),
                "ok": False,
                "body": "",
                "status": None,
                "error": _exception_label(exc),
                "via": "tls",
            }
        else:
            if _goldbet_blocked(status, body):
                row = {
                    "id": str(sport_id),
                    "ok": False,
                    "body": body,
                    "blocked": True,
                    "status": status,
                    "error": "blocked",
                    "via": "tls",
                }
            else:
                row = {
                    "id": str(sport_id),
                    "ok": status == 200,
                    "body": body,
                    "status": status,
                    "via": "tls",
                }
                if not row["ok"]:
                    row["error"] = f"http_{status}"
        if seq is not None:
            row["seq"] = seq
        if on_row is not None:
            on_row(row)
        return row

    if len(ids) <= 1:
        rows = [one(ids[0])] if ids else []
    else:
        with ThreadPoolExecutor(max_workers=len(ids)) as pool:
            rows = list(pool.map(one, ids))
    if rows and all(row.get("blocked") for row in rows):
        raise GoldbetBlocked()
    return rows


def http_details(jobs: list[dict], cookies, user_agent: str, proxy: str, get=None) -> list:
    """Reads the events at the same time, so a full round is not a queue of waits."""
    fetch = get or _goldbet_get

    def one(job: dict) -> dict:
        eid = str(job["eid"])
        url = "https://www.goldbet.it/api/sport/live/getDetailsEventLive/" + str(job["sid"]) + "/" + eid
        try:
            status, body = fetch(url, cookies, user_agent, proxy)
        except Exception as exc:
            return {
                "eid": eid,
                "ok": False,
                "body": "",
                "status": None,
                "error": _exception_label(exc),
                "via": "tls",
            }
        if _goldbet_blocked(status, body):
            raise GoldbetBlocked()
        row = {"eid": eid, "ok": status == 200, "body": body, "status": status, "via": "tls"}
        if not row["ok"]:
            row["error"] = f"http_{status}"
        return row

    if len(jobs) <= 1:
        return [one(job) for job in jobs]
    with ThreadPoolExecutor(max_workers=min(DETAIL_WORKERS, len(jobs))) as pool:
        return list(pool.map(one, jobs))


_BACKGROUND = """
importScripts("config.js");

chrome.proxy.settings.set({
  value: {
    mode: "fixed_servers",
    rules: {
      singleProxy: {
        scheme: PROXY_CONFIG.scheme,
        host: PROXY_CONFIG.host,
        port: PROXY_CONFIG.port
      }
    }
  },
  scope: "regular"
});
""".strip()

_AUTH_LISTENER = """
chrome.webRequest.onAuthRequired.addListener(
  (details) => {
    if (!details.isProxy) {
      return {};
    }
    return {
      authCredentials: {
        username: PROXY_CONFIG.username,
        password: PROXY_CONFIG.password
      }
    };
  },
  {urls: ["<all_urls>"]},
  ["blocking"]
);
""".strip()


def chrome_proxy_scheme(scheme: str) -> str:
    folded = (scheme or "http").casefold()
    if folded in {"http", "https"}:
        return "http"
    if folded == "socks5h":
        return "socks5"
    if folded in {"socks5", "socks4"}:
        return folded
    raise ProxyAuthError("unsupported proxy scheme")


def proxy_extension_config(proxy: str) -> dict:
    text = proxy.strip()
    parsed = urlparse(text if "://" in text else f"http://{text}")
    if not parsed.hostname or not parsed.port:
        raise ProxyAuthError("proxy has no port")
    return {
        "scheme": chrome_proxy_scheme(parsed.scheme or "http"),
        "host": parsed.hostname,
        "port": parsed.port,
        "username": unquote(parsed.username) if parsed.username else "",
        "password": unquote(parsed.password) if parsed.password else "",
    }


def write_proxy_extension(proxy: str, folder: Path) -> Path:
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    config = proxy_extension_config(proxy)
    manifest = {
        "manifest_version": 3,
        "name": "Goldbet proxy",
        "version": "1.0",
        "permissions": ["proxy", "webRequest", "webRequestAuthProvider"],
        "host_permissions": ["<all_urls>"],
        "background": {"service_worker": "background.js"},
    }
    script = _BACKGROUND
    if config["username"] or config["password"]:
        script = f"{script}\n\n{_AUTH_LISTENER}\n"
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (folder / "config.js").write_text(
        "const PROXY_CONFIG = " + json.dumps(config, ensure_ascii=False) + ";\n",
        encoding="utf-8",
    )
    (folder / "background.js").write_text(script + "\n", encoding="utf-8")
    return folder


def edge_launch_args(
    port: int,
    cache_root: Path,
    profile: Path,
    extension_dir: Path | None = None,
) -> list[str]:
    """Edge launch arguments. The profile is one temporary directory."""
    root = Path(cache_root)
    args = [
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        f"--explicitly-allowed-ports={port + 2}",
    ]
    if extension_dir is None:
        args.append("--bwsi")
    args.extend(
        [
            "--no-first-run",
            f"--media-cache-dir={root / 'Data' / 'media'}",
            f"--disk-cache-dir={root / 'Data' / 'cache'}",
            "--disable-default-apps",
            "--no-default-browser-check",
            "--disable-breakpad",
            "--disable-features=DisableLoadExtensionCommandLineSwitch",
            "--window-size=1500,900",
            f"--user-data-dir={Path(profile)}",
        ]
    )
    if extension_dir is not None:
        folder = str(Path(extension_dir))
        args.append(f"--disable-extensions-except={folder}")
        args.append(f"--load-extension={folder}")
    return args


def _browser_from_file(name: str) -> Path | None:
    path = Path.cwd() / name
    if not path.is_file():
        return None
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    if not lines:
        return None
    candidate = Path(lines[0].strip().strip('"'))
    return candidate if candidate.is_file() else None


def find_edge() -> Path | None:
    for name in ("Edge.txt", "chromePath.txt"):
        found = _browser_from_file(name)
        if found is not None:
            return found
    candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    for path in candidates:
        if path.is_file():
            return path
    found = shutil.which("msedge")
    return Path(found) if found else None


def leo_payload(body: str) -> dict | None:
    """JSON object that carries a ``leo`` list, or ``None``."""
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, TypeError):
        return None
    if isinstance(payload, dict) and isinstance(payload.get("leo"), list):
        return payload
    return None


def pause_after(elapsed: float, interval: float) -> float:
    """Subtracts the time already spent on this request from the target interval."""
    if interval <= 0:
        return 0.0
    remaining = interval - elapsed
    if remaining <= 0:
        return 0.0
    return remaining


def next_interval(current: float, floor: float, overview_ok: bool) -> float:
    """Grows the interval when the overview fails and restores it on success."""
    floor = max(0.0, floor)
    current = max(0.0, current)
    if not overview_ok:
        base = current if current > 0 else max(floor, 1.0)
        return min(INTERVAL_MAX, base * 2)
    if current <= floor:
        return floor
    return max(floor, (current + floor) / 2)


def log_timing(row: dict) -> None:
    """Keeps only one cycle's measurements. The odds body is not included."""
    if not OLD_LOGS_ENABLED:
        return
    record = {"ts": datetime.now(timezone.utc).isoformat(), **row}
    _timing_file_logger().info(json.dumps(record, ensure_ascii=False))


def _timing_file_logger() -> logging.Logger:
    global _timing_logger
    with _timing_lock:
        if _timing_logger is not None:
            return _timing_logger
        TIMING_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        raw = logging.getLogger("surebet.goldbet.timing")
        raw.setLevel(logging.INFO)
        raw.propagate = False
        handler = logging.FileHandler(TIMING_LOG_PATH, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        raw.addHandler(handler)
        _timing_logger = raw
        return raw


def _reset_timing_logger() -> None:
    global _timing_logger
    with _timing_lock:
        if _timing_logger is None:
            return
        for handler in list(_timing_logger.handlers):
            handler.close()
            _timing_logger.removeHandler(handler)
        _timing_logger = None


def _compact_raw_body(kind: str, body: object) -> object:
    """Keeps goldbet.log small: success payloads store counts, not the full leo/detail JSON.

    Miss rows (leo-miss / detail-miss) and other kinds stay as given. A full dump of
    every overview made the log grow past a gigabyte in one evening.
    """
    if kind not in {"leo", "detail"} or not isinstance(body, dict):
        return body
    if body.get("error"):
        return body
    if kind == "leo":
        leo = body.get("leo")
        return {"ok": True, "leo_events": len(leo) if isinstance(leo, list) else 0}
    keys = sorted(str(key) for key in body.keys())
    return {"ok": True, "keys": keys[:16], "key_count": len(keys)}


def log_raw(kind: str, body: object, *, url: str = "", status: int | None = None) -> None:
    """Passes the received Goldbet body to another thread. Proxy and cookies are not included."""
    if not OLD_LOGS_ENABLED:
        return
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "kind": kind,
        "url": url,
        "status": status,
        "body": _compact_raw_body(kind, body),
    }
    _ensure_raw_thread()
    try:
        _raw_queue.put_nowait(record)
    except queue.Full:
        return


_overview_log_lock = threading.Lock()


def _overview_log_path() -> Path:
    return RAW_LOG_PATH.with_name("goldbet-overview.txt")


def _overview_text(value: object) -> str:
    return str(value or "").replace("|", "/").replace("\r", " ").replace("\n", " ").strip()


def log_overview_events(events, when: datetime) -> None:
    """Writes only newly added overview events as time | sport | home vs away."""
    rows = [
        (when, event.sport, event.home, event.away)
        for event in events
    ]
    append_event_log(_overview_log_path(), rows)


_detail_log_lock = threading.Lock()


def _detail_log_path() -> Path:
    return RAW_LOG_PATH.with_name("goldbet-detail.txt")


def _detail_quote_lines(payload: dict, quotes, labels) -> tuple[int, list[str]]:
    raw = payload.get("mktWbD")
    raw_nodes = _market_nodes(raw)
    raw_groups: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    for market in raw_nodes:
        name = str(market.get("mn") or "").strip() or "(empty)"
        for line, selections, group_key in _selection_groups(market):
            period = _period_from_labels(selections, group_key) or "-"
            for row in selections:
                side = str(row.get("sn") or "").strip()
                odds = _odds_text(row.get("ov"))
                if not side or odds is None:
                    continue
                line_text = line_token(line) if line is not None else "-"
                raw_groups.setdefault((name, period), []).append((line_text, side, odds))
    lines = [f"RAW_COUNT | markets={len(raw_nodes)}"]
    for (name, period), rows in sorted(raw_groups.items()):
        parts = [f"{line} {side}({odds})" for line, side, odds in rows]
        lines.append(f"RAW | {_overview_text(name)}({period}) | " + " | ".join(parts))

    parsed: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    for quote in quotes:
        raw_name = quote.goldbet.mark_name if quote.goldbet is not None else ""
        name = raw_name or quote.market
        line_text = line_token(quote.line) if quote.line is not None else "-"
        parsed.setdefault((name, quote.period), []).append(
            (line_text, quote.side, format(quote.odds, "f"))
        )
    lines.append(f"PARSED_COUNT | markets={len(parsed)}")
    for (name, period), rows in sorted(parsed.items()):
        parts = [f"{line} {side}({odds})" for line, side, odds in rows]
        lines.append(f"PARSED | {_overview_text(name)}({period}) | " + " | ".join(parts))
    for label in labels:
        lines.append(f"REFUSED | {_overview_text(label)}")
    return len(raw_nodes), lines


def log_detail_batch(call_no: int, requested_at: datetime, entries, deadline: float) -> None:
    rows = [f"=== [{call_no}] {requested_at.strftime('%H:%M:%S')} ==="]
    for index, item in enumerate(entries, start=1):
        elapsed, sport, home, away, markets, raw_count, detail_lines = item
        if markets is None:
            shown = "ERROR"
        else:
            shown = f"parsed={markets} raw={raw_count if raw_count is not None else '-'}"
        rows.append(
            f"{index}. +{elapsed:.3f}s | {_overview_text(sport)} | "
            f"{_overview_text(home)} vs {_overview_text(away)} | {shown}"
        )
        for line in detail_lines:
            rows.append(f"   {line}")
    rows.append(f"=== 마감 +{deadline:.3f}s ===")
    path = _detail_log_path()
    with _detail_log_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(rows) + "\n\n")


def _exception_label(exc: BaseException) -> str:
    name = type(exc).__name__
    text = str(exc).strip()
    if not text:
        return name
    return f"{name}: {text[:120]}"


def log_fetch_miss(
    kind: str,
    *,
    url: str = "",
    status: int | None = None,
    error: str | None = None,
    blocked: bool = False,
    **extra,
) -> None:
    """Writes a compact goldbet.log row when overview/detail did not yield a usable body.

    Success still goes through log_raw with the full payload. Misses used to leave no
    status at all, so a TLS hang or non-200 could not be told from a quiet book.
    """
    body = {"error": error or "request_failed", **extra}
    if blocked:
        body["blocked"] = True
    log_raw(kind, body, url=url, status=status)


def flush_raw_log(timeout: float = 5) -> bool:
    """Drains the queue before tests read the file."""
    with _raw_thread_lock:
        thread = _raw_thread
    if thread is None or not thread.is_alive():
        return True
    done = threading.Event()
    _raw_queue.put(("flush", done))
    return done.wait(timeout)


def _ensure_raw_thread() -> None:
    global _raw_thread
    with _raw_thread_lock:
        if _raw_thread is not None and _raw_thread.is_alive():
            return
        _raw_thread = threading.Thread(target=_raw_worker, name="goldbet-raw-log", daemon=True)
        _raw_thread.start()


def _raw_worker() -> None:
    while True:
        item = _raw_queue.get()
        if item is None:
            return
        if isinstance(item, tuple) and item and item[0] == "flush":
            item[1].set()
            continue
        try:
            line = json.dumps(item, ensure_ascii=False, default=str)
            _raw_file_logger().info(line)
        except Exception:
            logger.warning("goldbet raw log failed")


def _raw_file_logger() -> logging.Logger:
    global _raw_logger
    with _raw_lock:
        if _raw_logger is not None:
            return _raw_logger
        RAW_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        raw = logging.getLogger("surebet.goldbet.raw")
        raw.setLevel(logging.INFO)
        raw.propagate = False
        handler = logging.FileHandler(RAW_LOG_PATH, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        raw.addHandler(handler)
        _raw_logger = raw
        return raw


def _reset_raw_logger() -> None:
    global _raw_logger, _raw_thread
    with _raw_thread_lock:
        thread = _raw_thread
        _raw_thread = None
    if thread is not None and thread.is_alive():
        _raw_queue.put(None)
        thread.join(timeout=5)
    while True:
        try:
            _raw_queue.get_nowait()
        except queue.Empty:
            break
    with _raw_lock:
        if _raw_logger is None:
            return
        for handler in list(_raw_logger.handlers):
            handler.close()
            _raw_logger.removeHandler(handler)
        _raw_logger = None


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _get_json(port: int, path: str) -> object:
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
    with urllib.request.urlopen(request, timeout=2) as response:
        return json.loads(response.read().decode("utf-8"))


class CdpConnection:
    """One DevTools websocket. ``call`` sends a command and waits for its result."""

    def __init__(self, ws_url: str):
        self._sock, self._buffer = _open_websocket(ws_url)
        self._write = threading.Lock()
        self._wait = threading.Condition()
        self._pending: dict[int, dict] = {}
        self._next = 0
        self._dom_lock = threading.Lock()
        self._dom_count = 0
        self._events: queue.Queue = queue.Queue()
        self.on_event = None
        self._closed = False
        self._reader = threading.Thread(target=self._read_loop, name="goldbet-cdp", daemon=True)
        self._worker = threading.Thread(target=self._event_loop, name="goldbet-cdp-events", daemon=True)
        self._reader.start()
        self._worker.start()

    @property
    def dom_count(self) -> int:
        with self._dom_lock:
            return self._dom_count

    def call(self, method: str, params: dict | None = None, timeout: float = 20) -> dict:
        with self._wait:
            self._next += 1
            message_id = self._next
            slot = {"ready": False, "result": None, "error": None}
            self._pending[message_id] = slot
        payload = {"id": message_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._send_text(json.dumps(payload))
        deadline = time.monotonic() + timeout
        with self._wait:
            while not slot["ready"]:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._pending.pop(message_id, None)
                    raise TimeoutError(method)
                self._wait.wait(remaining)
        if slot["error"] is not None:
            raise RuntimeError(str(slot["error"]))
        result = slot["result"]
        return result if isinstance(result, dict) else {}

    def close(self) -> None:
        self._closed = True
        self._events.put(None)
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass
        with self._wait:
            for slot in self._pending.values():
                slot["error"] = "closed"
                slot["ready"] = True
            self._wait.notify_all()

    def _send_text(self, text: str) -> None:
        data = text.encode("utf-8")
        header = bytearray([0x81])
        size = len(data)
        if size < 126:
            header.append(0x80 | size)
        elif size < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", size))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", size))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(data))
        with self._write:
            self._sock.sendall(bytes(header) + masked)

    def _recv_exact(self, size: int) -> bytes:
        while len(self._buffer) < size:
            chunk = self._sock.recv(max(4096, size - len(self._buffer)))
            if not chunk:
                raise ConnectionError("closed")
            self._buffer += chunk
        data = self._buffer[:size]
        self._buffer = self._buffer[size:]
        return data

    def _read_frame(self) -> tuple[int, int, bytes]:
        header = self._recv_exact(2)
        fin = header[0] & 0x80
        opcode = header[0] & 0x0F
        length = header[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        mask = self._recv_exact(4) if header[1] & 0x80 else b""
        payload = self._recv_exact(length) if length else b""
        if mask:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        return fin, opcode, payload

    def _read_loop(self) -> None:
        try:
            while not self._closed:
                pieces = []
                opcode = 0
                while True:
                    fin, frame_opcode, payload = self._read_frame()
                    if frame_opcode == 8:
                        return
                    if frame_opcode == 9:
                        self._send_pong(payload)
                        continue
                    if frame_opcode == 10:
                        continue
                    if frame_opcode in {0, 1}:
                        if frame_opcode == 1:
                            opcode = 1
                        pieces.append(payload)
                        if fin:
                            break
                if opcode == 1 and pieces:
                    self._dispatch(b"".join(pieces).decode("utf-8", "replace"))
        except Exception:
            if not self._closed:
                self.close()

    def _send_pong(self, payload: bytes) -> None:
        header = bytearray([0x8A])
        size = len(payload)
        if size < 126:
            header.append(0x80 | size)
        else:
            return
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        with self._write:
            try:
                self._sock.sendall(bytes(header) + masked)
            except OSError:
                pass

    def _dispatch(self, text: str) -> None:
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            return
        if "id" in message:
            with self._wait:
                slot = self._pending.get(message["id"])
                if slot is not None:
                    if "error" in message:
                        slot["error"] = message["error"]
                    else:
                        slot["result"] = message.get("result")
                    slot["ready"] = True
                    self._wait.notify_all()
            return
        method = message.get("method")
        if not method:
            return
        if method == "Page.domContentEventFired":
            with self._dom_lock:
                self._dom_count += 1
        self._events.put((method, message.get("params") or {}))

    def _event_loop(self) -> None:
        while True:
            item = self._events.get()
            if item is None:
                return
            handler = self.on_event
            if handler is None:
                continue
            try:
                handler(*item)
            except Exception:
                logger.warning("goldbet page action failed")


def _open_websocket(ws_url: str) -> tuple[socket.socket, bytes]:
    parsed = urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    sock = socket.create_connection((host, port), timeout=10)
    key = base64.b64encode(os.urandom(16)).decode()
    request = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n"
    )
    sock.sendall(request.encode("ascii"))
    response = b""
    while b"\r\n\r\n" not in response:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("websocket handshake")
        response += chunk
    head, _, extra = response.partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0]
    if b" 101 " not in status:
        raise ConnectionError(status.decode("utf-8", "replace"))
    sock.settimeout(None)
    return sock, extra


def _json_response(params: dict) -> bool:
    response = params.get("response") or {}
    if "json" in str(response.get("mimeType") or "").casefold():
        return True
    headers = response.get("headers") or {}
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).casefold() == "content-type" and "json" in str(value).casefold():
                return True
    return False


class CdpSession:
    def __init__(
        self,
        proxy: str,
        on_leo,
        fetch_mode: str = DEFAULT_GOLDBET_FETCH,
        impersonate: str = DEFAULT_GOLDBET_IMPERSONATE,
    ):
        self.proxy = proxy
        self._on_leo = on_leo
        # "browser" reads the api through the page itself, "tls" sends the same
        # request from Python with a browser fingerprint and falls back to the page.
        self.fetch_mode = normalize_fetch_mode(fetch_mode)
        self.impersonate = impersonate or DEFAULT_GOLDBET_IMPERSONATE
        self._proc: subprocess.Popen | None = None
        self._port: int | None = None
        self._browser: CdpConnection | None = None
        self._page: CdpConnection | None = None
        self._extension_dir: Path | None = None
        self._cookies: list[tuple[str, str]] | None = None
        self._user_agent = ""
        # True once the direct client is refused, so the page is used for the rest
        # of the session instead of asking again on every call.
        self._http_down = False
        # Last tls_skip reason already written to goldbet.log (avoid per-cycle spam).
        self._tls_skip_logged: str | None = None
        self._page_lock = threading.Lock()

    def open(self) -> None:
        edge = find_edge()
        if edge is None:
            raise FileNotFoundError("msedge")
        self._extension_dir = self._prepare_extension()
        self._start_edge(edge)

    def _prepare_extension(self) -> Path | None:
        if not self.proxy:
            return None
        folder = Path(tempfile.mkdtemp(prefix="goldbet-proxy-"))
        try:
            write_proxy_extension(self.proxy, folder)
        except Exception:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return folder

    def process_alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def reconnect(self) -> None:
        """Reopens only the socket to a page of the same Edge process."""
        self.drop_sockets()
        port = self._port
        if port is None or not self.process_alive():
            raise RuntimeError("edge exited")
        self._attach(port)

    def _start_edge(self, edge: Path) -> None:
        port = _free_port()
        self._port = port
        cache_root = Path.cwd() / "Chrome_data" / "BetDev"
        for folder in (
            cache_root / "Data" / "media",
            cache_root / "Data" / "cache",
        ):
            folder.mkdir(parents=True, exist_ok=True)
        profile = Path(tempfile.gettempdir()) / f"chrome-profile-{uuid.uuid4()}"
        profile.mkdir(parents=True, exist_ok=True)
        command = [str(edge), *edge_launch_args(port, cache_root, profile, self._extension_dir)]
        self._proc = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._attach(port)

    def _attach(self, port: int) -> None:
        page_url = _page_socket(port, self._proc)
        version = _get_json(port, "/json/version")
        browser_url = version.get("webSocketDebuggerUrl") if isinstance(version, dict) else None
        if not browser_url:
            raise RuntimeError("cdp")
        self._browser = CdpConnection(browser_url)
        self._page = CdpConnection(page_url)
        self._read_brands()
        created = self._browser.call("Target.createTarget", {"url": "about:blank"})
        target_id = str(created.get("targetId") or "")
        if not target_id:
            raise RuntimeError("cdp page")
        self._close_other_targets(port, target_id)
        blank_url = _target_socket(port, target_id, self._proc)
        self._page.close()
        self._page = CdpConnection(blank_url)
        self._page.on_event = self._on_cdp_event
        self._page.call("DOM.enable")
        self._page.call("Network.enable")
        self._page.call("Page.enable")
        self._page.call("Console.enable")
        self._browser.call("Target.setDiscoverTargets", {"discover": True})
        self.goto(HOME_URL)

    def _read_brands(self) -> None:
        if self._brand_value() is None:
            time.sleep(2)
            self._brand_value()

    def _brand_value(self):
        try:
            return self._evaluate(
                "JSON.stringify(window.navigator.userAgentData && window.navigator.userAgentData.brands)"
            )
        except Exception:
            return None

    def _close_other_targets(self, port: int, target_id: str) -> None:
        browser = self._browser
        if browser is None:
            raise RuntimeError("cdp")
        targets = _get_json(port, "/json/list")
        if not isinstance(targets, list):
            return
        for item in targets:
            if not isinstance(item, dict):
                continue
            other = str(item.get("id") or "")
            if item.get("type") != "page" or not other or other == target_id:
                continue
            try:
                browser.call("Target.closeTarget", {"targetId": other})
            except RuntimeError:
                continue

    def clear_cookies(self) -> None:
        self._cookies = None
        self._user_agent = ""
        self._http_down = False
        self._tls_skip_logged = None

    def goto(self, url: str) -> None:
        with self._page_lock:
            self.clear_cookies()
            page = self._require_page()
            before = page.dom_count
            page.call("Page.navigate", {"url": url}, timeout=20)
            deadline = time.monotonic() + 20
            while page.dom_count == before:
                if time.monotonic() >= deadline:
                    raise TimeoutError("domContentEventFired")
                time.sleep(0.05)

    def click_stars(self) -> None:
        self._evaluate(CLICK_STARS)

    def click_preferiti(self) -> None:
        self._evaluate(CLICK_PREFERITI)

    def fetch_overviews(self, sport_ids: tuple[int, ...] | list[int], on_row=None, issue=None) -> list:
        skip = self._tls_skip_reason()
        if skip is None:
            cookies, agent = self._copy_auth()
            if cookies:
                try:
                    rows = http_overviews(
                        sport_ids,
                        cookies,
                        agent,
                        self.proxy,
                        get=self._direct_get(),
                        on_row=on_row,
                        issue=issue,
                    )
                except GoldbetBlocked:
                    self._mark_direct_down("blocked")
                except Exception as error:
                    self._mark_direct_down(error)
                else:
                    self._tls_skip_logged = None
                    if not rows or any(row.get("ok") for row in rows if isinstance(row, dict)):
                        return rows
                    self._mark_direct_down("no sport answered")
            else:
                self._note_tls_skip("no_cookies", sport_ids=list(sport_ids))
        elif skip != "mode":
            self._note_tls_skip(skip, sport_ids=list(sport_ids))
        with self._page_lock:
            expression = f"({FETCH_OVERVIEWS})({json.dumps(list(sport_ids))})"
            try:
                value = self._evaluate(expression, await_promise=True)
            except Exception as error:
                log_fetch_miss(
                    "leo-miss",
                    error=_exception_label(error),
                    via="page",
                    sport_ids=list(sport_ids),
                )
                raise
            rows = value if isinstance(value, list) else []
        for row in rows:
            if isinstance(row, dict):
                row.setdefault("via", "page")
        if on_row is not None:
            for row in rows:
                if isinstance(row, dict) and issue is not None and row.get("seq") is None:
                    row["seq"] = issue(row.get("id"))
                on_row(row)
        return rows

    def fetch_details(self, jobs: list[dict]) -> list:
        skip = self._tls_skip_reason()
        if skip is None:
            cookies, agent = self._copy_auth()
            if cookies:
                try:
                    rows = http_details(jobs, cookies, agent, self.proxy, get=self._direct_get())
                except GoldbetBlocked:
                    self._mark_direct_down("blocked")
                except Exception as error:
                    self._mark_direct_down(error)
                else:
                    self._tls_skip_logged = None
                    return rows
            else:
                self._note_tls_skip("no_cookies", jobs=len(jobs))
        elif skip != "mode":
            self._note_tls_skip(skip, jobs=len(jobs))
        with self._page_lock:
            expression = f"({FETCH_DETAILS})({json.dumps(jobs)})"
            try:
                value = self._evaluate(expression, await_promise=True)
            except Exception as error:
                log_fetch_miss(
                    "detail-miss",
                    error=_exception_label(error),
                    via="page",
                    jobs=len(jobs),
                )
                raise
            rows = value if isinstance(value, list) else []
        for row in rows:
            if isinstance(row, dict):
                row.setdefault("via", "page")
        return rows

    def _tls_skip_reason(self) -> str | None:
        """Why TLS cannot run this call, or None when the direct client may be used."""
        if self.fetch_mode != FETCH_TLS:
            return "mode"
        if self._http_down:
            return "http_down"
        if not tls_available():
            return "no_curl"
        return None

    def _note_tls_skip(self, reason: str, **extra) -> None:
        """Records once per sticky reason that tls mode fell through to the page."""
        if self._tls_skip_logged == reason:
            return
        self._tls_skip_logged = reason
        log_fetch_miss("leo-miss", error=f"tls_skip:{reason}", via="tls", **extra)
        logger.warning("goldbet tls skipped (%s), reading via the browser", reason)

    def _direct_down(self) -> bool:
        """True when the page has to send the request."""
        return self._tls_skip_reason() is not None

    def _direct_get(self):
        """The direct client http_overviews and http_details use."""
        return partial(_goldbet_get_tls, impersonate=self.impersonate)

    def _mark_direct_down(self, reason: object) -> None:
        self._http_down = True
        self._tls_skip_logged = None
        label = _exception_label(reason) if isinstance(reason, BaseException) else str(reason)
        log_fetch_miss("leo-miss", error=f"tls_down:{label}", via="tls")
        logger.warning("goldbet tls request failed (%s), reading again via the browser", reason)

    def _copy_auth(self) -> tuple[list[tuple[str, str]], str]:
        with self._page_lock:
            return self._session_auth()

    def _fetch_http(self, load):
        if self._direct_down():
            return None
        cookies, agent = self._session_auth()
        if not cookies:
            return None
        try:
            return load(cookies, agent)
        except Exception as error:
            self._mark_direct_down(error)
            return None

    def _session_auth(self) -> tuple[list[tuple[str, str]], str]:
        # An empty jar must not be cached: page fetch can still work via credentials
        # while Network.getCookies is briefly empty, and tls would then stay skipped.
        if self._cookies is None:
            found = self._read_cookie_pairs()
            if found:
                self._cookies = found
        if not self._user_agent:
            try:
                agent = self._evaluate("navigator.userAgent")
            except Exception:
                agent = ""
            if isinstance(agent, str):
                self._user_agent = agent
        cookies = list(self._cookies) if self._cookies is not None else []
        return cookies, self._user_agent

    def _read_cookie_pairs(self) -> list[tuple[str, str]]:
        result = self._require_page().call("Network.getCookies", {"urls": [HOME_URL, LIVE_URL]})
        found: list[tuple[str, str]] = []
        seen: set[str] = set()
        for row in result.get("cookies") or []:
            if not isinstance(row, dict):
                continue
            name = row.get("name")
            if not name or name in seen:
                continue
            seen.add(str(name))
            found.append((str(name), str(row.get("value") or "")))
        return found

    def drop_sockets(self) -> None:
        page = self._page
        self._page = None
        if page is not None:
            page.close()
        browser = self._browser
        self._browser = None
        if browser is not None:
            browser.close()

    def close(self) -> None:
        self.drop_sockets()
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if self._extension_dir is not None:
            shutil.rmtree(self._extension_dir, ignore_errors=True)
            self._extension_dir = None

    def _require_page(self) -> CdpConnection:
        if self._page is None:
            raise RuntimeError("cdp")
        return self._page

    def _evaluate(self, expression: str, await_promise: bool = False):
        result = self._require_page().call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=20,
        )
        if result.get("exceptionDetails"):
            raise RuntimeError("evaluate")
        remote = result.get("result") or {}
        if remote.get("subtype") == "error":
            raise RuntimeError(remote.get("description") or "evaluate")
        return remote.get("value")

    def _on_cdp_event(self, method: str, params: dict) -> None:
        if method != "Network.responseReceived" or not _json_response(params):
            return
        response = params.get("response") or {}
        if _already_fetched(str(response.get("url") or "")):
            return
        request_id = params.get("requestId")
        page = self._page
        if not request_id or page is None:
            return
        try:
            result = page.call("Network.getResponseBody", {"requestId": request_id}, timeout=10)
            body = result.get("body") or ""
            if result.get("base64Encoded"):
                body = base64.b64decode(body).decode("utf-8", "replace")
        except Exception:
            return
        payload = leo_payload(body)
        if payload is not None:
            response = params.get("response") or {}
            status = response.get("status")
            log_raw(
                "leo",
                payload,
                url=str(response.get("url") or ""),
                status=status if isinstance(status, int) else None,
            )
            self._on_leo(payload)


def _already_fetched(url: str) -> bool:
    return "getOverviewLive" in url or "getDetailsEventLive" in url


def _overview_url(sport_id: str) -> str:
    return (
        "https://www.goldbet.it/api/sport/live/getOverviewLive"
        f"?idDiscipline={sport_id}&idTab=0&isFromUser=false"
    )


def _detail_url(sid: object, eid: object) -> str:
    return "https://www.goldbet.it/api/sport/live/getDetailsEventLive/" + str(sid) + "/" + str(eid)


def _row_status(row: dict) -> int | None:
    status = row.get("status")
    if isinstance(status, bool):
        return None
    if isinstance(status, int):
        return status
    if isinstance(status, float) and status.is_integer():
        return int(status)
    if isinstance(status, str) and status.isdigit():
        return int(status)
    return None


def _has_spread(items: list[dict]) -> bool:
    for item in items:
        head = str(item.get("outcome") or "").split(" ", 1)[0].casefold()
        if head in {"home", "away"}:
            return True
    return False


def _has_money_pair(items: list[dict], period: str) -> bool:
    sides = {
        str(item.get("outcome") or "")
        for item in items
        if str(item.get("period") or "") == period and str(item.get("outcome") or "") in {"1", "2"}
    }
    return sides == {"1", "2"}


def _needed_keys(sport: str) -> frozenset[tuple[str, str]]:
    """The markets and periods the boards may hold for a sport, read from one table."""
    return markets.ALLOWED.get(sport, frozenset())


def _present_keys(event, now: datetime) -> frozenset[tuple[str, str]]:
    """The markets and periods this event already carries, read once per payload."""
    stamp = (id(event.list_items), len(event.detail_items or ()))
    if event.keys_stamp == stamp:
        return event.keys_present
    items = _merge_quote_items(event.list_items, event.detail_items)
    parsed = parse_goldbet({"ok": True, "items": items}, now)
    keys = frozenset((quote.market, quote.period) for quote in parsed.quotes)
    event.keys_stamp = stamp
    event.keys_present = keys
    return keys


def _missing_keys(event, now: datetime) -> frozenset[tuple[str, str]]:
    """Which market the boards want this event still lacks."""
    present = _present_keys(event, now)
    return frozenset(key for key in _needed_keys(event.sport) if key not in present)


def _detail_done_age(event) -> float:
    """How long a complete event waits before its detail odds are refreshed."""
    sport = getattr(event, "sport", "") or ""
    return float(DETAIL_DONE_BY_SPORT.get(sport, DETAIL_DONE))


def _detail_age(event) -> float:
    """How long to wait before asking this event again."""
    if event.detail_at is None:
        return 0.0
    if not event.missing:
        return _detail_done_age(event)
    return min(DETAIL_MISS_CAP, DETAIL_OPEN * (2 ** min(event.detail_misses, 3)))


def _needs_detail(event, now: datetime) -> bool:
    """Whether a detail request should run for this event.

    Missing markets are always asked for (after the open wait). Complete events are
    asked again on a sport cadence: basketball and tennis totals only arrive on the
    detail payload, and their prices go stale within a second or two if the loop
    stops once every ALLOWED market is present.
    """
    missing = _missing_keys(event, now)
    event.missing = missing
    if event.detail_at is None:
        return bool(missing)
    if (now - event.detail_at).total_seconds() < _detail_age(event):
        return False
    return True


def _quote_key(item: dict) -> tuple:
    outcome = str(item.get("outcome") or "")
    period = str(item.get("period") or "")
    raw_id = str(item.get("raw_id") or "")
    if outcome in {"1", "X", "2"}:
        return (raw_id, period, "money", outcome)
    if outcome in {"1X", "X2", "12"}:
        return (raw_id, period, "double", outcome)
    scope = str((item.get("extra") or {}).get("lineScope") or "")
    return (raw_id, period, _family(outcome), _abs_line(outcome), scope)


def _board_quote_key(quote) -> tuple:
    """Identity used to keep an unchanged Goldbet price's received_at."""
    return (
        quote.source_event_id,
        quote.period,
        quote.market,
        quote.side,
        line_token(quote.line),
    )


def _merge_quote_items(list_items: list[dict], detail_items: list[dict] | None) -> list[dict]:
    if not detail_items:
        return list(list_items)
    covered = {_quote_key(item) for item in list_items}
    merged = list(list_items)
    for item in detail_items:
        if _quote_key(item) in covered:
            continue
        merged.append(item)
    return merged


def _page_socket(port: int, proc: subprocess.Popen | None = None) -> str:
    deadline = time.monotonic() + 15
    version = None
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError("edge exited")
        try:
            version = _get_json(port, "/json/version")
            break
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
            time.sleep(0.1)
    if not isinstance(version, dict) or not version.get("webSocketDebuggerUrl"):
        raise TimeoutError("cdp")
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError("edge exited")
        try:
            targets = _get_json(port, "/json/list")
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
            time.sleep(0.1)
            continue
        found = _page_target(targets)
        if found:
            return found
        time.sleep(0.1)
    raise TimeoutError("cdp page")


def _target_socket(port: int, target_id: str, proc: subprocess.Popen | None = None) -> str:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError("edge exited")
        try:
            targets = _get_json(port, "/json/list")
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
            time.sleep(0.1)
            continue
        if isinstance(targets, list):
            for item in targets:
                if (
                    isinstance(item, dict)
                    and item.get("id") == target_id
                    and item.get("webSocketDebuggerUrl")
                ):
                    return item["webSocketDebuggerUrl"]
        time.sleep(0.1)
    raise TimeoutError("cdp page")


def _page_target(targets: object) -> str | None:
    if not isinstance(targets, list):
        return None
    found = None
    for item in targets:
        if isinstance(item, dict) and item.get("type") == "page" and item.get("webSocketDebuggerUrl"):
            found = item["webSocketDebuggerUrl"]
    return found


class GoldbetLiveSource:
    book = "goldbet"

    def __init__(
        self,
        proxy: str = "",
        sports: tuple[str, ...] = SPORTS,
        runner=None,
        now=None,
        interval: float = OVERVIEW_PAUSE,
        fetch_mode: str = DEFAULT_GOLDBET_FETCH,
        impersonate: str = DEFAULT_GOLDBET_IMPERSONATE,
    ):
        self.proxy = proxy
        self.sports = sports
        self.interval = max(0.0, float(interval))
        self.fetch_mode = normalize_fetch_mode(fetch_mode)
        self.impersonate = impersonate or DEFAULT_GOLDBET_IMPERSONATE
        self._matched_ids: set[str] = set()
        self._wanted_ids: set[str] = set()
        self._detail_ids: set[str] = set()
        self._detail_queue: deque[str] = deque()
        self._detail_inflight: set[str] = set()
        self._detail_slots = threading.Semaphore(DETAIL_BATCH)
        self._detail_registry_active = False
        self._detail_call_no = 0
        self._detail_batch_by: dict[str, int] = {}
        self._detail_blocked_until_by: dict[str, datetime | None] = {}
        self._detail_pending_by: dict[str, int] = {}
        self._reopen_lock = threading.Lock()
        self._runner = runner or run_browser
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._events: dict[str, LiveEvent] = {}
        self._overview_logged: set[tuple[str, str]] = set()
        self._overview_misses: dict[str, dict[str, int]] = {}
        self._spread_cursor: dict[str, int] = {}
        self._items: list[dict] | None = None
        self._success_at: datetime | None = None
        self._generation = 0
        self._seen_generation = -1
        self._fail_gen = 0
        self._applied_fail = 0
        self._overview_diag: dict = {}
        self._detail_diag: dict = {}
        self._board: QuoteBoard | None = None
        self._quotes: dict[str, list] = {}
        self._quote_at: dict[str, datetime] = {}
        self._funnel_at: dict[str, datetime] = {}
        self._dirty: set[str] = set()
        self._sport_gen: dict[str, int] = {}
        self._overview_issued: dict[str, int] = {}
        self._overview_applied: dict[str, int] = {}
        self._detail_issued: dict[str, int] = {}
        self._detail_applied: dict[str, int] = {}
        self._active_session = None
        self._session_lock = threading.Lock()
        # Set when CDP is dead or the watchdog kicks: run_session must exit so
        # _run_one_edge can reconnect or open Edge again.
        self._session_dead = threading.Event()

    def start(self, board: QuoteBoard) -> None:
        self._board = board
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._session_dead.clear()
        logger.info("goldbet fetch mode=%s impersonate=%s", self.fetch_mode, self.impersonate)
        if self.fetch_mode == FETCH_TLS and not tls_available():
            logger.warning("curl_cffi is not installed so goldbet will read through the browser")
        self._thread = threading.Thread(target=self._runner, args=(self,), name="goldbet-live", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.force_recover()
        thread = self._thread
        if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
            thread.join(timeout=5)

    def bind_session(self, session) -> None:
        """Remembers the Edge session the collection loop is using right now."""
        with self._session_lock:
            self._active_session = session
            self._session_dead.clear()

    def clear_session(self, session=None) -> None:
        with self._session_lock:
            if session is None or self._active_session is session:
                self._active_session = None

    def session_needs_recover(self) -> bool:
        return self._session_dead.is_set()

    def mark_session_dead(self, reason: object = "") -> None:
        """Asks run_session to exit so Edge sockets are reattached."""
        label = _exception_label(reason) if isinstance(reason, BaseException) else str(reason or "cdp")
        if not self._session_dead.is_set():
            logger.warning("goldbet session dead (%s), reopening Edge", label)
        self._session_dead.set()

    def force_recover(self) -> None:
        """Drops the live CDP sockets so the outer loop reopens Edge and cookies.

        Used when the board has had no goldbet quotes for the watchdog window.
        Marks the session dead so run_session exits instead of spinning on cdp errors.
        """
        self.mark_session_dead("force_recover")
        with self._session_lock:
            session = self._active_session
        if session is None:
            logger.warning("goldbet force recover skipped, no active session")
            return
        logger.warning("goldbet force recover, dropping Edge sockets")
        try:
            drop = getattr(session, "drop_sockets", None)
            if drop:
                drop()
        except Exception:
            logger.exception("goldbet force recover failed")

    def stopped(self) -> bool:
        return self._stop.is_set()

    def set_matched_ids(self, ids) -> None:
        """Every matched event is wanted: a detail can still add a compared market."""
        self.set_wanted_ids(ids)

    def set_wanted_ids(self, ids) -> None:
        """The events whose details are worth a request: matched and nearly matched."""
        with self._lock:
            self._wanted_ids = {str(item) for item in ids}
            self._matched_ids = set(self._wanted_ids)

    def overview_generation(self):
        with self._lock:
            return tuple(sorted(self._overview_applied.items()))

    def overview_event_ids(self) -> set[str]:
        with self._lock:
            return set(self._events)

    def current_quotes(self) -> list:
        with self._lock:
            return [quote for quotes in self._quotes.values() for quote in quotes]

    def set_detail_ids(self, ids) -> None:
        wanted = {str(item) for item in ids}
        with self._lock:
            self._detail_registry_active = True
            self._detail_ids = wanted
            queue = deque(item for item in self._detail_queue if item in wanted)
            present = set(queue) | self._detail_inflight
            for item in sorted(wanted - present):
                queue.append(item)
            self._detail_queue = queue

    def reopen_live(self, session) -> None:
        with self._reopen_lock:
            if self.stopped():
                return
            clear = getattr(session, "clear_cookies", None)
            if clear:
                clear()
            _step(session.goto, LIVE_URL)

    def poll(self, board: QuoteBoard, now: datetime) -> None:
        self._board = board
        for sport in sorted(FUNNEL_SPORTS & set(self.sports)):
            self._funnel_board(sport)
        with self._lock:
            dirty = list(self._dirty)
            pending = [
                (sport, list(self._quotes.get(sport, [])), self._quote_at.get(sport, now))
                for sport in dirty
            ]
            fail_gen = self._fail_gen
            applied_fail = self._applied_fail
        for sport, quotes, when in pending:
            board.replace_sport(self.book, sport, quotes, when)
        if pending:
            with self._lock:
                for sport, _quotes, when in pending:
                    if self._quote_at.get(sport) == when:
                        self._dirty.discard(sport)
        if fail_gen != applied_fail:
            board.fail_book(self.book, self.sports)
            self._applied_fail = fail_gen

    def _track_overview_events(self, sport: str, events, when: datetime) -> None:
        with self._lock:
            current_ids = {event.event_id for event in events}
            misses = self._overview_misses.setdefault(sport, {})
            for key in list(self._overview_logged):
                if key[0] != sport or key[1] in current_ids:
                    continue
                count = misses.get(key[1], 0) + 1
                if count >= 3:
                    self._overview_logged.discard(key)
                    misses.pop(key[1], None)
                else:
                    misses[key[1]] = count
            for event_id in current_ids:
                misses.pop(event_id, None)
            added = [
                event
                for event in events
                if (sport, event.event_id) not in self._overview_logged
            ]
            self._overview_logged.update((sport, event_id) for event_id in current_ids)
        log_overview_events(added, when)

    def ingest_leo(self, payload: object, replace_sports: set[str] | None = None) -> None:
        if not isinstance(payload, dict) or not isinstance(payload.get("leo"), list):
            return
        parsed = parse_leo(payload)
        for label in parsed.unknown_labels:
            log_drop(logger, label, "goldbet label dropped %s", label)
        for name in parsed.bad_names:
            log_drop(logger, name, "goldbet name split failed %s", name)
        with self._lock:
            affected = set(self.sports) if replace_sports is None else set(replace_sports)
            if replace_sports is None:
                merged: dict[str, LiveEvent] = {}
            else:
                merged = {
                    event_id: event
                    for event_id, event in self._events.items()
                    if event.sport not in replace_sports
                }
            for event in parsed.events:
                old = self._events.get(event.event_id)
                if old is not None and old.detail_items is not None:
                    event.detail_items = _retarget_score(old.detail_items, event.score or old.score)
                    event.detail_at = old.detail_at
                    if not event.score:
                        event.score = old.score
                merged[event.event_id] = event
            self._events = merged
            empty = not merged
            sport_events = {
                sport: [event for event in merged.values() if event.sport == sport]
                for sport in affected
            }
        when = self._now()
        if empty:
            self.publish(when)
        for sport, events in sport_events.items():
            self._track_overview_events(sport, events, when)

    def _issue_overview(self, sport: str) -> int:
        with self._lock:
            issued = self._overview_issued.get(sport, 0) + 1
            self._overview_issued[sport] = issued
            return issued

    def _issue_for_sport_id(self, sport_id: object) -> int:
        sport = _SPORT_BY_SID.get(str(sport_id))
        if sport is None:
            return 0
        return self._issue_overview(sport)

    def _sport_items_locked(self, sport: str) -> list[dict]:
        items: list[dict] = []
        for event in self._events.values():
            if event.sport == sport:
                items.extend(_merge_quote_items(event.list_items, event.detail_items))
        return items

    def _funnel_board(self, sport: str) -> None:
        """Says, at most every ten seconds, what the board holds for a sport.

        This runs even while the page is failing, so a dead Edge or a closed proxy is
        never read as "the other book had nothing".
        """
        now = self._now()
        key = f"board:{sport}"
        with self._lock:
            last = self._funnel_at.get(key)
            if last is not None and (now - last).total_seconds() < FUNNEL_SECONDS:
                return
            self._funnel_at[key] = now
            events = sum(1 for event in self._events.values() if event.sport == sport)
            quotes = len(self._quotes.get(sport, []))
            details = sum(
                1
                for event in self._events.values()
                if event.sport == sport and event.detail_items is not None
            )
            wanted = len(self._wanted_ids)
            need = 0
            lack: Counter = Counter()
            for event in self._events.values():
                if event.sport != sport or event.event_id not in self._wanted_ids:
                    continue
                if _needs_detail(event, now):
                    need += 1
                for market, period in sorted(event.missing):
                    lack[f"{period}:{market}"] += 1
        logger.info(
            "goldbet funnel sport=%s events=%s with_detail=%s wanted=%s need_detail=%s "
            "board_quotes=%s lacking=%s",
            sport,
            events,
            details,
            wanted,
            need,
            quotes,
            dict(lack.most_common(6)),
        )

    def _funnel(self, sport: str, items: list[dict], parsed) -> None:
        """Says, at most every ten seconds, how many events and markets goldbet gave."""
        now = self._now()
        with self._lock:
            last = self._funnel_at.get(sport)
            if last is not None and (now - last).total_seconds() < FUNNEL_SECONDS:
                return
            self._funnel_at[sport] = now
            events = sum(1 for event in self._events.values() if event.sport == sport)
            details = sum(
                1
                for event in self._events.values()
                if event.sport == sport and event.detail_items is not None
            )
        keys = Counter((quote.market, quote.period) for quote in parsed.quotes)
        logger.info(
            "goldbet funnel sport=%s events=%s with_detail=%s items=%s quotes=%s keys=%s",
            sport,
            events,
            details,
            len(items),
            len(parsed.quotes),
            dict(sorted(keys.items())),
        )

    def _remember_quotes(
        self,
        sport: str,
        items: list[dict],
        when: datetime,
        gen: int,
        confirmed_ids: set[str] | None = None,
    ) -> None:
        parsed = parse_goldbet({"ok": True, "items": items}, when)
        for label in parsed.unknown_labels:
            log_drop(logger, label, "goldbet label dropped %s", label)
        if sport in FUNNEL_SPORTS:
            self._funnel(sport, items, parsed)
        with self._lock:
            if self._sport_gen.get(sport) != gen:
                return
            # A successful overview or detail confirms the quote is still offered.
            # Keep the price-change time separate so diagnostics can still tell how
            # long the odds themselves have been unchanged.
            previous = {_board_quote_key(quote): quote for quote in self._quotes.get(sport, [])}
            quotes = []
            for quote in parsed.quotes:
                old = previous.get(_board_quote_key(quote))
                if old is not None and old.odds == quote.odds:
                    confirmed = (
                        confirmed_ids is None
                        or str(quote.source_event_id) in confirmed_ids
                    )
                    quotes.append(
                        replace(
                            quote,
                            received_at=when if confirmed else old.received_at,
                            price_changed_at=old.price_changed_at or old.received_at,
                        )
                    )
                else:
                    quotes.append(
                        replace(quote, received_at=when, price_changed_at=when)
                    )
            self._quotes[sport] = quotes
            self._quote_at[sport] = when
            self._success_at = when
            self._dirty.add(sport)
            board = self._board
        if board is not None:
            board.replace_sport(self.book, sport, quotes, when)
            with self._lock:
                if self._sport_gen.get(sport) == gen:
                    self._dirty.discard(sport)

    def _commit_overview(self, sport: str, seq: int, leo_rows: list) -> bool:
        parsed = parse_leo({"leo": leo_rows})
        for label in parsed.unknown_labels:
            log_drop(logger, label, "goldbet label dropped %s", label)
        for name in parsed.bad_names:
            log_drop(logger, name, "goldbet name split failed %s", name)
        with self._lock:
            if seq < self._overview_applied.get(sport, 0):
                return False
            self._overview_applied[sport] = seq
            merged = {
                event_id: event
                for event_id, event in self._events.items()
                if event.sport != sport
            }
            for event in parsed.events:
                if event.sport != sport:
                    continue
                old = self._events.get(event.event_id)
                if old is not None and old.detail_items is not None:
                    event.detail_items = _retarget_score(old.detail_items, event.score or old.score)
                    event.detail_at = old.detail_at
                    if not event.score:
                        event.score = old.score
                merged[event.event_id] = event
            self._events = merged
            sport_events = [event for event in parsed.events if event.sport == sport]
            self._sport_gen[sport] = self._sport_gen.get(sport, 0) + 1
            gen = self._sport_gen[sport]
            items = self._sport_items_locked(sport)
        when = self._now()
        self._remember_quotes(
            sport, items, when, gen, {event.event_id for event in sport_events}
        )
        self._track_overview_events(sport, sport_events, when)
        return True

    def take_overview_diag(self) -> dict:
        with self._lock:
            diag = self._overview_diag
            self._overview_diag = {}
        return dict(diag) if diag else {}

    def take_detail_diag(self) -> dict:
        with self._lock:
            diag = self._detail_diag
            self._detail_diag = {}
        return dict(diag) if diag else {}

    def _set_overview_diag(self, **fields) -> None:
        with self._lock:
            self._overview_diag = fields

    def _set_detail_diag(self, **fields) -> None:
        with self._lock:
            self._detail_diag = fields

    def _take_overview_row(self, row: dict) -> bool:
        if not isinstance(row, dict) or not row.get("ok"):
            return False
        sport = _SPORT_BY_SID.get(str(row.get("id") or ""))
        if sport is None:
            return False
        seq = row.get("seq")
        if seq is None:
            seq = self._issue_overview(sport)
        url = _overview_url(str(row.get("id") or ""))
        body_text = row.get("body") or ""
        status = _row_status(row)
        try:
            payload = json.loads(body_text)
        except json.JSONDecodeError:
            log_fetch_miss(
                "leo-miss",
                url=url,
                status=status,
                error="invalid_json",
                id=str(row.get("id") or ""),
                via=row.get("via"),
                body_head=body_text[:200],
            )
            return False
        log_raw("leo", payload, url=url, status=status if status is not None else 200)
        leo = payload.get("leo") if isinstance(payload, dict) else None
        if not isinstance(leo, list):
            log_fetch_miss(
                "leo-miss",
                url=url,
                status=status,
                error="leo_missing",
                id=str(row.get("id") or ""),
                via=row.get("via"),
            )
            return False
        return self._commit_overview(sport, int(seq), leo)

    def refresh_overview(self, session, sport_ids: tuple[int, ...] | list[int] | None = None) -> bool:
        ids = OVERVIEW_IDS if sport_ids is None else tuple(sport_ids)
        if not ids:
            return False
        seen = {"rows": 0, "blocked": 0, "ok": 0}
        diag_rows: list[dict] = []

        def on_row(row: dict) -> None:
            if not isinstance(row, dict):
                return
            seen["rows"] += 1
            status = _row_status(row)
            entry = {
                "id": str(row.get("id") or ""),
                "ok": bool(row.get("ok")),
                "status": status,
                "blocked": bool(row.get("blocked")),
                "via": row.get("via"),
            }
            if row.get("error"):
                entry["error"] = row.get("error")
            diag_rows.append(entry)
            url = _overview_url(str(row.get("id") or ""))
            if row.get("blocked"):
                seen["blocked"] += 1
                log_fetch_miss(
                    "leo-miss",
                    url=url,
                    status=status,
                    error=str(row.get("error") or "blocked"),
                    blocked=True,
                    id=entry["id"],
                    via=row.get("via"),
                )
                return
            if not row.get("ok"):
                log_fetch_miss(
                    "leo-miss",
                    url=url,
                    status=status,
                    error=str(row.get("error") or "request_failed"),
                    id=entry["id"],
                    via=row.get("via"),
                )
                return
            if self._take_overview_row(row):
                seen["ok"] += 1

        try:
            try:
                session.fetch_overviews(ids, on_row, self._issue_for_sport_id)
            except TypeError:
                results = session.fetch_overviews(ids)
                if not isinstance(results, list):
                    self._set_overview_diag(rows=diag_rows, error="bad_result")
                    self._remember_miss()
                    return False
                for row in results:
                    if isinstance(row, dict) and row.get("seq") is None:
                        sport = _SPORT_BY_SID.get(str(row.get("id") or ""))
                        if sport is not None:
                            row["seq"] = self._issue_overview(sport)
                    on_row(row)
        except GoldbetBlocked:
            self._set_overview_diag(rows=diag_rows, blocked=seen["blocked"], error="blocked")
            raise
        except GoldbetSessionDead:
            raise
        except Exception as exc:
            label = _exception_label(exc)
            log_fetch_miss("leo-miss", error=label, via="overview", sport_ids=list(ids))
            self._set_overview_diag(rows=diag_rows, error=label)
            logger.warning("goldbet overview request failed (%s)", label)
            self._remember_miss()
            if _session_dead_error(exc):
                self.mark_session_dead(exc)
                raise GoldbetSessionDead(label) from exc
            return False
        self._set_overview_diag(
            rows=diag_rows,
            ok=seen["ok"],
            blocked=seen["blocked"],
            statuses=[row.get("status") for row in diag_rows],
        )
        if seen["rows"] and seen["blocked"] == seen["rows"] and seen["ok"] == 0:
            raise GoldbetBlocked()
        if seen["ok"]:
            return True
        self._remember_miss()
        return False

    def refresh_missing_spreads(self, session, sports: set[str] | None = None) -> int:
        """Reads the details of the wanted events whose compared markets are missing.

        The batch is chosen by time, not by an hour budget: the events are ordered by
        the markets they still lack, a cursor rotates through them so no sport starves,
        and the round is sized by how long the last one took. TLS sport workers keep
        their own batch and cursor so soccer cannot starve basketball.
        """
        now = self._now()
        cursor_key = "*" if sports is None else ",".join(sorted(sports))
        with self._lock:
            blocked = self._detail_blocked_until_by.get(cursor_key)
            if blocked is not None and now < blocked:
                return 0
            wanted = set(self._wanted_ids)
            missing = []
            for event in self._events.values():
                if event.event_id not in wanted:
                    continue
                if sports is not None and event.sport not in sports:
                    continue
                if not _needs_detail(event, now):
                    continue
                missing.append(event)
            self._detail_pending_by[cursor_key] = len(missing)
            if not missing:
                return 0
            # Missing markets first, then the oldest complete odds so tip legs
            # are refreshed before they age past goldbet_max_age.
            missing.sort(
                key=lambda event: (
                    _SPORT_DETAIL_PRIORITY.get(event.sport, 9),
                    0 if event.missing else 1,
                    -len(event.missing),
                    event.detail_at.timestamp() if event.detail_at is not None else 0.0,
                    event.event_id,
                )
            )
            batch_size = self._detail_batch_by.setdefault(cursor_key, DETAIL_BATCH)
            start = self._spread_cursor.get(cursor_key, 0) % len(missing)
            size = min(batch_size, len(missing))
            batch = [missing[(start + offset) % len(missing)] for offset in range(size)]
            self._spread_cursor[cursor_key] = start + size
            before = {event.event_id: len(event.missing) for event in batch}
            seqs: dict[str, int] = {}
            for event in batch:
                issued = self._detail_issued.get(event.event_id, 0) + 1
                self._detail_issued[event.event_id] = issued
                seqs[event.event_id] = issued
        jobs = [{"sid": event.sid, "eid": event.event_id} for event in batch]
        diag_rows: list[dict] = []
        try:
            results = session.fetch_details(jobs)
        except GoldbetBlocked:
            self._set_detail_diag(jobs=len(jobs), error="blocked")
            raise
        except GoldbetSessionDead:
            raise
        except Exception as exc:
            label = _exception_label(exc)
            log_fetch_miss("detail-miss", error=label, via="detail", jobs=len(jobs))
            self._set_detail_diag(jobs=len(jobs), error=label)
            logger.warning("goldbet odds request failed (%s)", label)
            if _session_dead_error(exc):
                self.mark_session_dead(exc)
                raise GoldbetSessionDead(label) from exc
            return 0
        if not isinstance(results, list):
            self._set_detail_diag(jobs=len(jobs), error="bad_result")
            return 0
        by_id = {event.event_id: event for event in batch}
        ok_count = 0
        for result in results:
            if not isinstance(result, dict):
                continue
            eid = str(result.get("eid") or "")
            status = _row_status(result)
            entry = {
                "eid": eid,
                "ok": bool(result.get("ok")),
                "status": status,
                "via": result.get("via"),
            }
            if result.get("error"):
                entry["error"] = result.get("error")
            diag_rows.append(entry)
            event = by_id.get(eid)
            detail_url = _detail_url(event.sid if event is not None else "", eid)
            if not result.get("ok"):
                log_fetch_miss(
                    "detail-miss",
                    url=detail_url,
                    status=status,
                    error=str(result.get("error") or "request_failed"),
                    eid=eid,
                    via=result.get("via"),
                )
                continue
            if event is None:
                log_fetch_miss(
                    "detail-miss",
                    url=detail_url,
                    status=status,
                    error="unknown_event",
                    eid=eid,
                    via=result.get("via"),
                )
                continue
            body_text = result.get("body") or ""
            try:
                payload = json.loads(body_text)
            except json.JSONDecodeError:
                log_fetch_miss(
                    "detail-miss",
                    url=detail_url,
                    status=status,
                    error="invalid_json",
                    eid=eid,
                    via=result.get("via"),
                    body_head=body_text[:200],
                )
                continue
            log_raw("detail", payload, url=detail_url, status=status if status is not None else 200)
            applied = apply_detail(event, payload)
            if applied is None:
                log_fetch_miss(
                    "detail-miss",
                    url=detail_url,
                    status=status,
                    error="apply_failed",
                    eid=eid,
                    via=result.get("via"),
                )
                continue
            score, items, labels = applied
            for label in labels:
                log_drop(logger, label, "goldbet label dropped %s", label)
            seq = seqs.get(event.event_id, 0)
            with self._lock:
                if seq < self._detail_applied.get(event.event_id, 0):
                    continue
                self._detail_applied[event.event_id] = seq
                current = self._events.get(event.event_id)
                if current is None:
                    continue
                current.score = score or current.score
                current.list_items = _retarget_score(current.list_items, current.score)
                current.detail_items = items
                current.detail_at = self._now()
                # A round that added nothing makes the next wait longer, so a market
                # the book never sends is not asked for at the same pace forever.
                left = len(_missing_keys(current, current.detail_at))
                if left and left >= before.get(event.event_id, 0):
                    current.detail_misses = min(3, current.detail_misses + 1)
                else:
                    current.detail_misses = 0
                sport = current.sport
                self._sport_gen[sport] = self._sport_gen.get(sport, 0) + 1
                gen = self._sport_gen[sport]
                sport_items = self._sport_items_locked(sport)
            self._remember_quotes(
                sport, sport_items, self._now(), gen, {event.event_id}
            )
            ok_count += 1
        self._set_detail_diag(
            jobs=len(jobs),
            ok=ok_count,
            rows=diag_rows,
            statuses=[row.get("status") for row in diag_rows],
        )
        return len(jobs)

    def refresh_details(self, session, sports: set[str] | None = None) -> int:
        if self._detail_registry_active:
            return self.refresh_registered_details(session, sports)
        return self.refresh_missing_spreads(session, sports)

    def refresh_registered_details(self, session, sports: set[str] | None = None) -> int:
        cursor_key = "*" if sports is None else ",".join(sorted(sports))
        now = self._now()
        started = time.monotonic()
        with self._lock:
            blocked = self._detail_blocked_until_by.get(cursor_key)
            if blocked is not None and now < blocked:
                return 0
            selected: list[LiveEvent] = []
            skipped = 0
            limit = len(self._detail_queue)
            while self._detail_queue and len(selected) < DETAIL_BATCH and skipped < limit:
                event_id = self._detail_queue.popleft()
                if event_id not in self._detail_ids:
                    continue
                event = self._events.get(event_id)
                if event is None:
                    continue
                if sports is not None and event.sport not in sports:
                    self._detail_queue.append(event_id)
                    skipped += 1
                    continue
                selected.append(event)
            for event in selected:
                self._detail_inflight.add(event.event_id)
            if not selected:
                return 0
            self._detail_pending_by[cursor_key] = len(self._detail_queue)
            before = {event.event_id: len(_missing_keys(event, now)) for event in selected}
            seqs: dict[str, int] = {}
            for event in selected:
                issued = self._detail_issued.get(event.event_id, 0) + 1
                self._detail_issued[event.event_id] = issued
                seqs[event.event_id] = issued
            self._detail_call_no += 1
            call_no = self._detail_call_no
        jobs = [{"sid": event.sid, "eid": event.event_id} for event in selected]
        by_eid = {event.event_id: event for event in selected}
        elapsed_by_eid: dict[str, float] = {}
        result_by_eid: dict[str, dict] = {}
        diag_rows: list[dict] = []
        pool = ThreadPoolExecutor(max_workers=min(DETAIL_BATCH, len(jobs)))
        futures = {
            pool.submit(self._fetch_one_detail, session, job): job["eid"]
            for job in jobs
        }
        try:
            for future in as_completed(futures):
                event_id = futures[future]
                elapsed_by_eid[event_id] = time.monotonic() - started
                try:
                    result_by_eid[event_id] = future.result()
                except GoldbetBlocked:
                    raise
                except GoldbetSessionDead:
                    raise
                except Exception as exc:
                    label = _exception_label(exc)
                    result_by_eid[event_id] = {
                        "eid": event_id,
                        "ok": False,
                        "error": label,
                        "via": "detail",
                    }
        except (GoldbetBlocked, GoldbetSessionDead):
            self._release_detail_batch(selected, cursor_key)
            raise
        finally:
            pool.shutdown(wait=True)
        ok_count = 0
        log_entries = []
        for event in selected:
            event_id = event.event_id
            result = result_by_eid.get(event_id) or {
                "eid": event_id,
                "ok": False,
                "error": "no_response",
                "via": "detail",
            }
            entry, markets, raw_count, detail_lines = self._apply_detail_row(
                event, result, seqs.get(event_id, 0), before
            )
            diag_rows.append(entry)
            if entry.get("ok") and markets is not None:
                ok_count += 1
            log_entries.append(
                (
                    elapsed_by_eid.get(event_id, time.monotonic() - started),
                    event.sport,
                    event.home,
                    event.away,
                    markets,
                    raw_count,
                    detail_lines,
                )
            )
        deadline = time.monotonic() - started
        log_detail_batch(call_no, now, log_entries, deadline)
        self._release_detail_batch(selected, cursor_key)
        self._set_detail_diag(
            jobs=len(jobs),
            ok=ok_count,
            rows=diag_rows,
            statuses=[row.get("status") for row in diag_rows],
        )
        return len(jobs)

    def _release_detail_batch(self, selected: list[LiveEvent], cursor_key: str) -> None:
        with self._lock:
            queued = set(self._detail_queue)
            for event in selected:
                self._detail_inflight.discard(event.event_id)
                if event.event_id in self._detail_ids and event.event_id not in queued:
                    self._detail_queue.append(event.event_id)
                    queued.add(event.event_id)
            self._detail_pending_by[cursor_key] = len(self._detail_queue)

    def _fetch_one_detail(self, session, job: dict) -> dict:
        with self._detail_slots:
            return self._fetch_one_detail_inner(session, job)

    def _fetch_one_detail_inner(self, session, job: dict) -> dict:
        try:
            rows = session.fetch_details([job])
        except GoldbetBlocked:
            self._set_detail_diag(jobs=1, error="blocked")
            raise
        except GoldbetSessionDead:
            raise
        except Exception as exc:
            label = _exception_label(exc)
            log_fetch_miss("detail-miss", error=label, via="detail", jobs=1)
            self._set_detail_diag(jobs=1, error=label)
            logger.warning("goldbet odds request failed (%s)", label)
            if _session_dead_error(exc):
                self.mark_session_dead(exc)
                raise GoldbetSessionDead(label) from exc
            return {"eid": str(job["eid"]), "ok": False, "error": label, "via": "detail"}
        if not isinstance(rows, list) or not rows:
            return {"eid": str(job["eid"]), "ok": False, "error": "empty", "via": "detail"}
        result = rows[0] if isinstance(rows[0], dict) else {}
        result = dict(result)
        result.setdefault("eid", str(job["eid"]))
        return result

    def _apply_detail_row(self, event: LiveEvent, result: dict, seq: int, before: dict):
        eid = str(result.get("eid") or event.event_id)
        status = _row_status(result)
        entry = {
            "eid": eid,
            "ok": bool(result.get("ok")),
            "status": status,
            "via": result.get("via"),
        }
        if result.get("error"):
            entry["error"] = result.get("error")
        detail_url = _detail_url(event.sid, eid)
        if not result.get("ok"):
            log_fetch_miss(
                "detail-miss",
                url=detail_url,
                status=status,
                error=str(result.get("error") or "request_failed"),
                eid=eid,
                via=result.get("via"),
            )
            return entry, None, None, []
        body_text = result.get("body") or ""
        try:
            payload = json.loads(body_text)
        except json.JSONDecodeError:
            log_fetch_miss(
                "detail-miss",
                url=detail_url,
                status=status,
                error="invalid_json",
                eid=eid,
                via=result.get("via"),
                body_head=body_text[:200],
            )
            return entry, None, None, []
        log_raw("detail", payload, url=detail_url, status=status if status is not None else 200)
        applied = apply_detail(event, payload)
        if applied is None:
            log_fetch_miss(
                "detail-miss",
                url=detail_url,
                status=status,
                error="apply_failed",
                eid=eid,
                via=result.get("via"),
            )
            return entry, None, None, []
        score, items, labels = applied
        for label in labels:
            log_drop(logger, label, "goldbet label dropped %s", label)
        with self._lock:
            if seq < self._detail_applied.get(event.event_id, 0):
                return entry, None, None, []
            self._detail_applied[event.event_id] = seq
            current = self._events.get(event.event_id)
            if current is None:
                return entry, None, None, []
            current.score = score or current.score
            current.list_items = _retarget_score(current.list_items, current.score)
            current.detail_items = items
            current.detail_at = self._now()
            left = len(_missing_keys(current, current.detail_at))
            if left and left >= before.get(event.event_id, 0):
                current.detail_misses = min(3, current.detail_misses + 1)
            else:
                current.detail_misses = 0
            sport = current.sport
            self._sport_gen[sport] = self._sport_gen.get(sport, 0) + 1
            gen = self._sport_gen[sport]
            sport_items = self._sport_items_locked(sport)
        self._remember_quotes(
            sport, sport_items, self._now(), gen, {event.event_id}
        )
        quotes = parse_goldbet({"ok": True, "items": items}, self._now()).quotes
        raw_count, detail_lines = _detail_quote_lines(payload, quotes, labels)
        return entry, len({(quote.market, quote.period) for quote in quotes}), raw_count, detail_lines

    def detail_pause(self, seconds: float, jobs: int, key: str = "*") -> float:
        with self._lock:
            registered = self._detail_registry_active
        if registered:
            return 0.0
        return self.note_detail_round(seconds, jobs, key)

    def note_detail_round(self, seconds: float, jobs: int, key: str = "*") -> float:
        """Chooses the next batch and pause from how long this round took.

        A round slower than `DETAIL_SLOW` shrinks the batch, a fast one grows it back,
        and the pause keeps a round plus its pause near `DETAIL_TARGET`, so the wanted
        events are covered in seconds instead of being rationed per hour. Each sport
        worker keeps its own key so TLS pacing does not cross sports.
        """
        with self._lock:
            batch = self._detail_batch_by.setdefault(key, DETAIL_BATCH)
            if seconds > DETAIL_SLOW:
                batch = max(DETAIL_BATCH_MIN, int(batch * 0.75))
            elif seconds < DETAIL_FAST and jobs >= batch:
                batch = min(DETAIL_BATCH, batch + DETAIL_BATCH_STEP)
            self._detail_batch_by[key] = batch
            pending = self._detail_pending_by.get(key, 0)
        pause = max(DETAIL_PAUSE_FLOOR, DETAIL_TARGET - seconds)
        if pending > batch * 2:
            pause = min(pause, 0.5)
        return pause

    def block_detail(self, seconds: float = 600.0, key: str = "*") -> None:
        """Stops asking for details after a block, at the smallest pace, then resumes."""
        now = self._now()
        with self._lock:
            self._detail_blocked_until_by[key] = now + timedelta(seconds=seconds)
            self._detail_batch_by[key] = DETAIL_BATCH_MIN

    def detail_state(self, key: str = "*") -> dict:
        """What the detail loop is doing, so the funnel line can show it."""
        with self._lock:
            blocked = self._detail_blocked_until_by.get(key)
            return {
                "batch": self._detail_batch_by.get(key, DETAIL_BATCH),
                "pending": self._detail_pending_by.get(key, 0),
                "blocked": bool(blocked is not None and self._now() < blocked),
            }

    def publish(self, when: datetime) -> None:
        with self._lock:
            sports = set(self.sports)
            sports.update(event.sport for event in self._events.values())
            self._items = []
            for event in self._events.values():
                self._items.extend(_merge_quote_items(event.list_items, event.detail_items))
            self._success_at = when
            self._generation += 1
        for sport in sports:
            with self._lock:
                self._sport_gen[sport] = self._sport_gen.get(sport, 0) + 1
                gen = self._sport_gen[sport]
                items = self._sport_items_locked(sport)
                confirmed = {
                    event_id
                    for event_id, event in self._events.items()
                    if event.sport == sport
                }
            self._remember_quotes(sport, items, when, gen, confirmed)

    def _remember_miss(self) -> None:
        now = self._now()
        with self._lock:
            success_at = self._success_at
        if success_at is not None and now - success_at <= FRESH_HOLD:
            return
        self.mark_failed()

    def mark_failed(self) -> None:
        with self._lock:
            self._fail_gen += 1

    def sleep_with_odds(self, session, seconds: float) -> None:
        """Waits, but wakes early on stop or when the session must be reattached."""
        if seconds <= 0:
            return
        deadline = time.monotonic() + seconds
        while not self._stop.is_set() and not self._session_dead.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._stop.wait(min(0.25, remaining))


def proxy_config(proxy: str) -> dict:
    text = proxy.strip()
    parsed = urlparse(text if "://" in text else f"http://{text}")
    host = parsed.hostname or ""
    server = f"{parsed.scheme}://{host}"
    if parsed.port:
        server = f"{server}:{parsed.port}"
    config = {"server": server}
    if parsed.username:
        config["username"] = unquote(parsed.username)
    if parsed.password:
        config["password"] = unquote(parsed.password)
    return config


def _id_text(value: object) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].replace("-", "", 1).isdigit():
        return text[:-2]
    return text


def _selection_pick(row: dict) -> dict:
    spread = row.get("sNL")
    return {
        "si": _id_text(row.get("si")),
        "oi": _id_text(row.get("oi")),
        "mi": _id_text(row.get("mi")),
        "mti": _id_text(row.get("mti")),
        "sn": str(row.get("sn") or "").strip(),
        "sNL": "" if spread is None else str(spread),
    }


def _event_facts(row: dict, home: str, away: str) -> dict:
    nested = row.get("event") if isinstance(row.get("event"), dict) else {}

    def pick(key: str) -> object:
        value = row.get(key)
        if value in (None, "") and nested:
            return nested.get(key)
        return value

    board = row.get("scrbrd") if isinstance(row.get("scrbrd"), dict) else None
    if board is None and isinstance(nested.get("scrbrd"), dict):
        board = nested["scrbrd"]
    first = str((board or {}).get("t1") or "").strip()
    second = str((board or {}).get("t2") or "").strip()
    return {
        "aams_id": _id_text(pick("aid")),
        "tournament_id": _id_text(pick("tid")),
        "event_name": str(pick("enm") or "").strip(),
        "sport_name": str(pick("snm") or "").strip(),
        "first_team": first or home,
        "second_team": second or away,
    }


def _item(event: LiveEvent, period: str, outcome: str, odds: str, scope: str, market_name: str, pick: dict) -> dict:
    return {
        "bookmaker": "goldbet",
        "opbookmaker": "goldbet-live",
        "sport": event.sport,
        "league": event.league,
        "homeTeam": event.home,
        "awayTeam": event.away,
        "period": period,
        "outcome": outcome,
        "odds": odds,
        "raw_id": event.event_id,
        "extra": {
            "score": event.score,
            "suspended": False,
            "lineScope": scope,
            "goldbet": {
                "selId": pick.get("si") or "",
                "oddsId": pick.get("oi") or "",
                "markId": pick.get("mi") or "",
                "markTypId": pick.get("mti") or "",
                "selName": pick.get("sn") or "",
                "spreadId": pick.get("sNL") or "",
                "markName": market_name,
                "evtId": event.event_id,
                "disId": event.sid,
                "aamsId": event.aams_id,
                "tId": event.tournament_id,
                "evtName": event.event_name,
                "sportName": event.sport_name,
                "firstTeam": event.first_team or event.home,
                "secondTeam": event.second_team or event.away,
                "tName": event.league,
            },
        },
        "_scope": scope,
    }


def _retarget_score(items: list[dict], score: str) -> list[dict]:
    copied = []
    for item in items:
        extra = dict(item.get("extra") or {})
        extra["score"] = score
        copied.append({**item, "extra": extra})
    return copied


def _market_nodes(container: object) -> list[dict]:
    nodes = []
    for value in _object_values(container):
        if "mn" in value:
            nodes.append(value)
            continue
        for inner in _object_values(value):
            if "mn" in inner:
                nodes.append(inner)
    return nodes


def _selection_groups(market: dict) -> list[tuple[Decimal | None, list[dict], str]]:
    groups = []
    ms = market.get("ms")
    if isinstance(ms, dict):
        entries = [(str(key), value) for key, value in ms.items() if isinstance(value, dict)]
    elif isinstance(ms, list):
        entries = [("", value) for value in ms if isinstance(value, dict)]
    else:
        entries = []
    for key, node in entries:
        body = node if "asl" in node or "sl" in node else None
        if body is None:
            for inner in _object_values(node):
                if "asl" in inner or "sl" in inner:
                    body = inner
                    break
        if body is None:
            continue
        selections = [row for row in body.get("asl") or [] if isinstance(row, dict)]
        groups.append((_line(body.get("sl")), selections, key))
    return groups


def _object_values(node: object) -> list[dict]:
    if isinstance(node, dict):
        return [value for value in node.values() if isinstance(value, dict)]
    if isinstance(node, list):
        return [value for value in node if isinstance(value, dict)]
    return []


def _period_from_labels(selections: list[dict], group_key: str = "") -> str | None:
    """A half/quarter/set named on the selections or the group key, if any."""
    labels = " ".join(str(row.get("sNL") or "") for row in selections)
    text = f"{labels} {group_key}".strip()
    if not text:
        return None
    for period, pattern in _PERIOD_RULES:
        if pattern.search(text):
            return period
    return None


def _period_of(hint: str, selections: list[dict], group_key: str = "") -> str | None:
    """The period this name and these selections stand for.

    The name table already says the period when the name carries it ("Under/Over 1°
    Tempo" is the first half). When the name is period-agnostic (bare Under/Over),
    the selection labels and group key decide, defaulting to full time. A set winner
    takes its number from the group key.
    """
    if hint == markets.GROUP_SET:
        return _set_winner_period(group_key)
    detected = _period_from_labels(selections, group_key)
    if hint == markets.ANY_PERIOD:
        return detected or "FT"
    if hint == "FT" and detected in {"1H", "2H", "Q1", "Q2", "Q3", "Q4"}:
        # A bare FT name that still carries a half/quarter on the selections.
        return detected
    if hint != markets.ANY_PERIOD:
        return hint
    return "FT"


def _set_winner_period(group_key: str) -> str | None:
    try:
        number = int(str(group_key).strip())
    except ValueError:
        return None
    if 1 <= number <= 5:
        return f"Set{number}"
    return None


def _team_total_rows(kind, line, selections, push_unknown, market_name) -> list[tuple[str, str, dict]]:
    prefix = "Home" if kind == "home_total" else "Away"
    return [
        (f"{prefix} {outcome}", odds, pick)
        for outcome, odds, pick in _total_rows(_open_rows(selections), line, push_unknown, market_name)
    ]


def _rows_for_group(kind, line, selections, push_unknown, market_name) -> list[tuple[str, str, dict]]:
    open_rows = _open_rows(selections)
    if kind == "money":
        return _money_rows(open_rows, push_unknown, market_name)
    if kind == "total":
        return _total_rows(open_rows, line, push_unknown, market_name)
    return _spread_rows(selections, open_rows, line, push_unknown, market_name)


def _open_rows(selections) -> list[tuple[str, str, dict]]:
    open_rows = []
    for row in selections:
        if _locked(row):
            continue
        odds = _odds_text(row.get("ov"))
        if odds is None:
            continue
        side = str(row.get("sn") or "").strip()
        open_rows.append((side, odds, _selection_pick(row)))
    return open_rows


def _double_rows(selections, push_unknown, market_name) -> list[tuple[str, str, dict]]:
    found = []
    for row in selections:
        if _locked(row):
            continue
        odds = _odds_text(row.get("ov"))
        if odds is None:
            continue
        side = _DC_SIDE.get(str(row.get("sn") or "").strip().casefold())
        if side is None:
            push_unknown(f"{market_name} / {row.get('sn')}")
            continue
        found.append((side, odds, _selection_pick(row)))
    return found


def _dnb_rows(selections, push_unknown, market_name) -> list[tuple[str, str, dict]]:
    found = []
    for side, odds, pick in _open_rows(selections):
        token = _MONEY_SIDE.get(side.casefold())
        outcome = {"1": "DnbHome", "2": "DnbAway"}.get(token or "")
        if outcome is None:
            push_unknown(f"{market_name} / {side}")
            continue
        found.append((outcome, odds, pick))
    return found


def _european_rows(line, selections, push_unknown, market_name) -> list[tuple[str, str, dict]]:
    if line is None:
        push_unknown(market_name)
        return []
    number = _format_signed(line)
    found = []
    for side, odds, pick in _open_rows(selections):
        token = _MONEY_SIDE.get(side.casefold())
        outcome = {"1": "EhHome", "X": "EhDraw", "2": "EhAway"}.get(token or "")
        if outcome is None:
            push_unknown(f"{market_name} / {side}")
            continue
        found.append((f"{outcome} {number}", odds, pick))
    return found


def _money_rows(rows, push_unknown, market_name) -> list[tuple[str, str, dict]]:
    found = []
    for side, odds, pick in rows:
        outcome = _MONEY_SIDE.get(side.casefold())
        if outcome is None:
            push_unknown(f"{market_name} / {side}")
            continue
        found.append((outcome, odds, pick))
    return found


def _total_rows(rows, line, push_unknown, market_name) -> list[tuple[str, str, dict]]:
    if line is None or line <= 0:
        push_unknown(market_name)
        return []
    number = _format_number(line)
    found = []
    for side, odds, pick in rows:
        outcome = _TOTAL_SIDE.get(side.casefold())
        if outcome is None:
            push_unknown(f"{market_name} / {side}")
            continue
        found.append((f"{outcome} {number}", odds, pick))
    return found


def _has_draw_selection(selections) -> bool:
    for row in selections:
        side = str(row.get("sn") or "").strip().casefold()
        if side in {"x", "draw", "pareggio"}:
            return True
    return False


def _spread_rows(selections, rows, line, push_unknown, market_name) -> list[tuple[str, str, dict]]:
    if line is None:
        push_unknown(market_name)
        return []
    present = set()
    for row in selections:
        side = _SPREAD_SIDE.get(str(row.get("sn") or "").strip().casefold())
        if side:
            present.add(side)
    both = {"Home", "Away"} <= present
    if _has_draw_selection(selections):
        push_unknown(market_name)
        return []
    found = []
    for side, odds, pick in rows:
        outcome = _SPREAD_SIDE.get(side.casefold())
        if outcome is None:
            push_unknown(f"{market_name} / {side}")
            continue
        used = -line if both and outcome == "Away" else line
        found.append((f"{outcome} {_format_signed(used)}", odds, pick))
    return found


def _drop_tennis_collisions(items: list[dict], sport: str) -> list[dict]:
    """Collapse the tennis lines Goldbet serves twice onto one quote per key.

    Goldbet repeats a set total as both ``U/O Game Set N`` and ``U/O Giochi
    Set N``, and two prices on one key make the scan ambiguous. Identical
    duplicates keep the first item, and a key whose prices disagree is dropped
    because the parser cannot tell which one counts.
    """
    if sport != "Tennis":
        return [_public_item(item) for item in items]
    grouped: dict[tuple[str, str, str], list[dict]] = {}
    for item in items:
        scope = str(item.get("_scope") or (item.get("extra") or {}).get("lineScope") or "")
        grouped.setdefault((str(item.get("period")), scope, str(item.get("outcome"))), []).append(item)
    kept: list[dict] = []
    for (period, scope, outcome), group in grouped.items():
        prices = {str(item.get("odds")) for item in group}
        if len(prices) > 1:
            log_drop(
                logger,
                f"collision:{period}:{scope}:{outcome}",
                "goldbet tennis collision dropped %s %s %s",
                period,
                scope,
                outcome,
            )
            continue
        kept.append(group[0])
    return [_public_item(item) for item in kept]


def _public_item(item: dict) -> dict:
    return {key: value for key, value in item.items() if key != "_scope"}


def _family(outcome: str) -> str:
    head = outcome.split(" ", 1)[0].casefold()
    if head in {"over", "under"}:
        return "total"
    return "spread"


def _abs_line(outcome: str) -> str:
    parts = outcome.split()
    if len(parts) < 2:
        return ""
    number = _line(parts[-1])
    if number is None:
        return parts[-1]
    return _format_number(abs(number))


def _locked(row: dict) -> bool:
    if row.get("suspended") is True:
        return True
    return row.get("ms") in (0, "0", False)


def _odds_text(value: object) -> str | None:
    odds = parse_decimal(value)
    if odds is None:
        return None
    odds = odds.quantize(ODDS_QUANT)
    if odds <= 1:
        return None
    return format(odds, "f")


def _line(value: object) -> Decimal | None:
    parsed = parse_decimal(value)
    if parsed is None:
        return None
    return parsed.quantize(LINE_QUANT)


def _format_number(value: Decimal) -> str:
    text = format(value.quantize(LINE_QUANT), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _format_signed(value: Decimal) -> str:
    text = _format_number(value)
    if value > 0:
        return f"+{text}"
    return text


_SET_PHASE = {
    "FIRST_SET": 1,
    "SECOND_SET": 2,
    "THIRD_SET": 3,
    "FOURTH_SET": 4,
    "FIFTH_SET": 5,
}
_POINT_TOKEN = frozenset({"0", "15", "30", "40", "ad", "a"})


def _score_text(node: object) -> str:
    if not isinstance(node, dict):
        return ""
    board = node.get("scrbrd")
    if isinstance(board, dict):
        found = _board_score(board)
        if found:
            return found
    raw = node.get("score")
    if raw is None:
        raw = node.get("scr")
    if raw is None:
        raw = node.get("sc")
    if isinstance(raw, str):
        compact = raw.replace(" ", "")
        if re.fullmatch(r"\d+-\d+", compact):
            return compact
    if isinstance(raw, dict) and raw.get("home") is not None and raw.get("away") is not None:
        return f"{raw['home']}-{raw['away']}"
    for home_key, away_key in (("hs", "as"), ("homeScore", "awayScore"), ("scrH", "scrA"), ("hsc", "asc")):
        if node.get(home_key) is not None and node.get(away_key) is not None:
            return f"{node[home_key]}-{node[away_key]}"
    return ""


def _board_score(board: dict) -> str:
    phase = str(board.get("eventPhaseDesc") or "")
    current = _SET_PHASE.get(phase)
    if current is not None:
        return _sets_won(board.get("tS1"), board.get("tS2"), current)
    home = _whole_number(board.get("mS1"))
    away = _whole_number(board.get("mS2"))
    if home is None or away is None:
        return ""
    return f"{home}-{away}"


def _sets_won(left: object, right: object, current_set: int) -> str:
    if current_set <= 1:
        return "0-0"
    if not isinstance(left, list) or not isinstance(right, list):
        return ""
    home_games = _set_games(left, current_set)
    away_games = _set_games(right, current_set)
    home_sets = 0
    away_sets = 0
    for index in range(current_set - 1):
        if index >= len(home_games) or index >= len(away_games):
            return ""
        if home_games[index] > away_games[index]:
            home_sets += 1
        elif away_games[index] > home_games[index]:
            away_sets += 1
    return f"{home_sets}-{away_sets}"


def _set_games(values: list, current_set: int) -> list[int]:
    text = [str(item).strip() for item in values]
    if len(text) >= current_set + 1 and text[-1].casefold() in _POINT_TOKEN:
        text = text[:current_set]
    elif len(text) > current_set:
        text = text[:current_set]
    games: list[int] = []
    for item in text:
        number = _whole_number(item)
        if number is None:
            return []
        games.append(number)
    return games


def _whole_number(value: object) -> int | None:
    text = str(value if value is not None else "").strip()
    if not text or not text.lstrip("-").isdigit():
        return None
    return int(text)
