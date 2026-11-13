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


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().casefold() in {"1", "true", "yes", "on"}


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
    max_middle_gap: Decimal | None = Decimal("1")
    max_leg_age: timedelta = timedelta(seconds=10)
    require_score: bool = True
    pinnacle_rps: float = 20
    pinnacle_refresh: float = 1.0
    loop_interval: float = 0.05
    pinnacle_base: str = "https://pinnapi.com"
    pinnacle_key: str = ""
    goldbet_path: str = ""
    goldbet_proxy: str = ""
    goldbet_interval: float = 1.5
    goldbet_fetch: str = DEFAULT_GOLDBET_FETCH
    goldbet_tls_impersonate: str = DEFAULT_GOLDBET_IMPERSONATE
    alias_path: str = "data/aliases.json"
    # The background resolver learns the team names the score cannot link. It only
    # reads the key from the environment, never asks twice about one pair, and stays
    # in a dry run until it is switched on, so an unset key changes nothing.
    llm_enabled: bool = True
    llm_dry_run: bool = True
    llm_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_timeout: float = 15.0
    llm_max_per_hour: int = 120
    # The client bets the goldbet leg only, so the server has to vouch for the
    # reference leg it never sees: how old it may be, how quiet the socket may get,
    # and how long a snapshot may not overwrite a fresher push.
    pinnacle_confirm: bool = True
    pinnacle_leg_max_age: timedelta = timedelta(seconds=6)
    pinnacle_ws_max_silence: timedelta = timedelta(seconds=20)
    pinnacle_protect: timedelta = timedelta(seconds=3)


    @classmethod
    def from_env(cls) -> "Settings":
        settings = cls(
            pinnacle_key=os.environ.get("PINNAPI_KEY", ""),
            pinnacle_base=os.environ.get("PINNAPI_BASE", "https://pinnapi.com"),
            goldbet_path=os.environ.get("GOLDBET_SNAPSHOT", ""),
            goldbet_proxy=os.environ.get("SUREBET_GOLDBET_PROXY", "socks5://127.0.0.1:1080"),
            goldbet_fetch=_choice("SUREBET_GOLDBET_FETCH", DEFAULT_GOLDBET_FETCH, GOLDBET_FETCH_MODES),
            goldbet_tls_impersonate=(
                os.environ.get("SUREBET_GOLDBET_TLS_IMPERSONATE", "").strip()
                or DEFAULT_GOLDBET_IMPERSONATE
            ),
            alias_path=os.environ.get("SUREBET_ALIASES", "data/aliases.json"),
            llm_enabled=_flag("SUREBET_LLM_RESOLVE", True),
            llm_dry_run=_flag("SUREBET_LLM_DRYRUN", True),
            llm_key=(
                os.environ.get("OPENAI_API_KEY") or os.environ.get("SUREBET_OPENAI_KEY") or ""
            ).strip(),
            llm_model=(os.environ.get("SUREBET_LLM_MODEL") or "gpt-4o-mini").strip(),
            llm_timeout=_number("SUREBET_LLM_TIMEOUT", 15.0, 1.0, 120.0),
            llm_max_per_hour=int(_number("SUREBET_LLM_MAX_PER_HOUR", 120.0, 0.0, 100000.0)),
            require_score=_flag("SUREBET_REQUIRE_SCORE", True),
            pinnacle_confirm=_flag("SUREBET_PINNACLE_CONFIRM", True),
        )
        settings = _seconds(settings, "SUREBET_PINNACLE_LEG_MAX_AGE", "pinnacle_leg_max_age", 0.0, 60.0)
        settings = _seconds(settings, "SUREBET_PINNACLE_WS_SILENCE", "pinnacle_ws_max_silence", 0.0, 600.0)
        settings = _seconds(settings, "SUREBET_PINNACLE_PROTECT", "pinnacle_protect", 0.0, 60.0)
        if os.environ.get("SUREBET_MIN_PROFIT"):
            settings = replace(settings, min_profit=Decimal(os.environ["SUREBET_MIN_PROFIT"]))
        raw_gap = os.environ.get("SUREBET_MAX_MIDDLE_GAP")
        if raw_gap is not None:
            text = raw_gap.strip().casefold()
            if text in {"", "none", "off", "unlimited"}:
                settings = replace(settings, max_middle_gap=None)
            else:
                try:
                    gap = Decimal(text.replace(",", "."))
                except InvalidOperation:
                    pass
                else:
                    settings = replace(settings, max_middle_gap=max(Decimal(0), gap))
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
