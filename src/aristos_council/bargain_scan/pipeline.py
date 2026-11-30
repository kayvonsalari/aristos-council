"""One scan, start to finish: universe -> prices -> accounts -> analysts -> profit history ->
the list. Orchestration only: the tests are in ``rules.py``, the network in ``fetch.py``.

The lean order of work is what keeps the EODHD bill small. Yahoo answers everything it can for
free; EODHD is asked only for the long profit history of a company that has reached the last
step and has no stored record, largest falls first, under the per-run stop and the monthly cap.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import pandas as pd

from . import rules
from .config import Config
from .fetch import EodhdRefused
from .units import UnitLedger


class Store:
    """The scan's local state: stored EODHD records, the list, the owner's holdings marker."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.eodhd_dir = root / "eodhd"
        self.state_dir = root / "state"
        self.reports_dir = root / "reports"
        for folder in (self.eodhd_dir, self.state_dir, self.reports_dir):
            folder.mkdir(parents=True, exist_ok=True)

    def _eodhd_path(self, symbol: str) -> Path:
        return self.eodhd_dir / (symbol.replace("/", "_") + ".json")

    def eodhd(self, symbol: str) -> Optional[dict]:
        path = self._eodhd_path(symbol)
        return json.loads(path.read_text()) if path.exists() else None

    def eodhd_age_days(self, symbol: str) -> Optional[int]:
        path = self._eodhd_path(symbol)
        if not path.exists():
            return None
        return (datetime.now() - datetime.fromtimestamp(path.stat().st_mtime)).days

    def save_eodhd(self, symbol: str, document: dict) -> None:
        self._eodhd_path(symbol).write_text(json.dumps(document))

    def previous_list(self, before: date) -> Optional[dict]:
        """The newest saved list dated BEFORE ``before``, so a rerun on the same day compares
        against the same baseline and reproduces the same report."""
        saved = sorted(p for p in self.state_dir.glob("list_*.json")
                       if p.stem.split("_", 1)[1] < before.isoformat())
        return json.loads(saved[-1].read_text(encoding="utf-8")) if saved else None

    def save_list(self, day: date, companies: dict, extra: dict) -> Path:
        path = self.state_dir / f"list_{day.isoformat()}.json"
        path.write_text(json.dumps({"as_of": day.isoformat(), **extra, "companies": companies},
                                   indent=1, ensure_ascii=False), encoding="utf-8")
        return path

    def owned_phrases(self) -> list[str]:
        """Names (or tickers) of companies the owner holds: one per line, local and never committed."""
        path = self.root / "owned.txt"
        if not path.exists():
            return []
        return [line.strip().lower() for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.startswith("#")]


@dataclass
class ScanResult:
    today: date
    rows: dict = field(default_factory=dict)          # ticker -> everything known about it
    passing: list = field(default_factory=list)       # tickers, cheapest against own average first
    funnel: dict = field(default_factory=dict)
    waiting: list = field(default_factory=list)       # tickers still owed an EODHD lookup
    stop: str = ""                                    # why EODHD lookups stopped early, if they did
    units_run: int = 0
    units_month: int = 0
    lookups: int = 0
    notes: list = field(default_factory=list)


