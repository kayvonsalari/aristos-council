"""What changed since the last scan, and the report that says so. Pure: no network, no clock.

The report is about CHANGE. A company that could not be checked this week (Yahoo gave no
accounts, a lookup is still owed) has not left the list; it is kept and named as unchecked,
and only dropped after four such weeks in a row. Reporting a data gap as a departure is the
null-as-false bug in report form.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from . import rules
from .config import Config
from .pipeline import ScanResult

KEEP_FIELDS = ("ticker", "yahoo", "name", "long_name", "region", "home_country", "sector", "size_eur_m",
               "size_group", "price", "price_date", "pct_below_high", "week_change_pct",
               "fc_change_pct", "fwd_pe", "avg_pe", "fwd_vs_avg_pct", "pe_years",
               "analyst_upside_pct", "n_analysts", "chip_ai", "owned", "rank", "flags",
               "net_income_3y", "accounts_ccy")


@dataclass
class Changes:
    first_run: bool = False
    previous_date: str = ""
    new: list = field(default_factory=list)            # rows, best rank first
    left: list = field(default_factory=list)           # (previous row, reason)
    fell: list = field(default_factory=list)           # rows already on the list, worst first
    unchecked: list = field(default_factory=list)      # (previous row, reason, weeks)
    companies: dict = field(default_factory=dict)      # the list to save
    previous_count: int = 0


def display_name(row: dict) -> str:
    return str(row.get("long_name") or row.get("name") or row.get("ticker"))


def compact(row: dict) -> dict:
    return {k: row.get(k) for k in KEEP_FIELDS if row.get(k) is not None}


def compare(result: ScanResult, previous: Optional[dict], cfg: Config) -> Changes:
    t = cfg.thresholds
    changes = Changes(first_run=previous is None)
    before = (previous or {}).get("companies") or {}
    changes.previous_date = (previous or {}).get("as_of", "")
    changes.previous_count = len(before)
    today = result.today.isoformat()
    for ticker in result.passing:
        row = compact(result.rows[ticker])
        row["since"] = before.get(ticker, {}).get("since", today)
        row["unchecked_weeks"] = 0
        changes.companies[ticker] = row
        if ticker not in before:
            changes.new.append(result.rows[ticker])
    for ticker, old in before.items():
        if ticker in changes.companies:
            continue
        row = result.rows.get(ticker)
        if ticker in cfg.exclusions:
            changes.left.append((old, "excluded by you"))
        elif row is not None and row["status"] == rules.FAIL:
            changes.left.append((old, row["reason"]))
        else:
            reason = row["reason"] if row is not None else "no longer in the company index"
            weeks = int(old.get("unchecked_weeks") or 0) + 1
            if weeks >= t.not_checked_weeks_before_drop:
                changes.left.append((old, f"could not be checked for {weeks} scans in a row ({reason})"))
                continue
            kept = dict(old)
            kept["unchecked_weeks"] = weeks
            if row is not None:                         # refresh what IS known
                for key in ("price", "price_date", "pct_below_high", "week_change_pct"):
                    if row.get(key) is not None:
                        kept[key] = row[key]
            changes.companies[ticker] = kept
            changes.unchecked.append((kept, reason, weeks))
    for ticker, kept in changes.companies.items():
        move = kept.get("week_change_pct")
        if ticker in before and move is not None and move <= -t.week_drop_pct:
            changes.fell.append(kept)
    changes.fell.sort(key=lambda r: r["week_change_pct"])
    changes.new.sort(key=lambda r: r["rank"])
    changes.left.sort(key=lambda pair: display_name(pair[0]))
    return changes


# --------------------------------------------------------------------------- #
# wording
# --------------------------------------------------------------------------- #
def _size(row: dict) -> str:
    size = row.get("size_eur_m")
    if size is None:
        return "size unknown"
    label = (row.get("size_group") or rules.size_group(size)).capitalize()
    return f"{label}, EUR {size / 1000:.1f}bn" if size >= 1000 else f"{label}, EUR {size:.0f}m"


def _tags(row: dict) -> str:
    tags = []
    if row.get("chip_ai"):
        tags.append("chip or AI-related")
    if row.get("owned"):
        tags.append("you own it")
    return f" ({'; '.join(tags)})" if tags else ""


def _pct(value, signed=True) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.0f}%" if signed else f"{value:.0f}%"


def _fell_sentence(row: dict, total: int) -> str:
    more = f" ({total - 1} other list companies also fell 10% or more.)" if total > 1 else ""
    return (f"{display_name(row)}{_tags(row)} fell {-row['week_change_pct']:.0f}% this week and is now "
            f"{row['pct_below_high']:.0f}% below its one-year high.{more}")


def headline(changes: Changes, flagged: Optional[list] = None) -> str:
    """The one sentence worth reading, chosen by rule: a list company the owner holds that
    dropped hard, then a holding flagged as a possible switch, then any list company that
    dropped hard, then the strongest new name, then departures."""
    owned_fell = [r for r in changes.fell if r.get("owned")]
    if owned_fell:
        return _fell_sentence(owned_fell[0], len(changes.fell))
    if flagged:
        first = flagged[0]
        others = len({f["holding"].get("yahoo") for f in flagged}) - 1
        more = (f" ({others} other holdings are flagged too.)" if others > 1 else
                " (One other holding is flagged too.)" if others == 1 else "")
        return (f"{display_name(first['holding'])}, which you hold, is worth a look: it scores clearly "
                f"weaker than {display_name(first['alternative'])}, a bargain-list company in the "
                f"{first['basis']}.{more}")
    if changes.fell:
        return _fell_sentence(changes.fell[0], len(changes.fell))
    if changes.new:
        solid = [r for r in changes.new if not r.get("chip_ai") and (r.get("n_analysts") or 0) >= 3
                 and not any("too good" in f or "differs" in f for f in r.get("flags") or [])]
        row = (solid or changes.new)[0]
        others = f", the strongest of {len(changes.new)} new names" if len(changes.new) > 1 else ""
        return (f"{display_name(row)}{_tags(row)} is new on the list{others}: {row['pct_below_high']:.0f}% below its "
                f"one-year high and priced at {row['fwd_pe']:.1f} times expected profit against "
                f"its own average of {row['avg_pe']:.1f}.")
    if changes.left:
        return f"Nothing new this week; {len(changes.left)} companies left the list."
    return "Nothing changed on the list this week."


def counts_line(changes: Changes, flagged: Optional[int] = None) -> str:
    """``flagged`` is the number of holdings flagged, or None when the holdings check did not run."""
    line = (f"New: {len(changes.new)} · Left: {len(changes.left)} · "
            f"Fell 10% or more this week: {len(changes.fell)}")
    return line if flagged is None else f"{line} · Holdings flagged: {flagged}"


def render(result: ScanResult, changes: Changes, cfg: Config, *, why: Optional[dict] = None,
           why_note: str = "", dry_run: bool = False, flagged: Optional[list] = None) -> str:
    """The plain-text record of the list's changes. The PDF (``pdf.py``) is what the owner reads;
    this file is kept beside it. ``flagged`` is the holdings check's list, None when it did not run."""
    why = why or {}
    day = result.today
    counts = counts_line(changes, None if flagged is None else len({f['holding'].get('yahoo') for f in flagged}))
    out = [f"# Weekly bargain scan – {day.isoformat()}" + (" (dry run)" if dry_run else ""), "",
           f"**{headline(changes, flagged)}**", ""]
    funnel = result.funnel
    since = f"the scan of {changes.previous_date}" if changes.previous_date else "no earlier scan"
    out.append(f"{counts}. Compared with {since}. "
               f"{funnel.get('passing', 0)} companies pass every test now ({changes.previous_count} before), "
               f"out of {funnel.get('liquid', 0):,} that trade enough to be screened.")
    out.append("")
    stop = f" **Stopped early: {result.stop}.**" if result.stop else ""
    out.append(f"EODHD units: {result.units_run:,} this run (stop {cfg.units.per_run_stop:,}), "
               f"{result.units_month:,} this month (cap {cfg.units.monthly_cap:,}).{stop}")
    if changes.first_run:
        out += ["", "This is the first scan, so every company counts as new."]

    out += ["", f"## New on the list ({len(changes.new)})", ""]
    if changes.new:
        out.append("| Company | Country | Size | Below 1-year high | Price / expected profit vs own average "
                   "| Forecast change | Analyst upside | Analysts | Caution |")
        out.append("|---|---|---|---|---|---|---|---|---|")
        for row in changes.new:
            analysts = "n/a" if row.get("n_analysts") is None else f"{row['n_analysts']:.0f}"
            out.append(f"| {display_name(row)}{_tags(row)} | {row.get('home_country') or row['region']} | "
                       f"{_size(row)} | {_pct(row['pct_below_high'], False)} | "
                       f"{row['fwd_pe']:.1f} vs {row['avg_pe']:.1f} | {_pct(row.get('fc_change_pct'))} | "
                       f"{_pct(row.get('analyst_upside_pct'))} | {analysts} | "
                       f"{'; '.join(row.get('flags') or []) or '–'} |")
    else:
        out.append("None.")

    out += ["", f"## Left the list ({len(changes.left)})", ""]
    out += [f"- **{display_name(old)}**{_tags(old)}: {reason}." for old, reason in changes.left] or ["None."]

    out += ["", f"## Fell 10% or more this week ({len(changes.fell)})", ""]
    out += [f"- **{display_name(row)}**{_tags(row)}: {row['week_change_pct']:+.0f}% this week, now "
            f"{row['pct_below_high']:.0f}% below its one-year high." for row in changes.fell] or ["None."]

    if why or why_note:
        out += ["", "## Possible reasons (web search, not verified)", ""]
        for ticker, item in why.items():
            row = result.rows.get(ticker) or changes.companies.get(ticker) or {"name": ticker}
            link = f" ([source]({item['url']}))" if item.get("url") else ""
            out.append(f"- **{display_name(row)}:** {item['line']}{link}")
        if why_note:
            out.append(f"- {why_note}")

    if changes.unchecked:
        out += ["", f"## Kept on the list but not checked this week ({len(changes.unchecked)})", ""]
        out += [f"- {display_name(row)}: {reason} (scan {weeks} of "
                f"{cfg.thresholds.not_checked_weeks_before_drop} before it is dropped)."
                for row, reason, weeks in changes.unchecked]
    if result.waiting:
        names = [display_name(result.rows[t]) for t in result.waiting]
        out += ["", f"## Waiting for an EODHD lookup, carried to the next run ({len(names)})", "",
                "Largest falls first: " + ", ".join(names) + "."]
    out += ["", "## How the screen narrowed", "",
            f"{funnel.get('universe', 0):,} companies in the index for these markets; "
            f"{funnel.get('liquid', 0):,} trade at least EUR {cfg.thresholds.min_median_traded_eur:,.0f} a day; "
            f"{funnel.get('fallen', 0):,} are {cfg.thresholds.min_fall_pct:.0f}% or more below their one-year high; "
            f"{funnel.get('profitable', 0):,} made a profit in each of the last three years; "
            f"{funnel.get('debt_ok', 0):,} pass the debt test; {funnel.get('covered', 0):,} have analyst cover; "
            f"{funnel.get('passing', 0):,} pass every test.",
            "", "By region: " + ", ".join(f"{region} {funnel.get('passing ' + region, 0)}" for region in cfg.regions) + "."]
    for note in result.notes:
        out += ["", note]
    out += ["", "_Screened by arithmetic; not a recommendation. Company sizes come from the market "
                "index and can be weeks old._", ""]
    return "\n".join(out)
