"""Every test the scan applies, as pure functions. No network, no files, no clock.

Ported threshold for threshold from the one-off runs of 21-24 November 2026 (the owner's
"check 2" and "check 3"), so the weekly list is the same screen, not a cousin of it.

The three-valued rule of this repo holds here too: a test that cannot be computed is
``None`` (not evaluated), never ``False``. A company that cannot be checked is not a company
that failed.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np
import pandas as pd

from .config import Config, Thresholds

PASS, FAIL, NOT_EVALUATED = "pass", "fail", "not evaluated"


def num(value) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None


# --------------------------------------------------------------------------- #
# step 1 - price against the one-year high, and how easily it trades
# --------------------------------------------------------------------------- #
def price_stats(close: pd.Series, volume: Optional[pd.Series], last_day: pd.Timestamp, *,
                fx_to_eur: Optional[float], price_divisor: float, t: Thresholds) -> dict:
    """The fall from the highest daily close of the past year, the one-week move, and the
    median value traded per day in euros. ``note`` is non-empty when the price is not usable."""
    s = close.dropna() if close is not None else pd.Series(dtype=float)
    if len(s) == 0:
        return {"price_note": "no price data"}
    if len(s) < t.min_price_days:
        return {"price_note": f"short price history ({len(s)} days)"}
    if (last_day - s.index[-1]).days > t.max_price_age_days:
        return {"price_note": "stale price"}
    high, high_day = float(s.max()), s.idxmax()
    out = {"price": float(s.iloc[-1]), "price_date": str(s.index[-1].date()),
           "high_52w": high, "high_date": str(high_day.date()),
           "pct_below_high": float(1 - s.iloc[-1] / high) * 100,
           "days_since_high": int((s.index[-1] - high_day).days), "price_note": ""}
    before = s[s.index <= s.index[-1] - pd.Timedelta(days=7)]
    out["week_change_pct"] = (float(s.iloc[-1] / before.iloc[-1] - 1) * 100) if len(before) else None
    if volume is None or fx_to_eur is None:
        out["median_traded_eur"] = None
        return out
    v = volume.reindex(s.index)
    s_n, v_n = s.iloc[-t.liquidity_days:], v.iloc[-t.liquidity_days:]
    traded = s_n * v_n / price_divisor * fx_to_eur
    out["median_traded_eur"] = float(traded.median(skipna=True)) if traded.notna().any() else None
    out["zero_vol_days"] = int(((v_n == 0) | v_n.isna()).sum())
    return out


# --------------------------------------------------------------------------- #
# steps 2 and 3 - profit in each of the last three years; net debt against operating profit
# --------------------------------------------------------------------------- #
def account_tests(doc: Optional[dict]) -> dict:
    """``profit3`` True/False/None and ``debt_ratio`` (None when it cannot be computed).
    ``doc`` is the stored accounts record: newest year first."""
    out = {"profit3": None, "debt_ratio": None, "acct_note": "", "fy_ends": "",
           "net_income_3y": []}
    if not doc or doc.get("error") or not doc.get("net_income"):
        out["acct_note"] = "accounts not available"
        return out
    profits = doc["net_income"][:3]
    out["fy_ends"] = "|".join((doc.get("fy") or [])[:3])
    out["net_income_3y"] = profits
    if len(profits) < 3 or any(v is None for v in profits):
        out["acct_note"] = "fewer than 3 years of profit figures"
    else:
        out["profit3"] = all(v > 0 for v in profits)
    operating = (doc.get("operating_income") or [None])[0]
    debt = doc.get("net_debt")
    if debt is None and doc.get("total_debt") is not None:
        debt = doc["total_debt"] - (doc.get("cash") or 0.0)
    if debt is None or operating is None:
        out["debt_ratio"] = None
    elif debt <= 0:
        out["debt_ratio"] = 0.0
    elif operating <= 0:
        out["debt_ratio"] = float("inf")
    else:
        out["debt_ratio"] = debt / operating
    return out


# --------------------------------------------------------------------------- #
# analyst cover
# --------------------------------------------------------------------------- #
COVERED, NO_COVER, COVER_UNKNOWN = "covered", "no analyst cover", "unknown (Yahoo failed)"


def _next_year_trend(info_doc: dict) -> Optional[dict]:
    trend = info_doc.get("eps_trend")
    return trend.get("+1y") if isinstance(trend, dict) else None


def coverage(info_doc: Optional[dict]) -> str:
    """No cover = Yahoo answered, and shows neither a next-year forecast nor any analysts."""
    doc = info_doc or {"error": "missing"}
    info = doc.get("info") or {}
    trend = _next_year_trend(doc)
    current = num(trend.get("current")) if trend else None
    analysts = num(info.get("numberOfAnalystOpinions"))
    if current is not None or (analysts is not None and analysts > 0):
        return COVERED
    failed = ("error" in doc) or (not info) or ("eps_trend_error" in doc and not trend)
    return COVER_UNKNOWN if failed else NO_COVER


# --------------------------------------------------------------------------- #
# step 4 - the profit forecast is not being cut
# --------------------------------------------------------------------------- #
def forecast_window(days_since_high: int) -> int:
    """Look back as far as the fall is old: a forecast cut that predates the high is not news."""
    return 90 if days_since_high >= 75 else 60 if days_since_high >= 45 else 30 if days_since_high >= 18 else 7


def _eodhd_next_year(eodhd_doc: Optional[dict]) -> Optional[dict]:
    if not eodhd_doc or "_error" in eodhd_doc or not isinstance(eodhd_doc.get("Earnings::Trend"), dict):
        return None
    rows = sorted([v for v in eodhd_doc["Earnings::Trend"].values() if v.get("period") == "+1y"],
                  key=lambda v: v["date"])
    if not rows:
        return None
    v = rows[-1]
    return dict(end=v["date"],
                now=num(v.get("epsTrendCurrent")) or num(v.get("earningsEstimateAvg")),
                d7=num(v.get("epsTrend7daysAgo")), d30=num(v.get("epsTrend30daysAgo")),
                d60=num(v.get("epsTrend60daysAgo")), d90=num(v.get("epsTrend90daysAgo")),
                n=num(v.get("earningsEstimateNumberOfAnalysts")))


def forecast_test(info_doc: Optional[dict], fresh_eodhd_doc: Optional[dict], *,
                  days_since_high: int, today: pd.Timestamp) -> dict:
    """Next year's profit-per-share forecast now against the same forecast ``window`` days ago.

    Yahoo's forecast trail is used first (it is free and refreshed weekly); a FRESH EODHD record
    (fetched this run) is the fallback. A stored EODHD record is never used for this: its
    forecast is as old as the day it was fetched.
    """
    out = {"forecast_source": "", "forecast_window_days": forecast_window(days_since_high),
           "fc_change_pct": None, "eps_next_now": None, "eps_next_ago": None,
           "flat_trail": False, "fc_note": ""}
    trail = None
    yahoo = _next_year_trend(info_doc or {})
    if yahoo and num(yahoo.get("current")) is not None:
        trail = dict(end="", now=num(yahoo.get("current")), d7=num(yahoo.get("7daysAgo")),
                     d30=num(yahoo.get("30daysAgo")), d60=num(yahoo.get("60daysAgo")),
                     d90=num(yahoo.get("90daysAgo")), n=None)
        out["forecast_source"] = "Yahoo"
    else:
        trail = _eodhd_next_year(fresh_eodhd_doc)
        if trail is not None and trail["now"] is not None:
            out["forecast_source"] = "EODHD"
            if trail["end"] and pd.Timestamp(trail["end"]) < today:
                out["fc_note"] = "analyst forecast looks stale"
                trail["now"] = None
    if trail is None or trail["now"] is None:
        out["fc_note"] = out["fc_note"] or "no analyst forecast available"
        return out
    ago = trail.get(f"d{out['forecast_window_days']}")
    out["eps_next_now"], out["eps_next_ago"] = trail["now"], ago
    out["flat_trail"] = all(trail.get(k) == trail["now"] for k in ("d7", "d30", "d60", "d90"))
    if ago is None or ago <= 0 or trail["now"] <= 0:
        out["fc_note"] = "forecast trail missing or not positive"
    else:
        out["fc_change_pct"] = (trail["now"] / ago - 1) * 100
    return out


# --------------------------------------------------------------------------- #
# step 5 - cheap against its own history
# --------------------------------------------------------------------------- #
def _at(series: Optional[pd.Series], day: pd.Timestamp) -> Optional[float]:
    if series is None:
        return None
    s = series[series.index <= day]
    return float(s.iloc[-1]) if len(s) else None


def valuation_test(*, price: float, price_ccy: str, accounts_ccy: str, eps_next: Optional[float],
                   yahoo_forward_pe: Optional[float], eodhd_doc: Optional[dict],
                   fy_ends: str, monthly: Optional[pd.Series],
                   fx_series: Callable[[str, str], Optional[pd.Series]],
                   today: pd.Timestamp, t: Thresholds) -> dict:
    """Price over next year's expected profit, against the average of price over ACTUAL profit
    at each past year-end (up to ten years; a year above the cap counts as the cap, a year
    below the floor or with a loss is left out)."""
    out = {"fwd_pe": None, "avg_pe": None, "pe_years": None, "pe_capped_years": 0,
           "pe_history": "", "pe_vs_yahoo_gap_pct": None, "pe_note": ""}
    if not eps_next or eps_next <= 0:
        return out
    pence = price_ccy in ("GBp", "GBX")
    quote_ccy = "GBP" if pence else price_ccy
    scale = 0.01 if pence else 1.0
    fxs = fx_series(accounts_ccy, quote_ccy) if accounts_ccy != quote_ccy else None
    if fxs is not None and not len(fxs):
        fxs = None
    fx_now = _at(fxs, today)
    candidates = {"as reported": 1.0}
    if fxs is not None and fx_now:
        candidates["converted from accounts currency"] = fx_now
    if pence:
        candidates["EPS already in pence"] = 100.0 * (fx_now or 1.0) if accounts_ccy != quote_ccy else 100.0
    choice = "converted from accounts currency" if fxs is not None and fx_now else "as reported"
    ratios = {k: price * scale / (eps_next * v) for k, v in candidates.items()}
    if yahoo_forward_pe and yahoo_forward_pe > 0:
        # which unit reading agrees with Yahoo's own figure: guards pence/pound and currency mix-ups
        choice = min(ratios, key=lambda k: abs(math.log(ratios[k] / yahoo_forward_pe)))
        out["pe_vs_yahoo_gap_pct"] = (ratios[choice] / yahoo_forward_pe - 1) * 100
    out["fwd_pe"] = ratios[choice]

    annual = eodhd_doc.get("Earnings::Annual") if eodhd_doc and "_error" not in eodhd_doc else None
    last_fy = pd.Timestamp(fy_ends.split("|")[0]) if fy_ends else None
    history: list[tuple[int, Optional[float]]] = []
    if isinstance(annual, dict) and last_fy is not None and monthly is not None:
        prices = monthly.dropna()
        for row in annual.values():
            day, eps = pd.Timestamp(row["date"]), num(row.get("epsActual"))
            if day > last_fy + pd.Timedelta(days=20) or day < today - pd.DateOffset(years=10, months=9):
                continue
            if day.month != last_fy.month or not len(prices) or prices.index[0] > day:
                continue
            px = _at(prices, day + pd.Timedelta(days=3))
            if px is None:
                continue
            if eps is None or eps <= 0:
                history.append((day.year, None))
                continue
            if choice == "as reported":
                k = 1.0
            elif choice == "EPS already in pence":
                k = 100.0 * ((_at(fxs, day) or fx_now) if fxs is not None else 1.0)
            else:
                k = _at(fxs, day) or fx_now
            history.append((day.year, px * scale / (eps * k)))
    elif not isinstance(annual, dict):
        out["pe_note"] = "no stored profit history"
    good = [min(p, t.pe_cap) for _, p in history if p is not None and p >= t.pe_floor]
    out["pe_capped_years"] = sum(1 for _, p in history if p is not None and p > t.pe_cap)
    out["pe_history"] = "|".join(f"{y}:{'loss' if p is None else format(p, '.0f')}"
                                 for y, p in sorted(history))
    out["pe_years"] = len(good)
    if len(good) >= t.min_pe_years_average:
        out["avg_pe"] = float(np.mean(good))
    return out


# --------------------------------------------------------------------------- #
# the verdict on one company, and what to say about it
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Verdict:
    status: str          # PASS / FAIL / NOT_EVALUATED
    step: str            # which test decided it
    reason: str          # plain English, written to be read in a report


def verdict(row: dict, cfg: Config) -> Verdict:
    """Walk the tests in order and stop at the first that fails or cannot be computed."""
    t = cfg.thresholds
    if row.get("price_note"):
        return Verdict(NOT_EVALUATED, "price", f"no usable price ({row['price_note']})")
    traded = row.get("median_traded_eur")
    if traded is None:
        return Verdict(NOT_EVALUATED, "trading", "trading volume could not be read")
    if traded < t.min_median_traded_eur:
        return Verdict(FAIL, "trading", f"trading fell below EUR {t.min_median_traded_eur:,.0f} a day")
    if row["pct_below_high"] < t.min_fall_pct:
        return Verdict(FAIL, "fall", f"recovered: now {row['pct_below_high']:.0f}% below its "
                                     f"one-year high, less than {t.min_fall_pct:.0f}%")
    if row.get("profit3") is None:
        return Verdict(NOT_EVALUATED, "profit", row.get("acct_note") or "accounts not available")
    if row["profit3"] is False:
        return Verdict(FAIL, "profit", "reported a loss in one of its last three years")
    if row.get("is_financial"):
        return Verdict(FAIL, "debt", "bank, insurer or other financial firm (debt test does not fit)")
    if row.get("debt_ratio") is None:
        return Verdict(NOT_EVALUATED, "debt", "debt figures not available")
    if row["debt_ratio"] > t.max_debt_to_operating_profit:
        return Verdict(FAIL, "debt", f"net debt above {t.max_debt_to_operating_profit:g} years "
                                     f"of operating profit")
    cover = row.get("coverage")
    if cover == NO_COVER:
        return Verdict(FAIL, "analysts", "no analysts cover it")
    if cover != COVERED:
        return Verdict(NOT_EVALUATED, "analysts", "analyst data could not be read")
    home = row.get("home_country") or ""
    if home and cfg.region_of_home(home) is None:
        return Verdict(FAIL, "home", f"home country outside the scanned markets ({home})")
    if row.get("fc_change_pct") is None:
        return Verdict(NOT_EVALUATED, "forecast", row.get("fc_note") or "no analyst forecast")
    if row["fc_change_pct"] < t.max_forecast_cut_pct:
        return Verdict(FAIL, "forecast", f"analysts cut next year's profit forecast by "
                                         f"{-row['fc_change_pct']:.0f}%")
    if row.get("awaiting_lookup"):
        return Verdict(NOT_EVALUATED, "history", "waiting for its EODHD lookup")
    if row.get("fwd_pe") is None or row.get("avg_pe") is None:
        return Verdict(NOT_EVALUATED, "history", row.get("pe_note") or
                       "too little profit history to form its own average")
    if row["fwd_pe"] >= row["avg_pe"]:
        return Verdict(FAIL, "valuation", "no longer cheaper than its own average")
    if (row.get("pe_years") or 0) < t.min_pe_years_keep:
        return Verdict(NOT_EVALUATED, "history", f"fewer than {t.min_pe_years_keep} usable years "
                                                 f"of history")
    return Verdict(PASS, "all", "")


def sanity_flags(row: dict) -> list[str]:
    """Reasons to trust a row less. Shown, never used to drop a company."""
    flags = []
    gap = row.get("pe_vs_yahoo_gap_pct")
    if gap is None:
        flags.append("no Yahoo ratio to compare")
    elif abs(gap) > 25:
        flags.append(f"ratio differs from Yahoo's by {gap:+.0f}%")
    if row.get("fwd_pe") is not None and row["fwd_pe"] < 4:
        flags.append("ratio below 4 (too good to be true?)")
    if row.get("pe_capped_years"):
        flags.append(f"{int(row['pe_capped_years'])} past year(s) capped at 80")
    analysts = row.get("n_analysts")
    if analysts is not None and analysts <= 2:
        flags.append("2 or fewer analysts")
    if row.get("flat_trail"):
        flags.append("forecast unchanged for 90 days")
    if (row.get("zero_vol_days") or 0) >= 30:
        flags.append("many days without a trade")
    return flags


def size_group(size_eur_m: Optional[float]) -> str:
    if size_eur_m is None or size_eur_m != size_eur_m:
        return "unknown"
    return "large" if size_eur_m >= 10_000 else "mid" if size_eur_m >= 2_000 else "small"
