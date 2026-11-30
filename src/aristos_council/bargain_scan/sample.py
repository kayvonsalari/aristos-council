"""A report on MADE-UP companies, for checking the PDF's layout and the Todoist attachment
without running a scan: ``python -m aristos_council.bargain_scan sample [--send]``.

Free: no Yahoo, no EODHD. Every name below is invented and says so.
"""
from __future__ import annotations

from datetime import date

from . import holdings as holdings_mod
from . import report
from .config import Config
from .pipeline import ScanResult


def _row(ticker, name, country, sector, *, below, change, fwd, avg, upside, analysts=8, size=4200.0,
         week=None, chip="", flags=(), rank=1, region="Europe ex UK"):
    return dict(ticker=ticker, yahoo=ticker, name=name, long_name=name, home_country=country, region=region,
                sector=sector, pct_below_high=below, fc_change_pct=change, fwd_pe=fwd, avg_pe=avg,
                fwd_vs_avg_pct=(fwd / avg - 1) * 100, analyst_upside_pct=upside, n_analysts=analysts,
                size_eur_m=size, week_change_pct=week, chip_ai=chip, owned=False, flags=list(flags), rank=rank)


def build(cfg: Config, today: date):
    """(result, changes, holdings) on invented data."""
    a = _row("EXA.XX", "Example Tools AG (made up)", "Germany", "Industrials", below=41, change=2, fwd=9.1,
             avg=15.0, upside=45, rank=1)
    b = _row("EXB.XX", "Example Foods plc (made up)", "United Kingdom", "Consumer Defensive", below=33, change=-1,
             fwd=11.5, avg=16.2, upside=28, rank=2, region="UK", flags=["2 or fewer analysts"], analysts=2)
    c = _row("EXC.XX", "Example Chips NV (made up)", "Netherlands", "Technology", below=38, change=4, fwd=14.0,
             avg=24.0, upside=36, rank=3, chip="chip-related", week=-13.0)
    result = ScanResult(today=today, rows={r["ticker"]: r for r in (a, b, c)}, passing=["EXA.XX", "EXB.XX", "EXC.XX"],
                        funnel=dict(universe=12000, liquid=6500, fallen=3500, profitable=1400, debt_ok=900,
                                    covered=700, passing=3), units_run=0, units_month=0,
                        notes=["SAMPLE: every company and figure in this file is made up."])
    gone = dict(ticker="EXD.XX", name="Example Retail SA (made up)", long_name="Example Retail SA (made up)")
    changes = report.Changes(previous_date="2026-11-23", previous_count=3, new=[a, b],
                             left=[(gone, "recovered: now 18% below its one-year high, less than 25%")],
                             fell=[c], companies={r["ticker"]: r for r in (a, b, c)})
    mine = dict(yahoo="EXH.XX", name="Example Machines SE (made up)", long_name="Example Machines SE (made up)",
                account="Sample broker", sector="Industrials", region="Europe ex UK", pct_below_high=6.0,
                fc_change_pct=-9.0, fwd_pe=24.0, avg_pe=18.0, fwd_vs_avg_pct=33.3, analyst_upside_pct=3.0,
                chip_ai="", notes=[], owned=True, gain_now_pct=23.0)
    other = dict(yahoo="EXS.XX", name="Example Semis Inc (made up)", long_name="Example Semis Inc (made up)",
                 account="Sample broker", sector="Technology", region="US", pct_below_high=12.0,
                 fc_change_pct=6.0, fwd_pe=None, avg_pe=None, analyst_upside_pct=11.0, chip_ai="chip-related",
                 notes=["price against its own average: no stored profit history"], owned=True,
                 gain_now_pct=-14.0)
    unknown = dict(other, yahoo="EXU.XX", name="Example Unknown Cost Ltd (made up)",
                   long_name="Example Unknown Cost Ltd (made up)", chip_ai="", gain_now_pct=None, notes=[])
    for row in (mine, other, unknown):
        row["sale"] = holdings_mod.sale_words(row["gain_now_pct"], cfg)
    held = holdings_mod.HoldingsResult(
        rows=[mine, other, unknown], as_of="2026-11-19",
        skipped=[holdings_mod.Holding(name="Example World ETF (made up)", kind="fund")],
        unresolved=[(holdings_mod.Holding(name="Example Delisted plc (made up)"),
                     "no market ticker is known for it (add one in the yahoo column of holdings.csv)")])
    holdings_mod.find_switches(held, [a, b, c], cfg)
    return result, changes, held
