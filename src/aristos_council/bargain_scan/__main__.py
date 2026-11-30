"""BARGAIN-SCAN-1 CLI - ``python -m aristos_council.bargain_scan <run|fill|status|notify-failure>``.

``run``             the weekly scan: screen, compare with the last list, write the report, post
                    one Todoist task. ``--dry-run`` spends no EODHD units, posts nothing and
                    saves no list.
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

from . import deliver, report, why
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


def cmd_run(args) -> int:
    from .fetch import RealSources
    cfg, root, today = load_config(), data_dir(), date.today()
    store = Store(root)
    state, problem = "", ""
    try:
        ledger = _ledger(cfg, root, today)
        result = run_scan(cfg, RealSources(root, cfg, today, log=_log), store, ledger,
                          today=today, use_eodhd=not args.dry_run, log=_log)
        changes = report.compare(result, store.previous_list(today), cfg)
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
        text = report.render(result, changes, cfg, why=lines, why_note=why_note, dry_run=args.dry_run)
        name = f"{'dry_' if args.dry_run else ''}bargain_scan_{today.isoformat()}.md"
        path = store.reports_dir / name
        path.write_text(text, encoding="utf-8")
        if not args.dry_run:
            store.save_list(today, changes.companies, {"funnel": result.funnel,
                                                       "waiting": result.waiting})
        if result.stop:
            state = "STOPPED"
            problem = (f"Stopped early: {result.stop}. {len(result.waiting)} companies wait for "
                       f"the next run.")
        _log(text)
        _log(f"report: {path}")
        if args.dry_run or args.no_todoist:
            _log("Todoist: not sent (switched off for this run)")
        else:
            _log(deliver.deliver(
                day=today, project=cfg.todoist_project, title=deliver.task_title(today, state=state),
                description=deliver.task_description(headline=report.headline(changes),
                                                     counts=report.counts_line(changes),
                                                     report_path=str(path), problem=problem)))
        return 0
    except Exception as error:                  # noqa: BLE001 - a failed scan must still say so
        traceback.print_exc()
        reason = f"{type(error).__name__}: {str(error)[:200]}"
        if not (args.dry_run or args.no_todoist):
            _log(deliver.deliver(
                day=today, project=cfg.todoist_project, title=deliver.task_title(today, state="FAILED"),
                description=deliver.task_description(headline="", counts="", report_path="",
                                                     problem=f"The scan failed: {reason}")))
        return 1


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
    return 0


def cmd_notify_failure(args) -> int:
    cfg, today = load_config(), date.today()
    _log(deliver.deliver(
        day=today, project=cfg.todoist_project, title=deliver.task_title(today, state="FAILED"),
        description=deliver.task_description(headline="", counts="", report_path="",
                                             problem=f"The scan failed: {args.reason}")))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aristos_council.bargain_scan")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--no-todoist", action="store_true")
    run.add_argument("--no-why", action="store_true")
    run.set_defaults(func=cmd_run)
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