def _owned(name: str, ticker: str, yahoo: str, phrases: list[str]) -> bool:
    import re
    text = (name or "").lower()
    for phrase in phrases:
        if phrase in (ticker.lower(), yahoo.lower()):
            return True
        if re.search(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", text):
            return True
    return False


def run_scan(cfg: Config, sources, store: Store, ledger: UnitLedger, *, today: date,
             use_eodhd: bool = True, log=print) -> ScanResult:
    t = cfg.thresholds
    now = pd.Timestamp(today)
    result = ScanResult(today=today)

    # ---- universe ---------------------------------------------------------------------
    universe = sources.universe()
    universe["region"] = universe.country.map(cfg.region_of_listing)
    universe = universe[universe.region.notna() & ~universe.ticker.isin(cfg.exclusions)].copy()
    chip_regex = cfg.chip_regex()
    owned = store.owned_phrases()
    log(f"universe: {len(universe)} companies")

    # ---- step 1: price and trading ----------------------------------------------------
    tickers = universe.yahoo_ticker.tolist()
    closes, volumes = sources.daily(tickers)
    if closes.empty:
        raise RuntimeError("no prices came back from Yahoo")
    last_day = closes.index.max()
    rates = sources.fx_to_eur(sorted({c for c in universe.currency.dropna().unique()} |
                                     {"USD", "GBP"}))
    usd_eur = rates.get("USD")
    rows: dict[str, dict] = {}
    for record in universe.to_dict("records"):
        yahoo = record["yahoo_ticker"]
        row = {"ticker": record["ticker"], "yahoo": yahoo, "name": record["name"],
               "listing_region": record["region"], "region": record["region"],
               "index_country": record["country"], "sector": record.get("sector"),
               "industry": record.get("industry")}
        size_usd = rules.num(record.get("market_cap_usd"))
        row["size_eur_m"] = size_usd * usd_eur / 1e6 if size_usd and usd_eur else None
        industry = f"{record.get('industry') or ''} {record.get('gics_industry') or ''}"
        if record["ticker"] in cfg.chip_ai_extra:
            row["chip_ai"] = cfg.chip_ai_extra[record["ticker"]]
        elif "semiconductor" in industry.lower() or (chip_regex and chip_regex.search(str(record["name"]))):
            row["chip_ai"] = "chip-related"
        else:
            row["chip_ai"] = ""
        row["owned"] = _owned(str(record["name"]), record["ticker"], yahoo, owned)
        has_prices = yahoo in closes.columns and closes[yahoo].notna().sum() > 0
        currency, divisor = record.get("currency"), 1.0
        if has_prices and record.get("market") == "LSE":
            currency = sources.quote_currency(yahoo) or currency
        if currency in ("GBp", "GBX"):
            currency, divisor = "GBP", 100.0
        row.update(rules.price_stats(closes[yahoo] if has_prices else None,
                                     volumes[yahoo] if yahoo in volumes.columns else None,
                                     last_day, fx_to_eur=rates.get(currency),
                                     price_divisor=divisor, t=t))
        rows[record["ticker"]] = row
    if hasattr(sources, "flush"):
        sources.flush()
    evaluated = [r for r in rows.values() if not r.get("price_note")]
    liquid = [r for r in evaluated if (r.get("median_traded_eur") or 0) >= t.min_median_traded_eur]
    fallen = [r for r in liquid if r["pct_below_high"] >= t.min_fall_pct]
    log(f"step 1: {len(evaluated)} priced, {len(liquid)} trade enough, {len(fallen)} down {t.min_fall_pct:.0f}%+")
    if len(evaluated) < 0.5 * len(rows):
        raise RuntimeError(f"Yahoo returned prices for only {len(evaluated)} of {len(rows)} companies")

    # ---- steps 2 and 3: accounts ------------------------------------------------------
    missing_accounts = 0
    for count, row in enumerate(fallen):
        document = sources.accounts(row["yahoo"])
        if document is None:
            missing_accounts += 1
        row.update(rules.account_tests(document))
        row["is_financial"] = (row.get("sector") or "") in cfg.financial_sectors
        if count and count % 250 == 0:
            log(f"  accounts: {count} of {len(fallen)}")
    profitable = [r for r in fallen if r.get("profit3") is True]
    debt_ok = [r for r in profitable if not r["is_financial"] and r.get("debt_ratio") is not None
               and r["debt_ratio"] <= t.max_debt_to_operating_profit]
    log(f"steps 2-3: {len(profitable)} profitable three years, {len(debt_ok)} pass the debt test")

    # ---- analysts (Yahoo) -------------------------------------------------------------
    for count, row in enumerate(debt_ok):
        document = sources.info(row["yahoo"])
        info = (document or {}).get("info") or {}
        row["coverage"] = rules.coverage(document)
        row["_info_doc"] = document
        row["home_country"] = info.get("country") or ""
        row["sector"] = info.get("sector") or row.get("sector")    # Yahoo's label, as the holdings check uses
        row["long_name"] = info.get("longName") or row["name"]
        row["price_ccy"] = info.get("currency") or ""
        row["accounts_ccy"] = info.get("financialCurrency") or row["price_ccy"]
        row["yahoo_forward_pe"] = rules.num(info.get("forwardPE"))
        row["n_analysts"] = rules.num(info.get("numberOfAnalystOpinions"))
        target = rules.num(info.get("targetMeanPrice"))
        row["analyst_upside_pct"] = (target / row["price"] - 1) * 100 if target and row.get("price") else None
        if (info.get("sector") or "") in cfg.financial_sectors:
            row["is_financial"] = True
        if row["size_eur_m"] is None and info.get("marketCap") and rates.get(row["price_ccy"].replace("GBp", "GBP")):
            scale = 0.01 if row["price_ccy"] in ("GBp", "GBX") else 1.0
            row["size_eur_m"] = info["marketCap"] * scale * rates[row["price_ccy"].replace("GBp", "GBP")] / 1e6
        home_region = cfg.region_of_home(row["home_country"])
        if home_region and row["home_country"] not in cfg.offshore_seats:
            row["region"] = home_region
        if not row["owned"] and owned:
            row["owned"] = _owned(row["long_name"], row["ticker"], row["yahoo"], owned)
        if count and count % 250 == 0:
            log(f"  analyst data: {count} of {len(debt_ok)}")
    covered = [r for r in debt_ok if r["coverage"] == rules.COVERED and not r["is_financial"]]
    for row in covered:
        row.update(rules.forecast_test(row["_info_doc"], None,
                                       days_since_high=row["days_since_high"], today=now))
    log(f"analysts: {len(covered)} covered, "
        f"{sum(1 for r in debt_ok if r['coverage'] == rules.NO_COVER)} with no cover")

    # ---- EODHD: the long profit history, only where it is missing ---------------------
    # Asked only for a company that could still pass: forecast not cut (or not readable from
    # Yahoo, where a fresh EODHD record is the fallback) and home country inside the markets.
    def worth_asking(row: dict) -> bool:
        if row["ticker"].endswith(".MI"):
            return False                     # Milan is refused by the plan
        if row.get("home_country") and cfg.region_of_home(row["home_country"]) is None:
            return False
        change = row.get("fc_change_pct")
        return change is None or change >= t.max_forecast_cut_pct

    fresh: dict[str, dict] = {}
    new_names, stale_names = [], []
    for row in covered:
        if not worth_asking(row):
            continue
        age = store.eodhd_age_days(row["ticker"])
        if age is None:
            new_names.append(row)
        elif age > cfg.units.history_max_age_days:
            stale_names.append(row)
    queue = (sorted(new_names, key=lambda r: -r["pct_below_high"]) +
             sorted(stale_names, key=lambda r: -r["pct_below_high"]))
    result.funnel["lookups_needed"] = len(queue)
    cost = cfg.units.fundamentals_cost
    for position, row in enumerate(queue):
        refusal = None if not use_eodhd else ledger.refusal(cost)
        if not use_eodhd or refusal is not None or result.stop:
            if use_eodhd and not result.stop:
                result.stop = refusal.sentence
            if store.eodhd(row["ticker"]) is None:
                row["awaiting_lookup"] = True
                result.waiting.append(row["ticker"])
            continue
        ledger.spend(cost, f"fundamentals {row['ticker']}")
        try:
            document = sources.eodhd(row["ticker"])
        except EodhdRefused as refused:
            result.stop = str(refused)
            if store.eodhd(row["ticker"]) is None:
                row["awaiting_lookup"] = True
                result.waiting.append(row["ticker"])
            continue
        result.lookups += 1
        if "_error" in document and store.eodhd(row["ticker"]) is not None:
            continue                         # keep the older good record
        store.save_eodhd(row["ticker"], document)
        fresh[row["ticker"]] = document
        if result.lookups % 50 == 0:
            log(f"  EODHD lookups: {result.lookups} ({ledger.run_units} units)")
    result.units_run, result.units_month = ledger.run_units, ledger.month_units
    if not use_eodhd and result.waiting:
        result.notes.append(f"Dry run: {len(result.waiting)} companies would need an EODHD lookup "
                            f"({len(result.waiting) * cost:,} units).")

    # ---- steps 4 and 5 ----------------------------------------------------------------
    need_history = [r for r in covered if store.eodhd(r["ticker"]) is not None]
    monthly = sources.monthly([r["yahoo"] for r in need_history]) if need_history else pd.DataFrame()
    if len(monthly):
        monthly.index = pd.to_datetime(monthly.index).tz_localize(None)
    for row in covered:
        document = store.eodhd(row["ticker"])
        if row.get("fc_change_pct") is None and row["ticker"] in fresh:
            row.update(rules.forecast_test(row["_info_doc"], fresh[row["ticker"]],
                                           days_since_high=row["days_since_high"], today=now))
        if document is None:
            if not row["ticker"].endswith(".MI") and not row.get("awaiting_lookup"):
                row["pe_note"] = "no stored profit history"
            elif row["ticker"].endswith(".MI"):
                row["pe_note"] = "Milan listing: EODHD has no profit history on this plan"
            continue
        row.update(rules.valuation_test(
            price=row["price"], price_ccy=row["price_ccy"] or "", accounts_ccy=row["accounts_ccy"] or "",
            eps_next=row.get("eps_next_now"), yahoo_forward_pe=row.get("yahoo_forward_pe"),
            eodhd_doc=document, fy_ends=row.get("fy_ends") or "",
            monthly=monthly[row["yahoo"]] if row["yahoo"] in monthly.columns else None,
            fx_series=sources.fx_monthly, today=now, t=t))
        if row.get("fwd_pe") is not None and row.get("avg_pe"):
            row["fwd_vs_avg_pct"] = (row["fwd_pe"] / row["avg_pe"] - 1) * 100

    # ---- the list ---------------------------------------------------------------------
    for row in rows.values():
        row.pop("_info_doc", None)
        outcome = rules.verdict(row, cfg)
        row["status"], row["step"], row["reason"] = outcome.status, outcome.step, outcome.reason
        if outcome.status == rules.PASS:
            row["flags"] = rules.sanity_flags(row)
        row["size_group"] = rules.size_group(row.get("size_eur_m"))
    passing = sorted((r for r in rows.values() if r["status"] == rules.PASS),
                     key=lambda r: r["fwd_vs_avg_pct"])
    for rank, row in enumerate(passing, start=1):
        row["rank"] = rank
    result.rows, result.passing = rows, [r["ticker"] for r in passing]
    result.funnel.update(universe=len(rows), priced=len(evaluated), liquid=len(liquid),
                         fallen=len(fallen), profitable=len(profitable), debt_ok=len(debt_ok),
                         covered=len(covered), passing=len(passing),
                         accounts_unreadable=missing_accounts)
    for region in cfg.regions:
        result.funnel[f"passing {region}"] = sum(1 for r in passing if r["region"] == region)
    log(f"list: {len(passing)} companies pass every test")
    return result
