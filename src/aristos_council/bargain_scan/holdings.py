"""The weekly holdings check: the owner's single stocks, scored on the screen's own measures.

The holdings come from ONE local, git-ignored file, ``data/local/bargain_scan/holdings.csv``,
which ``import-holdings`` rebuilds from broker exports the owner drops into
``data/local/bargain_scan/holdings_in/`` (an Interactive Brokers activity statement, Interactive
Investor portfolio exports). Files are only ever READ: nothing here talks to a broker, and no
amount is kept, only each position's gain or loss in percent on the day of the export.

Funds and ETFs are listed as skipped. A holding is flagged "worth a look: possible switch" only
when a company on the bargain list, in the same sector or region, is better on every measure both
have (``Config.holdings``). Screened by arithmetic; never a recommendation.
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import pandas as pd

from . import rules
from .config import Config
from .fetch import EodhdRefused

COLUMNS = ("name", "ticker", "isin", "account", "kind", "gain_pct", "as_of", "yahoo", "eodhd",
           "chip_ai", "note")
MANUAL = ("yahoo", "eodhd", "chip_ai", "note")           # the owner's edits, kept across imports
FUND_WORDS = re.compile(r"\b(ETFs?|ETC|UCITS|iShares|ISHR|Vanguard|VANG|VanEck|KraneShares\w*|"
                        r"Xtrackers|Invesco|IVZ|SPDR|Fund|Index|Gold|Swap)\b", re.IGNORECASE)
IBKR_STOCK_TYPES = ("COMMON", "ADR", "GDR", "PREFERENCE", "PREFERRED", "NY REG SHRS", "REIT")


@dataclass
class Holding:
    name: str
    ticker: str = ""
    isin: str = ""
    account: str = ""
    kind: str = "stock"                 # stock | fund | other
    gain_pct: Optional[float] = None    # gain (+) or loss (-) against the purchase price, at as_of
    as_of: str = ""                     # the day of the broker export
    yahoo: str = ""                     # the owner's override: which Yahoo ticker to score
    eodhd: str = ""                     # the owner's override: which EODHD symbol holds its history
    chip_ai: str = ""                   # the owner's own chip / AI label
    note: str = ""

    @property
    def key(self) -> tuple:
        return (self.ticker.upper(), self.name.upper())


@dataclass
class HoldingsResult:
    rows: list = field(default_factory=list)          # one scored dict per single-stock holding
    skipped: list = field(default_factory=list)       # Holding: funds and other types
    unresolved: list = field(default_factory=list)    # (Holding, reason)
    flagged: list = field(default_factory=list)       # dict(holding=, alternative=, basis=, reasons=)
    waiting: list = field(default_factory=list)       # names still owed an EODHD lookup
    stop: str = ""                                    # why EODHD lookups stopped early
    as_of: str = ""                                   # the oldest export date among the holdings
    note: str = ""                                    # why there is nothing to show, if so


# --------------------------------------------------------------------------- #
# the file
# --------------------------------------------------------------------------- #
def holdings_path(root: Path) -> Path:
    return root / "holdings.csv"


def inbox(root: Path) -> Path:
    return root / "holdings_in"


def _number(text) -> Optional[float]:
    cleaned = re.sub(r"[^0-9.\-]", "", str(text or ""))
    try:
        return float(cleaned) if cleaned not in ("", "-", ".") else None
    except ValueError:
        return None


def load(path: Path) -> list[Holding]:
    if not path.exists():
        return []
    out = []
    for raw in csv.DictReader(io.StringIO(path.read_text(encoding="utf-8-sig"))):
        cell = {k.strip().lower(): (v or "").strip() for k, v in raw.items() if k}
        if not cell.get("name") and not cell.get("ticker"):
            continue
        out.append(Holding(name=cell.get("name") or cell.get("ticker", ""), ticker=cell.get("ticker", ""),
                           isin=cell.get("isin", ""), account=cell.get("account", ""),
                           kind=(cell.get("kind") or "stock").lower(), gain_pct=_number(cell.get("gain_pct")),
                           as_of=cell.get("as_of", ""), yahoo=cell.get("yahoo", ""),
                           eodhd=cell.get("eodhd", ""), chip_ai=cell.get("chip_ai", ""),
                           note=cell.get("note", "")))
    return out


def save(path: Path, holdings: list[Holding]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        for h in holdings:
            row = asdict(h)
            row["gain_pct"] = "" if h.gain_pct is None else f"{h.gain_pct:.2f}"
            writer.writerow(row)


# --------------------------------------------------------------------------- #
# reading broker exports (files only)
# --------------------------------------------------------------------------- #
def read_ibkr_statement(text: str) -> list[Holding]:
    """Open stock positions of an Interactive Brokers activity statement (CSV)."""
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    as_of, headers, info, out = "", {}, {}, []
    for row in rows:
        if len(row) < 3:
            continue
        section, kind = row[0], row[1]
        if section == "Statement" and kind == "Data" and row[2] == "Period":
            day = row[3].split(" - ")[-1].strip()
            for pattern in ("%B %d, %Y", "%Y-%m-%d"):
                try:
                    as_of = datetime.strptime(day, pattern).date().isoformat()
                    break
                except ValueError:
                    continue
        if kind == "Header":
            headers[section] = row[2:]
        elif kind == "Data" and section == "Financial Instrument Information":
            cell = dict(zip(headers.get(section, []), row[2:]))
            info[cell.get("Symbol", "")] = cell
    for row in rows:
        if len(row) < 3 or row[0] != "Open Positions" or row[1] != "Data":
            continue
        cell = dict(zip(headers.get("Open Positions", []), row[2:]))
        if cell.get("Asset Category") != "Stocks":
            continue
        symbol = cell.get("Symbol", "")
        detail = info.get(symbol, {})
        name = detail.get("Description") or symbol
        basis, profit = _number(cell.get("Cost Basis")), _number(cell.get("Unrealized P/L"))
        gain = profit / basis * 100 if basis and profit is not None and basis > 0 else None
        kind_ = "stock" if (detail.get("Type") or "COMMON").upper() in IBKR_STOCK_TYPES else "fund"
        out.append(Holding(name=name, ticker=symbol, isin=detail.get("Security ID", ""), account="IBKR",
                           kind=kind_, gain_pct=gain, as_of=as_of))
    return out


def read_ii_export(text: str, *, account: str, as_of: str) -> list[Holding]:
    """An Interactive Investor portfolio export: Symbol, Name, ..., Gain/Loss %."""
    out = []
    for raw in csv.DictReader(io.StringIO(text.lstrip("﻿"))):
        name = (raw.get("Name") or "").strip()
        symbol = (raw.get("Symbol") or "").strip()
        if not name:
            continue                                  # the totals lines at the foot
        out.append(Holding(name=name, ticker="" if symbol.lower() == "n/a" else symbol, account=account,
                           kind="fund" if FUND_WORDS.search(name) else "stock",
                           gain_pct=_number(raw.get("Gain/Loss %")), as_of=as_of))
    return out


def import_folder(folder: Path, existing: list[Holding]) -> tuple[list[Holding], list[str]]:
    """Every export in ``folder`` -> the holdings list. The owner's own columns and the ``kind``
    already in the file are carried over from ``existing``, matched on ticker and name."""
    notes, found = [], []
    for path in sorted(folder.glob("*.csv")):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        head = text.lstrip("﻿")[:200]
        if head.startswith("Statement,Header"):
            rows = read_ibkr_statement(text)
        elif "Symbol" in head and "Gain/Loss" in text[:400]:
            day = datetime.fromtimestamp(path.stat().st_mtime).date().isoformat()
            rows = read_ii_export(text, account=path.stem, as_of=day)
        else:
            notes.append(f"{path.name}: not a format this reads (skipped)")
            continue
        notes.append(f"{path.name}: {len(rows)} positions")
        found += rows
    before = {h.key: h for h in existing}
    for h in found:
        old = before.get(h.key)
        if old is None:
            continue
        for column in MANUAL:
            setattr(h, column, getattr(old, column))
        h.kind = old.kind                             # a type the owner corrected stays corrected
    return found, notes


# --------------------------------------------------------------------------- #
# scoring
# --------------------------------------------------------------------------- #
def gain_now(h: Holding, close: Optional[pd.Series]) -> Optional[float]:
    """The export's gain or loss, moved on by the share price since the export. An estimate:
    it ignores currency moves since then, so it is only ever shown as "about"."""
    if h.gain_pct is None:
        return None
    series = close.dropna() if close is not None else pd.Series(dtype=float)
    if not h.as_of or not len(series):
        return h.gain_pct
    before = series[series.index <= pd.Timestamp(h.as_of)]
    if not len(before) or before.iloc[-1] <= 0:
        return h.gain_pct
    return ((1 + h.gain_pct / 100) * float(series.iloc[-1] / before.iloc[-1]) - 1) * 100


def sale_words(gain: Optional[float], cfg: Config) -> str:
    """What selling would mean for tax, in the owner's words."""
    if gain is None:
        return "price unknown"
    if gain > cfg.holdings.breakeven_band_pct:
        return f"a gain of about {gain:.0f}% (taxable gain)"
    if gain < -cfg.holdings.breakeven_band_pct:
        return f"a loss of about {-gain:.0f}% (usable loss)"
    return "about break-even"


