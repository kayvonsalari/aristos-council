"""BARGAIN-SCAN-1 CLI - ``python -m aristos_council.bargain_scan <command>``.

``run``             the weekly scan: score the holdings, screen, compare with the last list,
                    write the PDF, post one Todoist task with the PDF attached. ``--dry-run``
                    spends no EODHD units, posts nothing and saves no list.
``import-holdings`` rebuild the local holdings file from the broker exports in
                    ``data/local/bargain_scan/holdings_in/`` (files are only read).
``sample``          a PDF on made-up companies, to check the layout; ``--send`` also posts it
                    as a TEST task. Free.
``fill``            a one-off: fetch the missing profit histories under a stop the owner names
                    (``--max-units``). Writes no report and changes no list.
``status``          the unit ledger and the last saved list.
``notify-failure``  post the FAILED task; called by the scheduled wrapper when the scan itself
                    died or was killed by the watchdog.
"""
from __future__ import annotations

import argparse
import sys
import traceback
from datetime import date

from . import deliver, holdings, pdf, report, why
from .config import data_dir, load_config
from .pipeline import Store, run_scan
from .units import UnitLedger


def _log(message: str) -> None:
    print(message, flush=True)


def _ledger(cfg, root, today, run_stop=None) -> UnitLedger:
    return UnitLedger(root / "units_ledger.json", monthly_cap=cfg.units.monthly_cap,
                      run_stop=cfg.units.per_run_stop if run_stop is None else run_stop, today=today)


def _why_targets(changes, cfg) -> list[dict]:
    rows = changes.fell + [r for r in changes.new if r["ticker"] not in {f["ticker"] for f in changes.fell}]
    return [dict(key=r["ticker"], name=report.display_name(r), ticker=r["ticker"],
                 country=r.get("home_country") or r.get("region") or "",
                 below_high=r["pct_below_high"], week_change=r.get("week_change_pct"))
            for r in rows[:cfg.why.max_lines]]


def _holdings_step(cfg, root, sources, store, ledger, today, *, use_eodhd):
    """(HoldingsResult or None, why not). The check never stops the scan."""
    if not cfg.holdings.enabled:
        return None, "The holdings check is switched off in the rule file."
    listed = holdings.load(holdings.holdings_path(root))
    if not listed:
        return None, (f"No holdings file yet. Put your broker exports in {holdings.inbox(root)} and run "
                      f"the import-holdings command.")
    try:
        return holdings.score(cfg, sources, store, ledger, listed, today=today, use_eodhd=use_eodhd,
                              log=_log), ""
    except Exception as error:                  # noqa: BLE001 - the list must still be reported
        traceback.print_exc()
        return None, f"The holdings check failed this week ({type(error).__name__}: {str(error)[:150]})."


def cmd_run(args) -> int:
    from .fetch import RealSources
    cfg, root, today = load_config(), data_dir(), date.today()
    store = Store(root)
    state, problem = "", ""
    try:
        ledger = _ledger(cfg, root, today)
        sources = RealSources(root, cfg, today, log=_log)
        # Holdings first: their few profit-history lookups come out of the same 500-unit stop,
        # and page 1 of the report is about them.
        if args.no_holdings:
            held, held_error = None, "The holdings check was switched off for this run."
        else:
            held, held_error = _holdings_step(cfg, root, sources, store, ledger, today,
                                              use_eodhd=not args.dry_run)
        result = run_scan(cfg, sources, store, ledger, today=today, use_eodhd=not args.dry_run, log=_log)
        changes = report.compare(result, store.previous_list(today), cfg)
        flagged = None
        if held is not None:
            holdings.find_switches(held, [result.rows[t] for t in result.passing], cfg)
            flagged = held.flagged
        lines, why_note = {}, ""
        if args.no_why or not cfg.why.enabled:
            why_note = "Reasons were not looked up in this run."
        else:
            targets = _why_targets(changes, cfg)
            lines, why_note = why.write_lines(targets, model=cfg.why.model,
                                              timeout=cfg.why.timeout_seconds,
                                              work_dir=root / "why_work", log=_log)
            asked = len(targets)
            total = len(changes.new) + len(changes.fell)
            if total > asked:
                why_note = (why_note + " " if why_note else "") + (
                    f"Reasons were looked up for {asked} companies only (the limit per run).")
        stop = result.stop or (held.stop if held is not None else "")
        if stop:
            state = "STOPPED"
            owed = len(result.waiting) + (len(held.waiting) if held is not None else 0)
            problem = f"Stopped early: {stop}. {owed} companies wait for the next run."
        headline = report.headline(changes, flagged)
        counts = report.counts_line(changes, holdings.flagged_count(flagged))
        text = report.render(result, changes, cfg, why=lines, why_note=why_note, dry_run=args.dry_run,
                             flagged=flagged)
        stem = f"{'dry_' if args.dry_run else ''}bargain_scan_{today.isoformat()}"
        path = store.reports_dir / f"{stem}.md"
        path.write_text(text, encoding="utf-8")
        pdf_path, pdf_problem = None, ""
        try:
            pdf_path = pdf.write_pdf(store.reports_dir / f"{stem}.pdf", day=today, headline=headline,
                                     counts=counts, changes=changes, result=result, cfg=cfg, holdings=held,
                                     holdings_error=held_error, why=lines, why_note=why_note,
                                     problem=problem, dry_run=args.dry_run)
        except Exception as error:              # noqa: BLE001 - the task must still be posted
            traceback.print_exc()
            pdf_problem = (f"The PDF could not be written ({type(error).__name__}: {str(error)[:120]}). "
                           f"The text report is at {path}.")
        if not args.dry_run:
            store.save_list(today, changes.companies, {"funnel": result.funnel,
                                                       "waiting": result.waiting})
        _log(text)
        _log(f"report: {pdf_path or path}")
        if args.dry_run or args.no_todoist:
            _log("Todoist: not sent (switched off for this run)")
        else:
            _log(deliver.deliver(
                day=today, project=cfg.todoist_project, title=deliver.task_title(today, state=state),
                description=deliver.task_description(headline=headline, counts=counts,
                                                     problem=" ".join(p for p in (problem, pdf_problem) if p)),
                pdf=pdf_path))
        return 0
    except Exception as error:                  # noqa: BLE001 - a failed scan must still say so
        traceback.print_exc()
        reason = f"{type(error).__name__}: {str(error)[:200]}"
        if not (args.dry_run or args.no_todoist):
            _log(deliver.deliver(
                day=today, project=cfg.todoist_project, title=deliver.task_title(today, state="FAILED"),
                description=deliver.task_description(headline="", counts="",
                                                     problem=f"The scan failed: {reason}")))
        return 1


