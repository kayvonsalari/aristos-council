"""The scan's rule, read from ``data/bargain_scan.yaml`` (tracked, so it restores with the repo)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_PATH = REPO_ROOT / "data" / "bargain_scan.yaml"
DATA_DIR_ENV = "ARISTOS_BARGAIN_SCAN_DIR"


def data_dir() -> Path:
    """Where the scan keeps its local, git-ignored state."""
    override = os.environ.get(DATA_DIR_ENV, "").strip()
    return Path(override) if override else REPO_ROOT / "data" / "local" / "bargain_scan"


@dataclass(frozen=True)
class Thresholds:
    min_fall_pct: float = 25.0
    min_price_days: int = 150
    max_price_age_days: int = 7
    liquidity_days: int = 60
    min_median_traded_eur: float = 250_000.0
    max_debt_to_operating_profit: float = 2.0
    max_forecast_cut_pct: float = -5.0
    min_pe_years_average: int = 3
    min_pe_years_keep: int = 5
    pe_cap: float = 80.0
    pe_floor: float = 3.0
    week_drop_pct: float = 10.0
    not_checked_weeks_before_drop: int = 4


@dataclass(frozen=True)
class Units:
    fundamentals_cost: int = 10
    per_run_stop: int = 500
    monthly_cap: int = 20_000
    history_max_age_days: int = 400


@dataclass(frozen=True)
class Why:
    enabled: bool = True
    max_lines: int = 12
    model: str = "sonnet"
    timeout_seconds: int = 240


@dataclass(frozen=True)
class HoldingsRule:
    """When a holding is "worth a look: possible switch". See docs/BARGAIN_SCAN.md."""
    enabled: bool = True
    forecast_margin_pts: float = 5.0       # the alternative's forecast change is better by at least this
    valuation_margin_pts: float = 15.0     # ... its price against its own average is lower by at least this
    upside_margin_pts: float = 15.0        # ... its analyst upside is higher by at least this
    min_measures: int = 3                  # measures both companies must have (there are three)
    min_analysts_alternative: int = 3      # an alternative followed by fewer analysts is not offered
    breakeven_band_pct: float = 2.0        # a gain or loss smaller than this reads "about break-even"


@dataclass(frozen=True)
class Config:
    thresholds: Thresholds = field(default_factory=Thresholds)
    units: Units = field(default_factory=Units)
    why: Why = field(default_factory=Why)
    holdings: HoldingsRule = field(default_factory=HoldingsRule)
    regions: dict = field(default_factory=dict)            # region -> listing country codes
    home_countries: dict = field(default_factory=dict)     # region -> Yahoo country names
    offshore_seats: tuple = ()
    exclusions: dict = field(default_factory=dict)         # ticker -> reason
    chip_names: tuple = ()
    chip_ai_extra: dict = field(default_factory=dict)      # ticker -> label
    financial_sectors: tuple = ("Financial Services", "Financials", "Financial")
    todoist_project: str = "Finances"

    def region_of_listing(self, country_code: str) -> Optional[str]:
        for region, codes in self.regions.items():
            if country_code in codes:
                return region
        return None

    def region_of_home(self, country: str) -> Optional[str]:
        for region, names in self.home_countries.items():
            if country in names:
                return region
        return None

    def chip_regex(self) -> Optional[re.Pattern]:
        if not self.chip_names:
            return None
        return re.compile(r"\b(" + "|".join(re.escape(n) for n in self.chip_names) + r")\b",
                          re.IGNORECASE)


def load_config(path: Optional[Path] = None) -> Config:
    raw = yaml.safe_load((path or CONFIG_PATH).read_text(encoding="utf-8")) or {}
    return Config(
        thresholds=Thresholds(**(raw.get("thresholds") or {})),
        units=Units(**(raw.get("units") or {})),
        why=Why(**(raw.get("why") or {})),
        holdings=HoldingsRule(**(raw.get("holdings") or {})),
        regions={k: [str(c) for c in v] for k, v in (raw.get("regions") or {}).items()},
        home_countries=dict(raw.get("home_countries") or {}),
        offshore_seats=tuple(raw.get("offshore_seats") or ()),
        exclusions={str(e["ticker"]): str(e.get("reason", "")) for e in (raw.get("exclusions") or [])},
        chip_names=tuple(str(n) for n in (raw.get("chip_names") or ())),
        chip_ai_extra={str(k): str(v) for k, v in (raw.get("chip_ai_extra") or {}).items()},
        financial_sectors=tuple(raw.get("financial_sectors") or ("Financial Services",)),
        todoist_project=str((raw.get("todoist") or {}).get("project") or "Finances"),
    )
