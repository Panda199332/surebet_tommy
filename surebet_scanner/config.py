"""Scanner settings. The API key is read only from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().casefold() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    books: tuple[str, ...] = ("goldbet", "pinnacle")
    min_profit: Decimal = Decimal("0.005")
    max_leg_age: timedelta = timedelta(seconds=8)
    require_score: bool = True
    pinnacle_rps: float = 20
    pinnacle_refresh: float = 2.0
    loop_interval: float = 0.05
    pinnacle_base: str = "https://pinnapi.com"
    pinnacle_key: str = ""
    goldbet_path: str = ""
    goldbet_proxy: str = ""
    goldbet_interval: float = 1.5
    alias_path: str = "data/aliases.json"

    @classmethod
    def from_env(cls) -> "Settings":
        settings = cls(
            pinnacle_key=os.environ.get("PINNAPI_KEY", ""),
            pinnacle_base=os.environ.get("PINNAPI_BASE", "https://pinnapi.com"),
            goldbet_path=os.environ.get("GOLDBET_SNAPSHOT", ""),
            goldbet_proxy=os.environ.get("SUREBET_GOLDBET_PROXY", "socks5://127.0.0.1:1080"),
            alias_path=os.environ.get("SUREBET_ALIASES", "data/aliases.json"),
            require_score=_flag("SUREBET_REQUIRE_SCORE", True),
        )
        if os.environ.get("SUREBET_MIN_PROFIT"):
            settings = replace(settings, min_profit=Decimal(os.environ["SUREBET_MIN_PROFIT"]))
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
