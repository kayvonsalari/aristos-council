"""BARGAIN-SCAN-1 - the weekly holdings check, the PDF and the Todoist attachment, on made-up
data. No network, no keys, no broker: holdings come from files and nothing else.

Pinned here: funds are skipped and said so, a holding with no ticker is named and never guessed,
a holding is flagged only when the alternative is better on EVERY measure both have, the gain or
loss wording (and "price unknown"), holdings lookups share the scan's unit stop, the task holds
one sentence and the counts, and a PDF that cannot be attached is said so in the task.
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from aristos_council.bargain_scan import deliver, holdings, report, sample
from aristos_council.bargain_scan.config import load_config
from aristos_council.bargain_scan.pipeline import Store, run_scan
from aristos_council.bargain_scan.units import UnitLedger
from .test_bargain_scan import CFG, DAYS, FALLS, TODAY, FakeSources, FakeTodoist, _previous, _scan

H = holdings.Holding


# --------------------------------------------------------------------------- #
# reading broker exports
# --------------------------------------------------------------------------- #
IBKR_TEXT = """Statement,Header,Field Name,Field Value
Statement,Data,Period,"November 19, 2026"
Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Mult,Cost Price,Cost Basis,Close Price,Value,Unrealized P/L,Code
Open Positions,Data,Summary,Stocks,EUR,AAA1,100,1,50,5000,60,6000,1000,
Open Positions,Data,Summary,Stocks,EUR,WETF,10,1,100,1000,90,900,-100,
Open Positions,Total,,Stocks,EUR,,,,,6000,,6900,900,
Financial Instrument Information,Header,Asset Category,Symbol,Description,Conid,Security ID,Underlying,Listing Exch,Multiplier,Type,Code
Financial Instrument Information,Data,Stocks,AAA1,ALPHA INC,1,ISIN-AAA.US,AAA1,IBIS,1,COMMON,
Financial Instrument Information,Data,Stocks,WETF,EXAMPLE WORLD ETF,2,IE000000,WETF,IBIS,1,ETF,
"""
II_TEXT = """﻿Symbol,Name,Qty,Price,Gain/Loss %,Average Price
BBB,Beta Inc,8,$50.00,-22.06%,$64.00
n/a,DEAD ORD USD0.02,100,£0.00,-100.00%,£11.38
VVV,Vanguard Example ETF $Dis GBP,5,£10,"1,010.50%",£1
,,,,-12.92%,
"""


def test_ibkr_statement_gives_positions_types_and_gain_but_no_amounts():
    rows = holdings.read_ibkr_statement(IBKR_TEXT)
    assert [(h.ticker, h.kind, h.isin, h.account, h.as_of) for h in rows] == [
        ("AAA1", "stock", "ISIN-AAA.US", "IBKR", "2026-11-19"), ("WETF", "fund", "IE000000", "IBKR", "2026-11-19")]
    assert rows[0].gain_pct == pytest.approx(20.0) and rows[1].gain_pct == pytest.approx(-10.0)
    assert not {"quantity", "cost", "value"} & set(holdings.COLUMNS)


def test_ii_export_skips_total_lines_and_spots_funds():
    rows = holdings.read_ii_export(II_TEXT, account="second account", as_of="2026-11-21")
    assert [(h.name, h.ticker, h.kind) for h in rows] == [
        ("Beta Inc", "BBB", "stock"), ("DEAD ORD USD0.02", "", "stock"),
        ("Vanguard Example ETF $Dis GBP", "VVV", "fund")]
    assert rows[0].gain_pct == pytest.approx(-22.06) and rows[2].gain_pct == pytest.approx(1010.5)


def test_import_keeps_the_owners_own_columns_and_round_trips(tmp_path):
    folder = tmp_path / "holdings_in"
    folder.mkdir()
    (folder / "statement.csv").write_text(IBKR_TEXT, encoding="utf-8")
    (folder / "second account.csv").write_text(II_TEXT, encoding="utf-8")
    (folder / "notes.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    first, notes = holdings.import_folder(folder, [])
    assert len(first) == 5 and any("not a format" in n for n in notes)
    assert {h.account for h in first} == {"IBKR", "second account"}
    pick = lambda rows, ticker: next(h for h in rows if h.ticker == ticker)      # noqa: E731
    pick(first, "AAA1").yahoo, pick(first, "AAA1").chip_ai, pick(first, "WETF").kind = "AAA", "AI-related", "stock"
    holdings.save(tmp_path / "holdings.csv", first)
    again, _ = holdings.import_folder(folder, holdings.load(tmp_path / "holdings.csv"))
    alpha = pick(again, "AAA1")
    assert (alpha.yahoo, alpha.chip_ai, pick(again, "WETF").kind) == ("AAA", "AI-related", "stock")
    assert alpha.gain_pct == pytest.approx(20.0)


# --------------------------------------------------------------------------- #
# gain or loss
# --------------------------------------------------------------------------- #
def test_sale_wording():
    assert holdings.sale_words(23.4, CFG) == "a gain of about 23% (taxable gain)"
    assert holdings.sale_words(-14.0, CFG) == "a loss of about 14% (usable loss)"
    assert holdings.sale_words(1.0, CFG) == "about break-even"
    assert holdings.sale_words(None, CFG) == "price unknown"


def test_gain_moves_with_the_price_since_the_export():
    close = pd.Series([100.0] * 250 + [110.0] * 10, index=DAYS)
    day = str(DAYS[240].date())
    assert holdings.gain_now(H("x", gain_pct=20.0, as_of=day), close) == pytest.approx(32.0)
    assert holdings.gain_now(H("x", gain_pct=20.0), close) == pytest.approx(20.0)      # no date: as exported
    assert holdings.gain_now(H("x"), close) is None                                    # price unknown


# --------------------------------------------------------------------------- #
# scoring
# --------------------------------------------------------------------------- #
MINE = [H("Alpha Inc", ticker="AAA1", isin="ISIN-AAA.US", account="IBKR", gain_pct=20.0, as_of="2026-11-17"),
        H("Example World ETF", ticker="WETF", kind="fund"),
        H("Dead plc", ticker=""),
        H("Chipco", yahoo="CHIP", account="second account")]


def _score(tmp_path, sources, *, run_stop=500, use_eodhd=True):
    store = Store(tmp_path)
    ledger = UnitLedger(tmp_path / "units.json", monthly_cap=20_000, run_stop=run_stop, today=TODAY)
    result = holdings.score(CFG, sources, store, ledger, MINE, today=TODAY, use_eodhd=use_eodhd,
                            log=lambda _: None)
    return result, store, ledger


def test_single_stocks_are_scored_funds_skipped_and_an_unknown_ticker_named(tmp_path):
    result, _, ledger = _score(tmp_path, FakeSources(FALLS))
    assert [h.name for h in result.skipped] == ["Example World ETF"]
    assert [(h.name, reason[:27]) for h, reason in result.unresolved] == [("Dead plc", "no market ticker is known f")]
    alpha = next(r for r in result.rows if r["name"] == "Alpha Inc")
    assert alpha["pct_below_high"] == pytest.approx(40.0)             # the screen's own measures
    assert alpha["fc_change_pct"] == pytest.approx(0.0)
    assert alpha["fwd_vs_avg_pct"] == pytest.approx(-70.0)            # 6 against its own 20
    assert alpha["analyst_upside_pct"] == pytest.approx(50.0)
    assert alpha["sale"] == "a gain of about 20% (taxable gain)" and alpha["account"] == "IBKR"
    chip = next(r for r in result.rows if r["name"] == "Chipco")
    assert chip["chip_ai"] == "chip-related" and chip["sale"] == "price unknown"
    assert ledger.run_units == 20 and result.as_of == "2026-11-17"


def test_holdings_lookups_share_the_scans_stop_and_are_not_paid_twice(tmp_path):
    sources = FakeSources(FALLS)
    result, store, ledger = _score(tmp_path, sources, run_stop=30)
    assert sources.eodhd_calls == ["AAA.US", "CHIP.US"] and not result.stop
    scan = run_scan(CFG, sources, store, ledger, today=TODAY, log=lambda _: None)
    assert sources.eodhd_calls == ["AAA.US", "CHIP.US", "BBB.US"]     # 30 units in all, then the stop
    assert ledger.run_units == 30 and "stop" in scan.stop and scan.waiting == ["CCC.US"]


def test_a_holding_waits_when_the_stop_is_reached_and_a_dry_run_spends_nothing(tmp_path):
    result, _, ledger = _score(tmp_path, FakeSources(FALLS), run_stop=10)
    assert ledger.run_units == 10 and result.waiting == ["Chipco"] and "stop" in result.stop
    waiting = next(r for r in result.rows if r["name"] == "Chipco")
    assert waiting.get("fwd_vs_avg_pct") is None
    assert "price against its own average: waiting for its EODHD lookup" in waiting["notes"]
    dry_sources = FakeSources(FALLS)
    dry, _, dry_ledger = _score(tmp_path / "dry", dry_sources, use_eodhd=False)
    assert dry_sources.eodhd_calls == [] and dry_ledger.run_units == 0 and not dry.stop


# --------------------------------------------------------------------------- #
# "worth a look: possible switch"
# --------------------------------------------------------------------------- #
def _mine(**kw):
    return {**dict(yahoo="H", long_name="Holding Co", sector="Industrials", region="US", fc_change_pct=-9.0,
                   fwd_vs_avg_pct=33.0, analyst_upside_pct=3.0), **kw}


def _other(**kw):
    return {**dict(yahoo="C", long_name="Cheap Co", sector="Industrials", region="UK", fc_change_pct=2.0,
                   fwd_vs_avg_pct=-39.0, analyst_upside_pct=45.0, n_analysts=8, rank=1, flags=[]), **kw}


def _flag(mine, others):
    result = holdings.HoldingsResult(rows=[mine])
    holdings.find_switches(result, others, CFG)
    return result.flagged


def test_flagged_only_when_the_alternative_is_better_on_every_shared_measure():
    flagged = _flag(_mine(), [_other()])
    assert flagged[0]["alternative"]["long_name"] == "Cheap Co" and flagged[0]["basis"] == "same sector"
    assert len(flagged[0]["reasons"]) == 3
    assert _flag(_mine(), [_other(analyst_upside_pct=10.0)]) == []          # better on two, not on the third
    assert _flag(_mine(), [_other(fc_change_pct=-5.0)]) == []               # 4 points better: under the margin
    assert _flag(_mine(analyst_upside_pct=None), [_other()]) == []          # "could not compare" is not "weaker"
    assert _flag(_mine(), [_other(fwd_vs_avg_pct=None)]) == []
    assert load_config().holdings.min_measures == 3                         # the tracked rule: all three


def test_the_alternative_must_share_sector_or_region_and_be_followed_and_not_owned():
    assert _flag(_mine(), [_other(sector="Energy")]) == []                  # neither sector nor region
    assert _flag(_mine(), [_other(sector="Energy", region="US")])[0]["basis"] == "same region"
    assert _flag(_mine(), [_other(n_analysts=2)]) == []
    assert _flag(_mine(), [_other(owned=True)]) == []
    assert _flag(_mine(), [_other(yahoo="H")]) == []                        # never against itself
    assert _flag(_mine(), [_other(flags=["ratio below 4 (too good to be true?)"])]) == []
    assert _flag(_mine(notes=["caution: ratio differs from Yahoo's by +585%"]), [_other()]) == []


def test_the_closest_match_wins_and_a_chip_alternative_only_when_there_is_no_other():
    near = _other(long_name="Near", yahoo="N", region="US", rank=9)
    far = _other(long_name="Far", yahoo="F", rank=1)
    assert _flag(_mine(), [far, near])[0]["alternative"]["long_name"] == "Near"
    assert _flag(_mine(), [far, near])[0]["basis"] == "same sector and region"
    chip = _other(long_name="Chip", yahoo="X", chip_ai="chip-related", rank=1)
    plain = _other(long_name="Plain", yahoo="P", rank=5)
    assert _flag(_mine(), [chip, plain])[0]["alternative"]["long_name"] == "Plain"
    assert _flag(_mine(), [chip])[0]["alternative"]["long_name"] == "Chip"


# --------------------------------------------------------------------------- #
# the sentence and the counts
# --------------------------------------------------------------------------- #
def test_headline_order_and_counts(tmp_path):
    result, _ = _scan(tmp_path, FakeSources(FALLS))
    result.rows["AAA.US"]["week_change_pct"] = -12.0
    changes = report.compare(result, _previous("AAA.US"), CFG)
    flagged = [dict(holding=_mine(), alternative=_other(), basis="same sector", reasons=["x"])]
    said = report.headline(changes, flagged)
    assert said.startswith("Holding Co, which you hold, is worth a look") and "Cheap Co" in said
    second = dict(flagged[0], holding=_mine(yahoo="H2"))
    assert report.headline(changes, flagged + [second]).endswith("(One other holding is flagged too.)")
    assert holdings.flagged_count(flagged * 2) == 1                   # one company in two accounts
    assert holdings.flagged_count(None) is None
    assert report.headline(changes, []).startswith("Alpha Inc fell 12%")
    changes.fell[0]["owned"] = True                                   # a list company you hold fell: first
    assert report.headline(changes, flagged).startswith("Alpha Inc (you own it) fell 12%")
    assert report.counts_line(changes, 1).endswith("Fell 10% or more this week: 1 · Holdings flagged: 1")
    assert "Holdings flagged" not in report.counts_line(changes)      # the check did not run


# --------------------------------------------------------------------------- #
# the task and its PDF
# --------------------------------------------------------------------------- #
class FakeFiles:
    def __init__(self, existing=(), *, refuse=False):
        self.existing, self.refuse, self.calls = list(existing), refuse, []

    def comments(self, task_id):
        return list(self.existing)

    def delete_comment(self, comment_id):
        self.calls.append(("delete", comment_id))

    def upload(self, path):
        if self.refuse:
            raise deliver.TodoistUnavailable("Todoist refused POST /uploads: HTTP 403")
        self.calls.append(("upload", path.name))
        return {"file_url": "https://files.example/x.pdf", "file_name": path.name,
                "file_type": "application/pdf", "resource_type": "file"}

    def add_comment(self, task_id, content, attachment):
        self.calls.append(("comment", task_id, content, attachment["file_url"]))


def _pdf(tmp_path) -> Path:
    path = tmp_path / "bargain_scan_2026-11-24.pdf"
    path.write_bytes(b"%PDF-1.4 made up")
    return path


def test_the_description_is_one_sentence_and_the_counts_and_nothing_else():
    body = deliver.task_description(headline="X fell 12%.", counts="New: 1 · Left: 0",
                                    problem="Stopped early:\n the stop was reached.")
    assert body.split("\n\n") == ["Stopped early: the stop was reached.", "**X fell 12%.**", "New: 1 · Left: 0"]


def test_the_pdf_is_attached_to_the_new_task(tmp_path):
    client, files = FakeTodoist(), FakeFiles()
    said = deliver.deliver(day=TODAY, project="Finances", title=deliver.task_title(TODAY), description="d",
                           pdf=_pdf(tmp_path), client=client, files=files)
    assert said == "Todoist: task created in 'Finances', PDF attached"
    assert files.calls == [("upload", "bargain_scan_2026-11-24.pdf"),
                           ("comment", "t9", deliver.PDF_COMMENT, "https://files.example/x.pdf")]


def test_a_rerun_replaces_the_pdf_instead_of_adding_a_second(tmp_path):
    client = FakeTodoist(tasks=[{"id": "t1", "content": "Weekly bargain scan – 2026-11-24"}])
    files = FakeFiles(existing=[{"id": "c1", "content": deliver.PDF_COMMENT},
                                {"id": "c2", "content": "my own note"}])
    said = deliver.deliver(day=TODAY, project="Finances", title=deliver.task_title(TODAY), description="d",
                           pdf=_pdf(tmp_path), client=client, files=files)
    assert said.endswith("task updated in 'Finances', PDF attached")
    assert files.calls[0] == ("delete", "c1") and ("delete", "c2") not in files.calls
    assert files.calls[-1][1] == "t1"


def test_a_pdf_that_cannot_be_attached_is_said_in_the_task(tmp_path):
    client, path = FakeTodoist(), _pdf(tmp_path)
    said = deliver.deliver(day=TODAY, project="Finances", title=deliver.task_title(TODAY), description="d",
                           pdf=path, client=client, files=FakeFiles(refuse=True))
    assert "PDF NOT attached" in said and "HTTP 403" in said
    assert client.calls[-1][0] == "tasks/t9"
    assert "The PDF could not be attached" in client.calls[-1][1]["description"]
    assert str(path) in client.calls[-1][1]["description"]


def test_a_pdf_above_the_free_plans_limit_is_not_uploaded(tmp_path, monkeypatch):
    monkeypatch.setattr(deliver, "MAX_ATTACHMENT_BYTES", 4)
    files = FakeFiles()
    said = deliver.deliver(day=TODAY, project="Finances", title="t", description="d", pdf=_pdf(tmp_path),
                           client=FakeTodoist(), files=files)
    assert "above Todoist's 5 MB limit" in said and files.calls == []


def test_the_sample_report_is_a_small_pdf_with_a_flagged_holding(tmp_path):
    pytest.importorskip("reportlab")
    from aristos_council.bargain_scan import pdf
    cfg = load_config()
    result, changes, held = sample.build(cfg, TODAY)
    assert [f["holding"]["long_name"] for f in held.flagged] == ["Example Machines SE (made up)"]
    path = pdf.write_pdf(tmp_path / "r.pdf", day=TODAY, headline=report.headline(changes, held.flagged),
                         counts=report.counts_line(changes, 1), changes=changes, result=result, cfg=cfg,
                         holdings=held)
    assert path.read_bytes().startswith(b"%PDF") and path.stat().st_size < deliver.MAX_ATTACHMENT_BYTES
    without = pdf.write_pdf(tmp_path / "n.pdf", day=TODAY, headline="h", counts="c", changes=changes,
                            result=result, cfg=cfg, holdings=None, holdings_error="No holdings file yet.",
                            problem="Stopped early: the stop was reached.")
    assert without.read_bytes().startswith(b"%PDF")


def test_holdings_never_come_from_a_broker_connection():
    """Files only: the module opens no socket to a broker and imports no trading client."""
    package = Path(__file__).resolve().parents[1] / "src" / "aristos_council" / "bargain_scan"
    for module in package.glob("*.py"):
        text = module.read_text(encoding="utf-8")
        assert "ib_async" not in text and "gap_ledger" not in text and "paper_trade" not in text, module.name