def score(cfg: Config, sources, store, ledger, holdings: list[Holding], *, today: date,
          use_eodhd: bool = True, log=print) -> HoldingsResult:
    """Score every single-stock holding. EODHD is asked (under the SAME ledger and stop as the
    scan) only for a holding with no stored profit history."""
    t, now = cfg.thresholds, pd.Timestamp(today)
    result = HoldingsResult()
    stocks = []
    for h in holdings:
        (stocks if h.kind == "stock" else result.skipped).append(h)
    if not stocks:
        result.note = "No single stocks in the holdings file."
        return result
    result.as_of = min((h.as_of for h in stocks if h.as_of), default="")

    universe = sources.universe()
    by_isin, by_yahoo = {}, {}
    for record in universe.to_dict("records"):
        by_yahoo[record["yahoo_ticker"]] = record
        isin = record.get("isin")
        if isinstance(isin, str) and isin:
            by_isin.setdefault(isin, record)
    resolved = []
    for h in stocks:
        record = by_yahoo.get(h.yahoo) if h.yahoo else by_isin.get(h.isin) if h.isin else None
        yahoo = h.yahoo or (record or {}).get("yahoo_ticker") or ""
        if not yahoo:
            result.unresolved.append((h, "no market ticker is known for it (add one in the yahoo "
                                         "column of holdings.csv)"))
            continue
        resolved.append((h, yahoo, record or {}))
    if not resolved:
        result.note = "None of the single stocks could be matched to a market ticker."
        return result

    tickers = sorted({yahoo for _, yahoo, _ in resolved})
    closes, _ = sources.daily(tickers, cache="holdings_prices")
    last_day = closes.index.max() if len(closes) else now
    chip_regex = cfg.chip_regex()
    scores: dict[str, dict] = {}
    for h, yahoo, record in resolved:
        if yahoo in scores:
            continue
        s: dict = {"yahoo": yahoo, "index_ticker": record.get("ticker") or "",
                   "eodhd_symbol": h.eodhd or record.get("ticker") or "", "notes": []}
        close = closes[yahoo] if yahoo in closes.columns else None
        s.update(rules.price_stats(close, None, last_day, fx_to_eur=None, price_divisor=1.0, t=t))
        scores[yahoo] = s
        if s.get("price_note"):
            s["notes"].append(f"no usable price ({s['price_note']})")
            continue
        document = sources.info(yahoo)
        info = (document or {}).get("info") or {}
        s["long_name"] = info.get("longName") or ""
        s["sector"] = info.get("sector") or record.get("sector") or ""
        s["industry"] = info.get("industry") or record.get("industry") or ""
        s["home_country"] = info.get("country") or ""
        s["region"] = cfg.region_of_home(s["home_country"]) or ""
        s["price_ccy"] = info.get("currency") or ""
        s["accounts_ccy"] = info.get("financialCurrency") or s["price_ccy"]
        s["yahoo_forward_pe"] = rules.num(info.get("forwardPE"))
        s["n_analysts"] = rules.num(info.get("numberOfAnalystOpinions"))
        target = rules.num(info.get("targetMeanPrice"))
        s["analyst_upside_pct"] = (target / s["price"] - 1) * 100 if target and s.get("price") else None
        s.update(rules.account_tests(sources.accounts(yahoo)))
        s.update(rules.forecast_test(document, None, days_since_high=s["days_since_high"], today=now))
        if s["fc_change_pct"] is None:
            s["notes"].append(f"profit forecast: {s.get('fc_note') or 'not available'}")
        if s["analyst_upside_pct"] is None:
            s["notes"].append("no analyst price target")

    # ---- the long profit history: stored, else one EODHD lookup under the shared stop ----
    cost = cfg.units.fundamentals_cost
    for h, yahoo, _ in resolved:
        s = scores[yahoo]
        symbol = s["eodhd_symbol"]
        if s.get("price_note") or s.get("_asked") or not symbol or store.eodhd(symbol) is not None:
            continue
        s["_asked"] = True
        refusal = ledger.refusal(cost) if use_eodhd else None
        if not use_eodhd or refusal is not None or result.stop:
            if use_eodhd and not result.stop:
                result.stop = refusal.sentence
            s["awaiting_lookup"] = True
            result.waiting.append(h.name)
            continue
        ledger.spend(cost, f"fundamentals {symbol} (holding)")
        try:
            document = sources.eodhd(symbol)
        except EodhdRefused as refused:
            result.stop = str(refused)
            s["awaiting_lookup"] = True
            result.waiting.append(h.name)
            continue
        store.save_eodhd(symbol, document)
        log(f"  holdings: EODHD lookup for {symbol}")

    with_history = [y for y, s in scores.items() if not s.get("price_note") and s["eodhd_symbol"]
                    and store.eodhd(s["eodhd_symbol"]) is not None]
    monthly = sources.monthly(with_history) if with_history else pd.DataFrame()
    if len(monthly):
        monthly.index = pd.to_datetime(monthly.index).tz_localize(None)
    for yahoo, s in scores.items():
        if s.get("price_note"):
            continue
        document = store.eodhd(s["eodhd_symbol"]) if s["eodhd_symbol"] else None
        if document is None:
            s["notes"].append("price against its own average: " + (
                "waiting for its EODHD lookup" if s.get("awaiting_lookup") else "no stored profit history"))
            continue
        s.update(rules.valuation_test(
            price=s["price"], price_ccy=s["price_ccy"] or "", accounts_ccy=s["accounts_ccy"] or "",
            eps_next=s.get("eps_next_now"), yahoo_forward_pe=s.get("yahoo_forward_pe"),
            eodhd_doc=document, fy_ends=s.get("fy_ends") or "",
            monthly=monthly[yahoo] if yahoo in monthly.columns else None,
            fx_series=sources.fx_monthly, today=now, t=t))
        if s.get("fwd_pe") is not None and s.get("avg_pe"):
            s["fwd_vs_avg_pct"] = (s["fwd_pe"] / s["avg_pe"] - 1) * 100
        else:
            s["notes"].append("price against its own average: too little profit history")
        s["notes"] += [f"caution: {flag}" for flag in rules.sanity_flags(s)
                       if "too good" in flag or "differs" in flag]

    for h, yahoo, record in resolved:
        s = scores[yahoo]
        row = {k: v for k, v in s.items() if not k.startswith("_")}
        row["notes"] = list(s["notes"])
        row.update(name=h.name, held_ticker=h.ticker, account=h.account, owned=True)
        row["long_name"] = s.get("long_name") or h.name
        label = h.chip_ai or cfg.chip_ai_extra.get(s["index_ticker"], "")
        if not label and ("semiconductor" in (s.get("industry") or "").lower() or (
                chip_regex and chip_regex.search(f"{h.name} {row['long_name']}"))):
            label = "chip-related"
        row["chip_ai"] = label
        row["gain_now_pct"] = gain_now(h, closes[yahoo] if yahoo in closes.columns else None)
        row["sale"] = sale_words(row["gain_now_pct"], cfg)
        result.rows.append(row)
    result.rows.sort(key=lambda r: str(r["long_name"]).lower())
    return result


