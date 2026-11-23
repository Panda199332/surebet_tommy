"""Scanner settings. The API key is read only from environment variables."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

logger = logging.getLogger("surebet")

# Who sends the goldbet api request: the Edge page itself, or a direct request
# whose TLS and HTTP/2 fingerprint is copied from a browser.
FETCH_BROWSER = "browser"
FETCH_TLS = "tls"
GOLDBET_FETCH_MODES: tuple[str, ...] = (FETCH_BROWSER, FETCH_TLS)
DEFAULT_GOLDBET_FETCH = FETCH_BROWSER
DEFAULT_GOLDBET_IMPERSONATE = "chrome"

LLM_OPENAI = "openai"
LLM_OPENROUTER = "openrouter"
LLM_PROVIDERS: tuple[str, ...] = (LLM_OPENAI, LLM_OPENROUTER)
DEFAULT_LLM_PROVIDER = LLM_OPENROUTER
OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_OPENROUTER_MODEL = "openai/gpt-4o-mini"

# Live feeds lag by sport. Soccer: one goal is a different market moment → exact only.
# Basketball: 1–2 point board lag is common. Tennis: game score must match.
DEFAULT_SCORE_TOLERANCE = 2
DEFAULT_SCORE_TOLERANCE_BY_SPORT: dict[str, int] = {
    "Soccer": 0,
    "Basketball": 2,
    "Tennis": 0,
}

SOFT_SOURCE_GOLDBET = "goldbet"
SOFT_SOURCE_ODDSAPI = "oddsapi"
SOFT_SOURCES: tuple[str, ...] = (SOFT_SOURCE_GOLDBET, SOFT_SOURCE_ODDSAPI)
# This branch defaults soft quotes to Odds-API.io; set SUREBET_SOFT_SOURCE=goldbet for Edge/TLS.
DEFAULT_SOFT_SOURCE = SOFT_SOURCE_ODDSAPI
DEFAULT_ODDSAPI_WS = "wss://api.odds-api.io/v3/ws"
DEFAULT_ODDSAPI_REST = "https://api.odds-api.io/v3"
# Empty subscribes to every name `oddsapi_map` accepts, and nothing else.
DEFAULT_ODDSAPI_MARKETS = ""
DEFAULT_ODDSAPI_SPORTS = "football,basketball,tennis"
DEFAULT_ODDSAPI_BOOKIE = "Goldbet IT"
DEFAULT_PAGE_PORT = 8765

# Where Pinnacle quotes come from: this process (direct) or one central hub.
PINNACLE_SOURCE_DIRECT = "direct"
PINNACLE_SOURCE_HUB = "hub"
PINNACLE_SOURCES: tuple[str, ...] = (PINNACLE_SOURCE_DIRECT, PINNACLE_SOURCE_HUB)
DEFAULT_PINNACLE_SOURCE = PINNACLE_SOURCE_DIRECT
DEFAULT_PINNACLE_HUB_BIND = "127.0.0.1"
DEFAULT_PINNACLE_HUB_PORT = 8770
DEFAULT_PINNACLE_HUB_URL = f"ws://{DEFAULT_PINNACLE_HUB_BIND}:{DEFAULT_PINNACLE_HUB_PORT}/feed"
DEFAULT_PINNACLE_HUB_INTERVAL = 0.1


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().casefold() in {"1", "true", "yes", "on"}


def _llm_from_env() -> dict:
    """Key, endpoint, model and headers for the configured LLM provider."""
    provider = _choice("SUREBET_LLM_PROVIDER", DEFAULT_LLM_PROVIDER, LLM_PROVIDERS)
    override = (os.environ.get("SUREBET_LLM_ENDPOINT") or "").strip()
    model_raw = (os.environ.get("SUREBET_LLM_MODEL") or "").strip()
    if provider == LLM_OPENROUTER:
        key = (
            os.environ.get("OPENROUTER_API_KEY")
            or os.environ.get("SUREBET_OPENROUTER_KEY")
            or ""
        ).strip()
        endpoint = override or OPENROUTER_CHAT_URL
        model = model_raw or DEFAULT_OPENROUTER_MODEL
        headers = {
            "HTTP-Referer": (os.environ.get("SUREBET_LLM_HTTP_REFERER") or "https://localhost/surebet_tommy").strip(),
            "X-Title": (os.environ.get("SUREBET_LLM_APP_TITLE") or "surebet_tommy").strip(),
        }
    else:
        key = (
            os.environ.get("OPENAI_API_KEY") or os.environ.get("SUREBET_OPENAI_KEY") or ""
        ).strip()
        endpoint = override or OPENAI_CHAT_URL
        model = model_raw or DEFAULT_OPENAI_MODEL
        headers = None
    return {
        "llm_provider": provider,
        "llm_key": key,
        "llm_endpoint": endpoint,
        "llm_model": model,
        "llm_headers": headers,
    }


def _choice(name: str, default: str, allowed: tuple[str, ...]) -> str:
    """A value read from the environment and kept inside a small fixed set."""
    raw = (os.environ.get(name) or "").strip().casefold()
    if not raw:
        return default
    if raw in allowed:
        return raw
    logger.warning("%s=%r is not one of %s so %s is used", name, raw, ", ".join(allowed), default)
    return default


def _number(name: str, default: float, low: float, high: float) -> float:
    """A number read from the environment and kept inside a sane range."""
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return min(high, max(low, float(raw)))
    except ValueError:
        return default


def load_env_file(path: str | Path = ".env") -> None:
    """Reads `KEY=VALUE` lines into the environment, never overriding a real value.

    The keys live in `.env`, which git ignores, so a checkout has no key at all and a
    run gets one only from the machine it is on.
    """
    target = Path(path)
    if not target.exists():
        return
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        logger.warning("could not read %s", target)
        return
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, _, value = text.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _seconds(settings: "Settings", env: str, field: str, low: float, high: float) -> "Settings":
    """A duration read from the environment and kept inside a sane range."""
    raw = os.environ.get(env)
    if not raw:
        return settings
    try:
        value = float(raw)
    except ValueError:
        return settings
    return replace(settings, **{field: timedelta(seconds=min(high, max(low, value)))})



@dataclass(frozen=True)
class Settings:
    books: tuple[str, ...] = ("goldbet", "pinnacle")
    min_profit: Decimal = Decimal("0.005")
    # Hard product cap for value-bet middles: never wider than one line step.
    max_middle_gap: Decimal | None = Decimal("1")
    max_leg_age: timedelta = timedelta(seconds=10)
    require_score: bool = True
    # Fallback when the sport is unknown. Prefer score_tolerance_for(sport).
    score_tolerance: int = DEFAULT_SCORE_TOLERANCE
    # Per-sport tip/match lag (one side only). Soccer/Tennis stay exact by default.
    soccer_score_tolerance: int = 0
    basketball_score_tolerance: int = 2
    tennis_score_tolerance: int = 0
    pinnacle_rps: float = 20
    pinnacle_refresh: float = 1.0
    loop_interval: float = 0.05
    pinnacle_base: str = "https://pinnapi.com"
    pinnacle_key: str = ""
    # direct: this process owns the WebSocket/REST. hub: one central process does.
    pinnacle_source: str = DEFAULT_PINNACLE_SOURCE
    pinnacle_hub_url: str = DEFAULT_PINNACLE_HUB_URL
    pinnacle_hub_bind: str = DEFAULT_PINNACLE_HUB_BIND
    pinnacle_hub_port: int = DEFAULT_PINNACLE_HUB_PORT
    pinnacle_hub_interval: float = DEFAULT_PINNACLE_HUB_INTERVAL
    pinnacle_hub_token: str = ""
    goldbet_path: str = ""
    goldbet_proxy: str = ""
    goldbet_interval: float = 1.0
    # Soft book collector: goldbet (Edge/TLS) or oddsapi (Odds-API.io WebSocket).
    soft_source: str = DEFAULT_SOFT_SOURCE
    oddsapi_key: str = ""
    oddsapi_ws: str = DEFAULT_ODDSAPI_WS
    oddsapi_rest: str = DEFAULT_ODDSAPI_REST
    oddsapi_markets: str = DEFAULT_ODDSAPI_MARKETS
    oddsapi_sports: str = DEFAULT_ODDSAPI_SPORTS
    oddsapi_bookie: str = DEFAULT_ODDSAPI_BOOKIE
    # Live page + /api/tips bind port (use a second port when comparing two scanners).
    page_port: int = DEFAULT_PAGE_PORT
    # Integer totals/spreads push; without a push model they leave tips.
    block_integer_tips: bool = True
    # Tips only when Goldbet is strictly longer than same-side Pinnacle.
    require_goldbet_longer: bool = True
    clv_sample_after: timedelta = timedelta(seconds=60)
    goldbet_fetch: str = DEFAULT_GOLDBET_FETCH
    goldbet_tls_impersonate: str = DEFAULT_GOLDBET_IMPERSONATE
    alias_path: str = "data/aliases.json"
    # The background resolver learns the team names the score cannot link. It only
    # reads the key from the environment, never asks twice about one pair, and stays
    # idle without a key. SUREBET_LLM_DRYRUN=1 keeps it logging only.
    # Provider defaults to OpenRouter; OpenAI stays available via SUREBET_LLM_PROVIDER=openai.
    llm_enabled: bool = True
    llm_dry_run: bool = False
    llm_provider: str = DEFAULT_LLM_PROVIDER
    llm_key: str = ""
    llm_endpoint: str = OPENROUTER_CHAT_URL
    llm_model: str = DEFAULT_OPENROUTER_MODEL
    llm_timeout: float = 15.0
    llm_max_per_hour: int = 300
    llm_workers: int = 2
    llm_retry_max: int = 4
    llm_min_confidence: float = 0.85
    llm_headers: dict[str, str] | None = None
    # The client bets the goldbet leg only, so the server has to vouch for the
    # reference leg it never sees: how old it may be, how quiet the socket may get,
    # and how long a snapshot may not overwrite a fresher push.
    pinnacle_confirm: bool = True
    pinnacle_leg_max_age: timedelta = timedelta(seconds=10)
    # Soft-book tip age: older Goldbet prices are usually already shorter on site.
    # Kept under max_leg_age (10s) but above a single slow page/detail round (~1–2s),
    # so tips are not held as goldbet_stale while the board still compares the legs.
    goldbet_leg_max_age: timedelta = timedelta(seconds=8)
    pinnacle_ws_max_silence: timedelta = timedelta(seconds=20)
    pinnacle_protect: timedelta = timedelta(seconds=3)
    # When a book stays empty (or the socket stays quiet) this long, force a recover.
    watchdog_enabled: bool = True
    watchdog_dead: timedelta = timedelta(seconds=120)
    watchdog_cooldown: timedelta = timedelta(seconds=180)

    def score_tolerance_for(self, sport: str) -> int:
        """Points of one-side live lag allowed for this sport when matching or opening tips."""
        key = (sport or "").strip()
        if key == "Soccer":
            return int(self.soccer_score_tolerance)
        if key == "Basketball":
            return int(self.basketball_score_tolerance)
        if key == "Tennis":
            return int(self.tennis_score_tolerance)
        return int(self.score_tolerance)

    def score_tolerances_map(self) -> dict[str, int]:
        """Sport → tolerance table for the matcher (keeps tip and match rules aligned)."""
        return {
            "Soccer": int(self.soccer_score_tolerance),
            "Basketball": int(self.basketball_score_tolerance),
            "Tennis": int(self.tennis_score_tolerance),
        }

    @classmethod
    def from_env(cls) -> "Settings":
        fallback = int(_number("SUREBET_SCORE_TOLERANCE", float(DEFAULT_SCORE_TOLERANCE), 0.0, 10.0))
        settings = cls(
            pinnacle_key=(os.environ.get("PINNAPI_KEY") or "").strip(),
            pinnacle_base=os.environ.get("PINNAPI_BASE", "https://pinnapi.com"),
            pinnacle_source=_choice("SUREBET_PINNACLE_SOURCE", DEFAULT_PINNACLE_SOURCE, PINNACLE_SOURCES),
            pinnacle_hub_url=(os.environ.get("SUREBET_PINNACLE_HUB_URL") or DEFAULT_PINNACLE_HUB_URL).strip(),
            pinnacle_hub_bind=(os.environ.get("SUREBET_PINNACLE_HUB_BIND") or DEFAULT_PINNACLE_HUB_BIND).strip(),
            pinnacle_hub_port=int(
                _number("SUREBET_PINNACLE_HUB_PORT", float(DEFAULT_PINNACLE_HUB_PORT), 1.0, 65535.0)
            ),
            pinnacle_hub_interval=_number(
                "SUREBET_PINNACLE_HUB_INTERVAL",
                DEFAULT_PINNACLE_HUB_INTERVAL,
                0.02,
                5.0,
            ),
            pinnacle_hub_token=(os.environ.get("SUREBET_PINNACLE_HUB_TOKEN") or "").strip(),
            goldbet_path=os.environ.get("GOLDBET_SNAPSHOT", ""),
            goldbet_proxy=os.environ.get("SUREBET_GOLDBET_PROXY", "socks5://127.0.0.1:1080"),
            goldbet_fetch=_choice("SUREBET_GOLDBET_FETCH", DEFAULT_GOLDBET_FETCH, GOLDBET_FETCH_MODES),
            goldbet_tls_impersonate=(
                os.environ.get("SUREBET_GOLDBET_TLS_IMPERSONATE", "").strip()
                or DEFAULT_GOLDBET_IMPERSONATE
            ),
            soft_source=_choice("SUREBET_SOFT_SOURCE", DEFAULT_SOFT_SOURCE, SOFT_SOURCES),
            oddsapi_key=(
                os.environ.get("ODDSAPI_KEY") or os.environ.get("ODDS_API_KEY") or ""
            ).strip(),
            oddsapi_ws=(os.environ.get("ODDSAPI_WS_URL") or DEFAULT_ODDSAPI_WS).strip(),
            oddsapi_rest=(os.environ.get("ODDSAPI_REST_URL") or DEFAULT_ODDSAPI_REST).strip(),
            oddsapi_markets=(
                os.environ.get("ODDSAPI_MARKETS") or DEFAULT_ODDSAPI_MARKETS
            ).strip(),
            oddsapi_sports=(
                os.environ.get("ODDSAPI_SPORTS") or DEFAULT_ODDSAPI_SPORTS
            ).strip(),
            oddsapi_bookie=(
                os.environ.get("ODDSAPI_BOOKIE") or DEFAULT_ODDSAPI_BOOKIE
            ).strip(),
            page_port=int(_number("SUREBET_PAGE_PORT", float(DEFAULT_PAGE_PORT), 1.0, 65535.0)),
            alias_path=os.environ.get("SUREBET_ALIASES", "data/aliases.json"),
            llm_enabled=_flag("SUREBET_LLM_RESOLVE", True),
            llm_dry_run=_flag("SUREBET_LLM_DRYRUN", False),
            **_llm_from_env(),
            llm_timeout=_number("SUREBET_LLM_TIMEOUT", 15.0, 1.0, 120.0),
            llm_max_per_hour=int(_number("SUREBET_LLM_MAX_PER_HOUR", 300.0, 0.0, 100000.0)),
            llm_workers=int(_number("SUREBET_LLM_WORKERS", 2.0, 1.0, 16.0)),
            llm_retry_max=int(_number("SUREBET_LLM_RETRY_MAX", 4.0, 0.0, 20.0)),
            llm_min_confidence=_number("SUREBET_LLM_MIN_CONFIDENCE", 0.85, 0.0, 1.0),
            require_score=_flag("SUREBET_REQUIRE_SCORE", True),
            score_tolerance=fallback,
            soccer_score_tolerance=int(
                _number(
                    "SUREBET_SCORE_TOLERANCE_SOCCER",
                    float(DEFAULT_SCORE_TOLERANCE_BY_SPORT["Soccer"]),
                    0.0,
                    10.0,
                )
            ),
            basketball_score_tolerance=int(
                _number(
                    "SUREBET_SCORE_TOLERANCE_BASKETBALL",
                    float(fallback),
                    0.0,
                    10.0,
                )
            ),
            tennis_score_tolerance=int(
                _number(
                    "SUREBET_SCORE_TOLERANCE_TENNIS",
                    float(DEFAULT_SCORE_TOLERANCE_BY_SPORT["Tennis"]),
                    0.0,
                    10.0,
                )
            ),
            pinnacle_confirm=_flag("SUREBET_PINNACLE_CONFIRM", True),
            watchdog_enabled=_flag("SUREBET_WATCHDOG", True),
            block_integer_tips=_flag("SUREBET_BLOCK_INTEGER_TIPS", True),
            require_goldbet_longer=_flag("SUREBET_REQUIRE_GOLDBET_LONGER", True),
        )
        settings = _seconds(settings, "SUREBET_PINNACLE_LEG_MAX_AGE", "pinnacle_leg_max_age", 0.0, 60.0)
        settings = _seconds(settings, "SUREBET_GOLDBET_LEG_MAX_AGE", "goldbet_leg_max_age", 0.0, 60.0)
        settings = _seconds(settings, "SUREBET_PINNACLE_WS_SILENCE", "pinnacle_ws_max_silence", 0.0, 600.0)
        settings = _seconds(settings, "SUREBET_PINNACLE_PROTECT", "pinnacle_protect", 0.0, 60.0)
        settings = _seconds(settings, "SUREBET_WATCHDOG_DEAD", "watchdog_dead", 30.0, 3600.0)
        settings = _seconds(settings, "SUREBET_WATCHDOG_COOLDOWN", "watchdog_cooldown", 30.0, 3600.0)
        settings = _seconds(settings, "SUREBET_CLV_SAMPLE_AFTER", "clv_sample_after", 5.0, 3600.0)
        if os.environ.get("SUREBET_MIN_PROFIT"):
            settings = replace(settings, min_profit=Decimal(os.environ["SUREBET_MIN_PROFIT"]))
        raw_gap = os.environ.get("SUREBET_MAX_MIDDLE_GAP")
        if raw_gap is not None:
            text = raw_gap.strip().casefold()
            if text in {"", "none", "off", "unlimited"}:
                # Value-bet middles stay capped: unlimited is refused.
                logger.warning("SUREBET_MAX_MIDDLE_GAP=%r is not allowed; using 1", raw_gap)
                settings = replace(settings, max_middle_gap=Decimal("1"))
            else:
                try:
                    gap = Decimal(text.replace(",", "."))
                except InvalidOperation:
                    pass
                else:
                    gap = max(Decimal(0), gap)
                    if gap > Decimal("1"):
                        logger.warning(
                            "SUREBET_MAX_MIDDLE_GAP=%s exceeds 1; capped at 1", gap
                        )
                        gap = Decimal("1")
                    settings = replace(settings, max_middle_gap=gap)
        if os.environ.get("SUREBET_MAX_LEG_AGE"):
            settings = replace(
                settings,
                max_leg_age=timedelta(seconds=float(os.environ["SUREBET_MAX_LEG_AGE"])),
            )
        raw_rps = os.environ.get("SUREBET_PINNACLE_RPS")
        if raw_rps:
            settings = replace(settings, pinnacle_rps=min(30.0, max(1.0, float(raw_rps))))
        raw_refresh = os.environ.get("SUREBET_PINNACLE_REFRESH")
        if raw_refresh:
            settings = replace(
                settings,
                pinnacle_refresh=min(60.0, max(0.0, float(raw_refresh))),
            )
        raw_interval = os.environ.get("SUREBET_GOLDBET_INTERVAL")
        if raw_interval:
            settings = replace(
                settings,
                goldbet_interval=min(30.0, max(0.0, float(raw_interval))),
            )
        return settings