def cmd_import_holdings(args) -> int:
    root = data_dir()
    folder, target = holdings.inbox(root), holdings.holdings_path(root)
    folder.mkdir(parents=True, exist_ok=True)
    listed, notes = holdings.import_folder(folder, holdings.load(target))
    for note in notes:
        _log(note)
    if not listed:
        _log(f"No positions found. Put broker exports (CSV) in {folder} and run this again.")
        return 1
    holdings.save(target, listed)
    stocks = [h for h in listed if h.kind == "stock"]
    _log(f"wrote {target}: {len(stocks)} single stocks, {len(listed) - len(stocks)} funds or other")
    return 0


def cmd_sample(args) -> int:
    from . import sample
    cfg, root, today = load_config(), data_dir(), date.today()
    result, changes, held = sample.build(cfg, today)
    headline = "SAMPLE (made-up data): " + report.headline(changes, held.flagged)
    counts = report.counts_line(changes, holdings.flagged_count(held.flagged))
    folder = root / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    path = pdf.write_pdf(folder / f"sample_bargain_scan_{today.isoformat()}.pdf", day=today, headline=headline,
                         counts=counts, changes=changes, result=result, cfg=cfg, holdings=held)
    _log(f"sample report: {path}")
    if args.send:
        _log(deliver.deliver(day=today, project=cfg.todoist_project,
                             title=deliver.task_title(today, state="TEST"),
                             description=deliver.task_description(headline=headline, counts=counts), pdf=path))
    return 0


def cmd_fill(args) -> int:
    from .fetch import RealSources
    cfg, root, today = load_config(), data_dir(), date.today()
    ledger = _ledger(cfg, root, today, run_stop=args.max_units)
    result = run_scan(cfg, RealSources(root, cfg, today, log=_log), Store(root), ledger,
                      today=today, use_eodhd=True, log=_log)
    _log(f"fill: {result.lookups} lookups, {result.units_run:,} units this run, "
         f"{result.units_month:,} this month; {len(result.waiting)} still waiting"
         + (f"; stopped: {result.stop}" if result.stop else ""))
    _log(f"funnel: {result.funnel}")
    return 0


def cmd_status(args) -> int:
    cfg, root, today = load_config(), data_dir(), date.today()
    ledger = _ledger(cfg, root, today)
    _log(f"data folder: {root}")
    _log(f"EODHD units this month ({ledger.month}): {ledger.month_units:,} of {cfg.units.monthly_cap:,}; "
         f"stop per run {cfg.units.per_run_stop:,}")
    last = Store(root).previous_list(date.max)
    _log(f"last list: {last['as_of']}, {len(last['companies'])} companies" if last else "last list: none")
    _log(f"Todoist token file: {deliver.token_file()} "
         f"({'found' if deliver.token_file().exists() else 'missing'})")
    listed = holdings.load(holdings.holdings_path(root))
    _log(f"holdings file: {sum(1 for h in listed if h.kind == 'stock')} single stocks, "
         f"{sum(1 for h in listed if h.kind != 'stock')} funds or other" if listed
         else f"holdings file: none ({holdings.holdings_path(root)})")
    return 0


def cmd_notify_failure(args) -> int:
    cfg, today = load_config(), date.today()
    _log(deliver.deliver(
        day=today, project=cfg.todoist_project, title=deliver.task_title(today, state="FAILED"),
        description=deliver.task_description(headline="", counts="",
                                             problem=f"The scan failed: {args.reason}")))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aristos_council.bargain_scan")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--no-todoist", action="store_true")
    run.add_argument("--no-why", action="store_true")
    run.add_argument("--no-holdings", action="store_true")
    run.set_defaults(func=cmd_run)
    sub.add_parser("import-holdings").set_defaults(func=cmd_import_holdings)
    sample = sub.add_parser("sample")
    sample.add_argument("--send", action="store_true")
    sample.set_defaults(func=cmd_sample)
    fill = sub.add_parser("fill")
    fill.add_argument("--max-units", type=int, required=True)
    fill.set_defaults(func=cmd_fill)
    sub.add_parser("status").set_defaults(func=cmd_status)
    failure = sub.add_parser("notify-failure")
    failure.add_argument("--reason", required=True)
    failure.set_defaults(func=cmd_notify_failure)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