# --------------------------------------------------------------------------- #
# "worth a look: possible switch"
# --------------------------------------------------------------------------- #
def _measures(cfg: Config) -> tuple:
    rule = cfg.holdings
    return (("fc_change_pct", +1, rule.forecast_margin_pts, "its profit forecast is holding up better"),
            ("fwd_vs_avg_pct", -1, rule.valuation_margin_pts, "it is cheaper against its own average"),
            ("analyst_upside_pct", +1, rule.upside_margin_pts, "analysts see more upside"))


def clearly_weaker(holding: dict, candidate: dict, cfg: Config) -> Optional[list[str]]:
    """The reasons ``candidate`` beats ``holding``, or None. Every measure BOTH have must favour
    the candidate by its margin, and there must be at least ``min_measures`` of them. A measure
    one side lacks is not evidence either way."""
    reasons = []
    for key, sign, margin, phrase in _measures(cfg):
        ours, theirs = holding.get(key), candidate.get(key)
        if ours is None or theirs is None:
            continue
        if sign * (theirs - ours) < margin:
            return None
        reasons.append(phrase)
    return reasons if len(reasons) >= cfg.holdings.min_measures else None


def _solid(row: dict, cfg: Config) -> bool:
    if (row.get("n_analysts") or 0) < cfg.holdings.min_analysts_alternative:
        return False
    return not any("too good" in flag or "differs" in flag for flag in row.get("flags") or [])


