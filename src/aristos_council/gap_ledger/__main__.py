"""GAP-LEDGER-1 CLI — ``python -m aristos_council.gap_ledger <run|outcomes|score>``.

Spelled to match the package the way ``aristos_council.cohorts`` and
``aristos_council.market_index`` are: this is the only import path that exists, so it is the
only command spelled here.

Three verbs, in the order a day uses them:

``run``       the pre-market screen. Writes the day's CSV, optionally posts to Todoist.
``outcomes``  after the close, fill the four readings and SPY's day for a day (or
              every unfilled day).
``score``     the whole record, candidates against the control group.

The two network-shaped switches are OFF-by-default in the direction that costs money:
``--explain`` must be asked for, and ``--no-news`` / ``--no-todoist`` are there to turn the
charged and the outward-facing steps off.
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime, time
from pathlib import Path
from typing import Optional

from .. import market_index
from .backfill import (BACKFILL_MAX_DEFAULT, GATEWAY_RETRY_TIMEOUT_SECONDS, ensure_gateway,
                       missing_days, past_live_cutoff, run_backfill, within_live_window,
                       write_gateway_down_stub)
from .bars import YFinanceBars
from .ibkr import IBKRBars, IBKRUnavailable
from .config import DEFAULT_CONFIG, DEFAULT_ROOT, DEFAULT_RUN_TIME, GapConfig, at_ny, now_ny
from .explain import build_runner
from .ledger import ledger_days, read_all, read_day
from .news import EODHDNews
from .nyse_calendar import is_trading_day
from .outcomes import SessionNotClosed, fill_day, has_market, is_complete
from .run import format_report, run_screen
from .score import score
from .todoist import RestTodoist
from .universe import (UniverseUnavailable, names_from_index, pool_from_index,
                       read_ticker_file)


# GAP-TODOIST-RETRY-1 (output). The scheduled run's log showed "â€”" for every dash. The run forces UTF-8
# on stdout, so the file IS valid UTF-8; "â€”" is those bytes read back as cp1252 by whatever opened
# the log. Forcing UTF-8 is what produces the mojibake for an ANSI reader, so a redirected stream
# (a log file, a pipe) is written as plain ASCII instead, and only a real console keeps its glyphs.
_ASCII_PUNCTUATION = {
    "\u2014": "-", "\u2013": "-", "\u2012": "-", "\u2011": "-", "\u2212": "-",
    "\u2026": "...", "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u00d7": "x", "\u00b1": "+/-", "\u2265": ">=", "\u2264": "<=", "\u2192": "->",
    "\u00a0": " ", "\u2022": "*", "\u26a0": "!", "\u00b7": "-", "\u2713": "ok",
    "\u20ac": "EUR",
}


def ascii_safe(text: str) -> str:
    """The text with typographic punctuation spelled out and accents dropped, so a log file reads the
    same in any editor. A character with no ASCII spelling becomes '?', never an exception."""
    import unicodedata
    text = "".join(_ASCII_PUNCTUATION.get(ch, ch) for ch in text)
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch if ord(ch) < 128 else "?" for ch in text
                   if not unicodedata.combining(ch))


def _is_console(stream) -> bool:
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def _say(message: str) -> None:
    """Print, on a stream that may not be able to spell what we want to say.

    Redirected output (the scheduled run's log) is ASCII-safe; a console keeps its glyphs, and on a
    legacy code page that cannot encode them, loses the character rather than the run. Windows
    defaults to cp1252 and dies on an em dash; losing a character is acceptable, losing the run
    because of a character is not. (Lifted from ``cohorts.__main__``, which learned it the same
    way.)
    """
    if not _is_console(sys.stdout):
        message = ascii_safe(message)
    try:
        print(message, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", "") or "ascii"
        print(message.encode(encoding, "replace").decode(encoding, "replace"), flush=True)


def _parse_time(text: str) -> time:
    try:
        return datetime.strptime(text.strip(), "%H:%M").time()
    except ValueError as exc:
        raise SystemExit(f"error: --at wants HH:MM in New York time, got {text!r}") from exc


def _parse_date(text: str) -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError as exc:
        raise SystemExit(f"error: --date wants YYYY-MM-DD, got {text!r}") from exc


def _config(args) -> GapConfig:
    """The thresholds for this run. Only the pacing knobs are exposed on the command line —
    the screen's thresholds live in ``config.py`` so a day's record cannot be quietly
    rescreened at a different bar from the shell."""
    return GapConfig(chunk_size=args.chunk_size,
                     chunk_pause_seconds=args.chunk_pause)


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #
def cmd_run(args) -> int:
    config = _config(args)
    # GAP-BACKFILL-1 — the automatic catch-up-then-live-window-gate path applies ONLY to the
    # ORDINARY scheduled/no-argument invocation. An explicit --date is a direct, targeted run
    # (testing, a manual re-screen of one day) and is untouched by any of this, exactly as
    # before this change.
    is_scheduled_today = args.date is None
    day = _parse_date(args.date) if args.date else now_ny().date()
    run_at = at_ny(day, _parse_time(args.at) if args.at else DEFAULT_RUN_TIME)

    # GAP-LEDGER-RELIABILITY-1 - the two cheapest refusals come FIRST, before the index is read, the
    # gateway is waited for (up to 10 minutes) or anything is backfilled, and neither writes a
    # ledger file. Calendar before gateway: a weekend or holiday used to wait out the gateway and
    # then write a "NOT RUN, ibkr unreachable" stub for a day that has no market (Sat 2026-10-31).
    # Then the cutoff: after 09:25 ET a live scan would see post-open prices (2026-10-27..29).
    # Late catch-up of PAST days stays available through the `catch-up` command.
    if is_scheduled_today and not args.no_backfill:
        if not is_trading_day(day):
            _say(f"Gap Ledger {day.isoformat()} NYSE CLOSED: not a trading day, nothing to screen.")
            return 0
        if past_live_cutoff(now_ny()):
            _say("REFUSED: after 09:25 ET, live scan skipped")
            return 0

    try:
        if args.tickers:
            pool = read_ticker_file(args.tickers)
            pool_source = f"{args.tickers} ({len(pool)} tickers)"
        else:
            pool = pool_from_index(config_path=args.index_config)
            pool_source = f"the market index at {args.index_config}"
    except UniverseUnavailable as exc:
        _say(f"error: {exc}")
        return 2
    if args.limit:
        pool = pool[:args.limit]
        pool_source += f", first {len(pool)} by ticker (--limit)"

    # The index's company names, for the news matcher (GAP-NEWS-MATCH-1). Read even for a
    # --tickers run: if a listed name happens to be in the index, its name helps; if the
    # index is absent this is empty and the matcher falls back to ticker + primary symbol.
    company_names = names_from_index(config_path=args.index_config)

    bars = YFinanceBars(config)
    # GAP-IBKR-1 — built here and handed in, so the run entry stays factory-free. An
    # unreachable gateway is NOT fatal: the adapter connects lazily, so construction cannot
    # fail on a missing gateway, and the run reports the banner when a request does.
    ibkr = None if args.no_ibkr else IBKRBars()
    news_source = None if args.no_news else EODHDNews()
    runner = build_runner() if args.explain else None
    client = None if args.no_todoist else RestTodoist()

    try:
        if is_scheduled_today and not args.no_backfill:
            # GAP-BACKFILL-1 7a — a gateway that never answers is not a degraded live scan; it
            # is no scan at all, with the day left for the next run to pick up.
            if ibkr is not None and not ensure_gateway(ibkr, progress=_say):
                write_gateway_down_stub(day, root=args.root, run_at=run_at, todoist=client)
                _say(f"Gap Ledger {day.isoformat()} NOT RUN: IB Gateway unreachable after "
                    f"retrying for {int(GATEWAY_RETRY_TIMEOUT_SECONDS // 60)} minutes.")
                return 3
            # GAP-BACKFILL-1 1-3 — before anything else, catch up any missing/partial day.
            report = run_backfill(root=args.root, config=config, pool=pool,
                                  pool_source=pool_source, daily=bars, intraday=bars, ibkr=ibkr,
                                  news_source=news_source, company_names=company_names,
                                  todoist=client, max_days=args.backfill_max, progress=_say)
            for line in report.lines():
                _say(line)
            _say("")
            # GAP-BACKFILL-1 4 — outside the live window, stop here: safe to fire whenever the
            # laptop switches on, never mistaking a late catch-up for a fresh pre-market read.
            if not within_live_window(now_ny()):
                _say("outside live window, backfill only")
                return 0

        result = run_screen(pool=pool, pool_source=pool_source, daily=bars, intraday=bars,
                            day=day, run_at=run_at, config=config, root=args.root,
                            news_source=news_source, company_names=company_names,
                            ibkr=ibkr, explain_runner=runner, todoist=client,
                            write=not args.dry_run, refresh=args.refresh, progress=_say)
    finally:
        # Hang up whatever happened. A gateway session left open blocks the client id for
        # the next run, and ``disconnect`` never raises.
        if ibkr is not None:
            ibkr.disconnect()
    _say("")
    _say(format_report(result))
    return 0


# --------------------------------------------------------------------------- #
# catch-up (GAP-BACKFILL-1 5 — the manual entry point)
# --------------------------------------------------------------------------- #
def cmd_catch_up(args) -> int:
    if args.dry_run:
        missing = missing_days(args.root)
        if not missing:
            _say(f"catch-up: nothing missing under {args.root}")
        else:
            _say(f"{len(missing)} day(s) missing:")
            for day in missing:
                _say(f"  {day.isoformat()}")
        return 0

    config = _config(args)
    try:
        if args.tickers:
            pool = read_ticker_file(args.tickers)
            pool_source = f"{args.tickers} ({len(pool)} tickers)"
        else:
            pool = pool_from_index(config_path=args.index_config)
            pool_source = f"the market index at {args.index_config}"
    except UniverseUnavailable as exc:
        _say(f"error: {exc}")
        return 2

    company_names = names_from_index(config_path=args.index_config)
    bars = YFinanceBars(config)
    ibkr = None if args.no_ibkr else IBKRBars()
    news_source = None if args.no_news else EODHDNews()
    client = None if args.no_todoist else RestTodoist()
    try:
        report = run_backfill(root=args.root, config=config, pool=pool, pool_source=pool_source,
                              daily=bars, intraday=bars, ibkr=ibkr, news_source=news_source,
                              company_names=company_names, todoist=client, max_days=args.max,
                              progress=_say)
    finally:
        if ibkr is not None:
            ibkr.disconnect()
    _say("")
    for line in report.lines():
        _say(line)
    return 0


# --------------------------------------------------------------------------- #
# status (GAP-STATUS-1 - called by the scheduled wrapper once the run has ended)
# --------------------------------------------------------------------------- #
def cmd_status(args) -> int:
    from . import status as st
    day = _parse_date(args.date) if args.date else now_ny().date()
    facts = st.RunFacts(day=day, exit_code=args.exit_code, timed_out=args.timed_out,
                        timeout_minutes=args.timeout_minutes, explicit_reason=args.reason or "",
                        log_text=st.log_slice(args.log, args.log_offset) if args.log else "")
    client = None if args.no_todoist else RestTodoist()
    title, outcome = st.post_status(facts, client=client, root=args.root)
    _say(f"Status: {title}")
    if outcome.sent:
        _say(f"Todoist: status task {outcome.task_id} posted in '{st.PROJECT_NAME}'.")
    else:
        _say(f"Todoist: status NOT sent - {outcome.error or outcome.skipped}")
    return 0


# --------------------------------------------------------------------------- #
# outcomes
# --------------------------------------------------------------------------- #
def _unfilled_days(root: str) -> list[date]:
    """Every logged day holding at least one row without all four readings, or without the
    market's day (GAP-MARKET-BENCH-1) — which is how a day logged before SPY was recorded gets
    its SPY columns filled in on the next ``outcomes``."""
    return [day for day in ledger_days(root)
            if any(not is_complete(row) or not has_market(row)
                   for row in read_day(day, root))]


def cmd_outcomes(args) -> int:
    days = ([_parse_date(args.date)] if args.date else _unfilled_days(args.root))
    if not days:
        _say(f"Nothing to fill: every logged day under {args.root} already carries all "
             f"four readings and the market's day (or no day is logged yet).")
        return 0
    bars = YFinanceBars(_config(args))
    failures = 0
    for day in days:
        try:
            report = fill_day(day, daily=bars, intraday=bars, root=args.root)
        except SessionNotClosed as exc:
            _say(f"{day}: skipped — {exc}")
            failures += 1
            continue
        _say(report.sentence())
        for note in report.notes:
            _say(f"  note: {note}")
    return 1 if failures and len(days) == failures else 0


# --------------------------------------------------------------------------- #
# score
# --------------------------------------------------------------------------- #
def cmd_score(args) -> int:
    days = read_all(args.root)
    if not days:
        _say(f"No days logged under {args.root} yet — run the screen first.")
        return 0
    cfg = _config(args)
    card = score(days, config=cfg)
    _say(f"Gap Ledger scorecard — {args.root}")
    _say("")
    for line in card.lines():
        _say(line)
    # GAP-BACKFILL-1 3 — split out once ANY day was backfilled; silent otherwise, so a record
    # with no backfilled day (the common case today) reads exactly as it always has.
    has_backfilled = any(row.backfilled == "true" for rows in days.values() for row in rows)
    if has_backfilled:
        _say("")
        _say("Live days only:")
        for line in score(days, config=cfg, origin="live").lines():
            _say(f"  {line}")
        _say("")
        _say("Backfilled days only:")
        for line in score(days, config=cfg, origin="backfilled").lines():
            _say(f"  {line}")
    return 0


# --------------------------------------------------------------------------- #
# the parser
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m aristos_council.gap_ledger",
        description="Gap Ledger — a pre-market news-movers screener that keeps score of "
                    "itself. Maths picks the names; no recommendations are made.")
    parser.add_argument("--root", default=DEFAULT_ROOT,
                        help=f"where the day's CSVs live (default: {DEFAULT_ROOT})")
    parser.add_argument("--chunk-size", type=int, default=DEFAULT_CONFIG.chunk_size,
                        help="tickers per provider request")
    parser.add_argument("--chunk-pause", type=float,
                        default=DEFAULT_CONFIG.chunk_pause_seconds,
                        help="seconds to wait between requests")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="the pre-market screen")
    p_run.add_argument("--date", help="the market date to screen (default: today, ET)")
    p_run.add_argument("--at", help="the run time in New York time, HH:MM "
                                    f"(default: {DEFAULT_RUN_TIME.strftime('%H:%M')})")
    p_run.add_argument("--tickers", help="screen this file (one ticker per line) instead "
                                         "of the market index")
    p_run.add_argument("--index-config", default=str(market_index.DEFAULT_CONFIG),
                       help="where to read the market index location from")
    p_run.add_argument("--limit", type=int, default=0,
                       help="screen only the first N names of the pool (for a smoke test)")
    p_run.add_argument("--explain", action="store_true",
                       help="one cheap LLM call for one plain-English line per name "
                            "(off by default; bills API credits)")
    p_run.add_argument("--no-news", action="store_true",
                       help="skip EODHD news; every name is marked 'news not fetched'")
    p_run.add_argument("--no-todoist", action="store_true",
                       help="do not create a Todoist task")
    p_run.add_argument("--no-ibkr", action="store_true",
                       help="skip Interactive Brokers verification; screen on yfinance "
                            "prices with the tape-density trust tests (the report says so)")
    p_run.add_argument("--refresh", action="store_true",
                       help="ignore the cached daily bars and refetch them")
    p_run.add_argument("--dry-run", action="store_true",
                       help="screen and print, but write no CSV")
    p_run.add_argument("--no-backfill", action="store_true",
                       help="skip the automatic catch-up this run does before screening "
                            "(GAP-BACKFILL-1); has no effect together with --date")
    p_run.add_argument("--backfill-max", type=int, default=BACKFILL_MAX_DEFAULT,
                       help=f"cap on days caught up per run (default {BACKFILL_MAX_DEFAULT})")
    p_run.set_defaults(func=cmd_run)

    p_catchup = sub.add_parser("catch-up", help="fill missing/partial days from historical "
                                                "data only (GAP-BACKFILL-1)")
    p_catchup.add_argument("--max", type=int, default=BACKFILL_MAX_DEFAULT,
                           help=f"cap on days filled this call (default {BACKFILL_MAX_DEFAULT})")
    p_catchup.add_argument("--dry-run", action="store_true",
                           help="list the missing days without fetching anything")
    p_catchup.add_argument("--tickers", help="screen this file (one ticker per line) instead "
                                             "of the market index")
    p_catchup.add_argument("--index-config", default=str(market_index.DEFAULT_CONFIG),
                           help="where to read the market index location from")
    p_catchup.add_argument("--no-news", action="store_true",
                           help="skip EODHD news for backfilled days")
    p_catchup.add_argument("--no-todoist", action="store_true",
                           help="do not post or update a Todoist task for a backfilled day")
    p_catchup.add_argument("--no-ibkr", action="store_true",
                           help="backfill on yfinance only (no IBKR history)")
    p_catchup.set_defaults(func=cmd_catch_up)

    p_status = sub.add_parser("status", help="post this run's one-line status task to Todoist "
                                             "(GAP-STATUS-1; called by the scheduled wrapper)")
    p_status.add_argument("--date", help="market date (default: today, New York)")
    p_status.add_argument("--exit-code", type=int, help="the screen process's exit code")
    p_status.add_argument("--timed-out", action="store_true",
                          help="the wrapper killed the process at its time limit")
    p_status.add_argument("--timeout-minutes", type=float)
    p_status.add_argument("--reason", help="extra reason text to append")
    p_status.add_argument("--log", help="the run log, to quote on a failure")
    p_status.add_argument("--log-offset", type=int, default=0,
                          help="byte offset where this run's output began in --log")
    p_status.add_argument("--no-todoist", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_out = sub.add_parser("outcomes", help="after the close, fill open/10:00/11:30/close")
    p_out.add_argument("--date", help="one market date (default: every unfilled day)")
    p_out.set_defaults(func=cmd_outcomes)

    p_score = sub.add_parser("score", help="candidates vs control group, over all days")
    p_score.set_defaults(func=cmd_score)
    return parser


def _load_env() -> None:
    """Pick up EODHD_API_KEY / TODOIST_API_TOKEN / ANTHROPIC_API_KEY from the local .env,
    the way ``app.py`` and ``cohorts.__main__`` do at start.

    Guarded: python-dotenv is a ``ui`` extra and the keys may already be exported. Under
    pytest this is a no-op by design — TEST-ISOLATION-1 silences ``load_dotenv`` for the
    whole suite, so a test can never screen against the owner's real key.
    """
    try:
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).resolve().parents[3] / ".env")
    except Exception:
        pass


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:                                          # UTF-8 where the console allows it
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    logging.basicConfig(level=logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    _load_env()
    return args.func(args)


if __name__ == "__main__":                        # pragma: no cover
    raise SystemExit(main())