def find_switches(result: HoldingsResult, list_rows: list[dict], cfg: Config) -> None:
    """Fill ``result.flagged``: for each holding, the best-placed bargain-list company it is
    clearly weaker than. Same sector and region first, then same sector, then same region; a
    chip or AI alternative only when there is no other; then the list's own order."""
    held = {row["yahoo"] for row in result.rows}
    candidates = [c for c in list_rows if not c.get("owned") and c.get("yahoo") not in held
                  and _solid(c, cfg)]
    result.flagged = []
    for row in result.rows:
        best = None
        if any(str(note).startswith("caution:") for note in row.get("notes") or []):
            continue                    # its own figures are in doubt: no basis for calling it weaker
        for c in candidates:
            same_sector = bool(row.get("sector")) and row.get("sector") == c.get("sector")
            same_region = bool(row.get("region")) and row.get("region") == c.get("region")
            if not (same_sector or same_region):
                continue
            reasons = clearly_weaker(row, c, cfg)
            if reasons is None:
                continue
            order = (0 if same_sector and same_region else 1 if same_sector else 2,
                     bool(c.get("chip_ai")), c.get("rank") or 10 ** 6)
            if best is None or order < best[0]:
                basis = ("same sector and region" if same_sector and same_region
                         else "same sector" if same_sector else "same region")
                best = (order, dict(holding=row, alternative=c, basis=basis, reasons=reasons))
        if best is not None:
            result.flagged.append(best[1])
    # the closest comparisons first, then the widest gap in analysts' upside
    tier = {"same sector and region": 0, "same sector": 1, "same region": 2}
    result.flagged.sort(key=lambda f: (tier[f["basis"]], (f["holding"].get("analyst_upside_pct") or 0)
                                       - (f["alternative"].get("analyst_upside_pct") or 0)))


def flagged_count(flagged: Optional[list]) -> Optional[int]:
    """Companies flagged: one held in two accounts is listed twice and counted once."""
    return None if flagged is None else len({f["holding"].get("yahoo") for f in flagged})
