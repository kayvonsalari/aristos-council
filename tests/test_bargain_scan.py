"""BARGAIN-SCAN-1 - the weekly bargain scan, on made-up data. No network, no keys, no clock.

What is pinned here is what the owner was promised: the thresholds of the one-off runs, the hard
stop per run with leftovers carried over largest-fall-first, the monthly unit cap that resets on
the 1st, the exclusion, the flags, a report that is about CHANGE (and never reports a data gap as
a departure), the Todoist wording, and that the optional prose step cannot run on a paid key.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from aristos_council.bargain_scan import deliver, report, rules, why
from aristos_council.bargain_scan.config import Config, Thresholds, Units, load_config
from aristos_council.bargain_scan.fetch import EodhdRefused
from aristos_council.bargain_scan.pipeline import Store, run_scan
from aristos_council.bargain_scan.units import UnitLedger

TODAY = date(2026, 11, 24)
NOW = pd.Timestamp(TODAY)
T = Thresholds()
DAYS = pd.bdate_range(end=NOW, periods=260)


def _series(high: float, last: float, *, week_ago: float | None = None) -> pd.Series:
    values = [high] * 130 + [last] * 130
    if week_ago is not None:
        values[-10:-5] = [week_ago] * 5
        values[-12:-10] = [week_ago] * 2
    return pd.Series(values, index=DAYS, dtype=float)


# --------------------------------------------------------------------------- #
# the tests themselves
# --------------------------------------------------------------------------- #
def test_fall_is_measured_from_the_highest_close_of_the_year():
    stats = rules.price_stats(_series(100, 60), pd.Series(1000.0, index=DAYS), NOW,
                              fx_to_eur=0.9, price_divisor=1.0, t=T)
    assert stats["pct_below_high"] == pytest.approx(40.0)
    assert stats["median_traded_eur"] == pytest.approx(60 * 1000 * 0.9)
    assert stats["price_note"] == ""


def test_pence_quotes_are_divided_by_100_for_the_trading_test():
    stats = rules.price_stats(_series(1000, 600), pd.Series(1000.0, index=DAYS), NOW,
                              fx_to_eur=1.15, price_divisor=100.0, t=T)
    assert stats["median_traded_eur"] == pytest.approx(600 * 1000 / 100 * 1.15)


def test_short_or_stale_prices_are_not_evaluated_rather_than_failed():
    short = rules.price_stats(_series(100, 60).iloc[-100:], None, NOW, fx_to_eur=1, price_divisor=1, t=T)
    assert short["price_note"].startswith("short price history")
    stale = rules.price_stats(_series(100, 60), None, NOW + pd.Timedelta(days=20),
                              fx_to_eur=1, price_divisor=1, t=T)
    assert stale["price_note"] == "stale price"
    assert rules.price_stats(None, None, NOW, fx_to_eur=1, price_divisor=1, t=T)["price_note"] == "no price data"


def test_one_week_move():
    stats = rules.price_stats(_series(100, 54, week_ago=60), None, NOW, fx_to_eur=1, price_divisor=1, t=T)
    assert stats["week_change_pct"] == pytest.approx(-10.0)


def test_profit_in_each_of_three_years_is_three_valued():
    good = {"fy": ["2025-12-31", "2024-12-31", "2023-12-31"], "net_income": [3.0, 2.0, 1.0],
            "operating_income": [5.0], "net_debt": 8.0}
    assert rules.account_tests(good)["profit3"] is True
    assert rules.account_tests(good)["debt_ratio"] == pytest.approx(1.6)
    assert rules.account_tests({**good, "net_income": [3.0, -1.0, 1.0]})["profit3"] is False
    assert rules.account_tests({**good, "net_income": [3.0, 2.0]})["profit3"] is None
    assert rules.account_tests(None)["profit3"] is None
    assert rules.account_tests({"error": "rate limited"})["acct_note"] == "accounts not available"


def test_debt_ratio_edges():
    base = {"fy": ["2025-12-31"] * 3, "net_income": [1.0, 1.0, 1.0]}
    assert rules.account_tests({**base, "operating_income": [5.0], "net_debt": -3.0})["debt_ratio"] == 0.0
    assert rules.account_tests({**base, "operating_income": [-5.0], "net_debt": 3.0})["debt_ratio"] == float("inf")
    assert rules.account_tests({**base, "operating_income": [5.0], "total_debt": 12.0, "cash": 2.0})["debt_ratio"] == 2.0
    assert rules.account_tests({**base, "operating_income": [5.0]})["debt_ratio"] is None


def test_forecast_window_follows_the_age_of_the_fall():
    assert [rules.forecast_window(d) for d in (5, 18, 44, 45, 74, 75, 300)] == [7, 30, 30, 60, 60, 90, 90]


def _info(current=10.0, ago=10.0, **info):
    trail = {"current": current, "7daysAgo": ago, "30daysAgo": ago, "60daysAgo": ago, "90daysAgo": ago}
    base = {"currency": "USD", "financialCurrency": "USD", "country": "United States",
            "forwardPE": 6.0, "numberOfAnalystOpinions": 5, "targetMeanPrice": 90.0}
    return {"info": {**base, **info}, "eps_trend": {"+1y": trail}}


def test_forecast_cut_uses_yahoo_first_and_never_a_stored_eodhd_trend():
    out = rules.forecast_test(_info(current=9.0, ago=10.0), None, days_since_high=120, today=NOW)
    assert out["forecast_source"] == "Yahoo" and out["fc_change_pct"] == pytest.approx(-10.0)
    none = rules.forecast_test({"info": {}}, None, days_since_high=120, today=NOW)
    assert none["fc_change_pct"] is None and none["fc_note"] == "no analyst forecast available"
    fresh = {"Earnings::Trend": {"a": {"period": "+1y", "date": "2027-12-31", "epsTrendCurrent": 8,
                                       "epsTrend90daysAgo": 10}}}
    fallback = rules.forecast_test({"info": {}}, fresh, days_since_high=120, today=NOW)
    assert fallback["forecast_source"] == "EODHD" and fallback["fc_change_pct"] == pytest.approx(-20.0)


def test_coverage_distinguishes_no_analysts_from_a_failed_lookup():
    assert rules.coverage(_info()) == rules.COVERED
    assert rules.coverage({"info": {"currency": "USD"}, "eps_trend": None}) == rules.NO_COVER
    assert rules.coverage({"error": "boom"}) == rules.COVER_UNKNOWN
    assert rules.coverage(None) == rules.COVER_UNKNOWN


def _history(eps_by_year: dict) -> dict:
    return {"Earnings::Annual": {str(y): {"date": f"{y}-12-31", "epsActual": e}
                                 for y, e in eps_by_year.items()}}


def _monthly(price=100.0) -> pd.Series:
    return pd.Series(price, index=pd.date_range("2015-01-01", NOW, freq="MS"))


def _valuation(doc, **kw):
    args = dict(price=60.0, price_ccy="USD", accounts_ccy="USD", eps_next=10.0, yahoo_forward_pe=6.0,
                eodhd_doc=doc, fy_ends="2025-12-31|2024-12-31|2023-12-31", monthly=_monthly(),
                fx_series=lambda a, b: None, today=NOW, t=T)
    args.update(kw)
    return rules.valuation_test(**args)


def test_own_average_caps_at_80_and_ignores_losses_and_tiny_ratios():
    out = _valuation(_history({2025: 5, 2024: 5, 2023: 1, 2022: -2, 2021: 50, 2020: 4, 2019: 5}))
    # 20, 20, 100 -> capped 80, loss ignored, 2 -> below the floor, 25, 20
    assert out["pe_years"] == 5 and out["pe_capped_years"] == 1
    assert out["avg_pe"] == pytest.approx((20 + 20 + 80 + 25 + 20) / 5)
    assert out["fwd_pe"] == pytest.approx(6.0)


def test_own_average_needs_three_usable_years():
    out = _valuation(_history({2025: 5, 2024: 5}))
    assert out["pe_years"] == 2 and out["avg_pe"] is None
    assert _valuation(None)["pe_note"] == "no stored profit history"


def test_pence_quoted_price_against_pound_profit():
    out = _valuation(_history({y: 0.5 for y in range(2019, 2026)}), price=600.0, price_ccy="GBp",
                     accounts_ccy="GBP", eps_next=1.0, yahoo_forward_pe=6.0, monthly=_monthly(1000.0))
    assert out["fwd_pe"] == pytest.approx(6.0)
    assert out["avg_pe"] == pytest.approx(20.0)


# --------------------------------------------------------------------------- #
# the verdict: first failing test, and "could not check" is not "failed"
# --------------------------------------------------------------------------- #
CFG = Config(regions={"US": ["US"], "South Korea": ["KR"]},
             home_countries={"US": ["United States"], "South Korea": ["South Korea"]},
             exclusions={"033500.KQ": "excluded by the owner"},
             chip_names=("asml", "nvidia"), chip_ai_extra={"VACN.SW": "chip supply chain"})
GOOD = dict(price_note="", median_traded_eur=1e6, pct_below_high=40.0, profit3=True, is_financial=False,
            debt_ratio=1.0, coverage=rules.COVERED, home_country="United States", fc_change_pct=0.0,
            fwd_pe=6.0, avg_pe=20.0, pe_years=6)


@pytest.mark.parametrize("change, status, step", [
    ({}, rules.PASS, "all"),
    ({"median_traded_eur": 249_999.0}, rules.FAIL, "trading"),
    ({"pct_below_high": 24.9}, rules.FAIL, "fall"),
    ({"pct_below_high": 25.0}, rules.PASS, "all"),
    ({"profit3": False}, rules.FAIL, "profit"),
    ({"profit3": None}, rules.NOT_EVALUATED, "profit"),
    ({"is_financial": True}, rules.FAIL, "debt"),
    ({"debt_ratio": 2.0}, rules.PASS, "all"),
    ({"debt_ratio": 2.01}, rules.FAIL, "debt"),
    ({"debt_ratio": None}, rules.NOT_EVALUATED, "debt"),
    ({"coverage": rules.NO_COVER}, rules.FAIL, "analysts"),
    ({"coverage": rules.COVER_UNKNOWN}, rules.NOT_EVALUATED, "analysts"),
    ({"home_country": "China"}, rules.FAIL, "home"),
    ({"fc_change_pct": -5.0}, rules.PASS, "all"),
    ({"fc_change_pct": -5.1}, rules.FAIL, "forecast"),
    ({"fc_change_pct": None}, rules.NOT_EVALUATED, "forecast"),
    ({"fwd_pe": 20.0}, rules.FAIL, "valuation"),
    ({"avg_pe": None}, rules.NOT_EVALUATED, "history"),
    ({"pe_years": 4}, rules.NOT_EVALUATED, "history"),
    ({"price_note": "stale price"}, rules.NOT_EVALUATED, "price"),
])
def test_verdict(change, status, step):
    got = rules.verdict({**GOOD, **change}, CFG)
    assert (got.status, got.step) == (status, step)


# --------------------------------------------------------------------------- #
# the unit budget
# --------------------------------------------------------------------------- #
def test_ledger_stops_at_the_run_stop_and_the_monthly_cap(tmp_path):
    ledger = UnitLedger(tmp_path / "u.json", monthly_cap=40, run_stop=20, today=TODAY)
    ledger.spend(10, "a"); ledger.spend(10, "b")
    assert ledger.refusal(10).reason == "run stop"
    with pytest.raises(RuntimeError):
        ledger.spend(10, "c")
    again = UnitLedger(tmp_path / "u.json", monthly_cap=40, run_stop=500, today=TODAY)
    assert again.month_units == 20
    again.spend(10, "c"); again.spend(10, "d")
    assert again.refusal(10).reason == "monthly cap"


def test_ledger_resets_on_the_first_of_the_month_and_keeps_the_old_month(tmp_path):
    UnitLedger(tmp_path / "u.json", monthly_cap=40, run_stop=500, today=date(2026, 11, 30)).spend(40, "x")
    december = UnitLedger(tmp_path / "u.json", monthly_cap=40, run_stop=500, today=date(2026, 12, 1))
    assert december.month_units == 0 and december.refusal(10) is None
    december.spend(10, "y")
    november = UnitLedger(tmp_path / "u.json", monthly_cap=40, run_stop=500, today=date(2026, 11, 30))
    assert november.month_units == 40


def test_the_tracked_rule_file_holds_what_the_owner_set():
    cfg = load_config()
    assert cfg.units.per_run_stop == 500 and cfg.units.monthly_cap == 20_000
    assert cfg.thresholds.min_median_traded_eur == 250_000 and cfg.thresholds.min_fall_pct == 25
    assert "033500.KQ" in cfg.exclusions                      # Dongsung FineTec
    assert cfg.chip_ai_extra["VACN.SW"]                       # VAT Group, flagged by hand
    assert set(cfg.regions) == {"US", "UK", "Europe ex UK", "South Korea", "South America"}
    assert cfg.todoist_project == "Finances"


# --------------------------------------------------------------------------- #
# the whole scan on a made-up market
# --------------------------------------------------------------------------- #
class FakeSources:
    """Six US companies and one excluded Korean one. All would pass except where a name says."""

    def __init__(self, falls: dict, *, refuse_after: int | None = None) -> None:
        self.falls = falls                  # ticker -> last price (high is 100)
        self.eodhd_calls: list[str] = []
        self.refuse_after = refuse_after
        self.no_accounts: set[str] = set()

    def universe(self):
        return pd.DataFrame([dict(ticker=t, yahoo_ticker=t.split(".")[0], name=n, market="NYSE",
                                  country="KR" if t.endswith(".KQ") else "US", currency="USD",
                                  sector="Technology", industry="Semiconductors" if "CHIP" in t else "Software",
                                  gics_industry="", market_cap_usd=5e9)
                             for t, n in (("AAA.US", "Alpha Inc"), ("BBB.US", "Beta Inc"), ("CCC.US", "Gamma Inc"),
                                          ("CHIP.US", "Chipco"), ("FLAT.US", "Flat Inc"), ("THIN.US", "Thin Inc"),
                                          ("033500.KQ", "Dongsung FineTec"))])

    def daily(self, tickers):
        closes = pd.DataFrame({t: _series(100, self.falls.get(t, 60)) for t in tickers})
        volumes = pd.DataFrame({t: pd.Series(10.0 if t == "THIN" else 1e5, index=DAYS) for t in tickers})
        return closes, volumes

    def fx_to_eur(self, currencies):
        return {"USD": 0.9, "GBP": 1.15, "EUR": 1.0}

    def quote_currency(self, ticker):
        return None

    def accounts(self, ticker):
        if ticker in self.no_accounts:
            return None
        return {"fy": ["2025-12-31", "2024-12-31", "2023-12-31"], "net_income": [3.0, 2.0, 1.0],
                "operating_income": [5.0], "net_debt": 0.0}

    def info(self, ticker):
        return _info()

    def monthly(self, tickers):
        return pd.DataFrame({t: _monthly() for t in tickers})

    def fx_monthly(self, a, b):
        return None

    def eodhd(self, symbol):
        if self.refuse_after is not None and len(self.eodhd_calls) >= self.refuse_after:
            raise EodhdRefused("EODHD refused the request (HTTP 402)")
        self.eodhd_calls.append(symbol)
        return _history({y: 5 for y in range(2018, 2026)})


FALLS = {"AAA": 60.0, "BBB": 50.0, "CCC": 70.0, "CHIP": 65.0, "FLAT": 95.0, "THIN": 40.0, "033500": 30.0}


def _scan(tmp_path, sources, *, run_stop=500, use_eodhd=True, cfg=CFG):
    store = Store(tmp_path)
    ledger = UnitLedger(tmp_path / "units.json", monthly_cap=20_000, run_stop=run_stop, today=TODAY)
    return run_scan(cfg, sources, store, ledger, today=TODAY, use_eodhd=use_eodhd, log=lambda _: None), store


def test_scan_lists_the_passers_and_never_the_excluded_company(tmp_path):
    result, _ = _scan(tmp_path, FakeSources(FALLS))
    assert set(result.passing) == {"AAA.US", "BBB.US", "CCC.US", "CHIP.US"}
    assert "033500.KQ" not in result.rows                    # excluded before anything is fetched
    assert result.rows["FLAT.US"]["step"] == "fall" and result.rows["THIN.US"]["step"] == "trading"
    assert result.rows["CHIP.US"]["chip_ai"] == "chip-related"   # kept in, flagged
    assert result.passing[0] == "BBB.US"                     # cheapest against its own average first
    assert result.units_run == 40 and result.lookups == 4


def test_stop_carries_leftovers_over_largest_falls_first(tmp_path):
    sources = FakeSources(FALLS)
    result, store = _scan(tmp_path, sources, run_stop=20)
    assert sources.eodhd_calls == ["BBB.US", "AAA.US"]       # 50% and 40% below, before 35% and 30%
    assert result.waiting == ["CHIP.US", "CCC.US"] and "stop" in result.stop
    assert result.units_run == 20
    assert result.rows["CCC.US"]["status"] == rules.NOT_EVALUATED
    # next run: the stored histories are reused, only the two leftovers are asked for
    later = FakeSources(FALLS)
    again, _ = _scan(tmp_path, later, run_stop=500)
    assert later.eodhd_calls == ["CHIP.US", "CCC.US"] and again.waiting == []
    assert len(again.passing) == 4


def test_dry_run_spends_nothing(tmp_path):
    sources = FakeSources(FALLS)
    result, _ = _scan(tmp_path, sources, use_eodhd=False)
    assert sources.eodhd_calls == [] and result.units_run == 0
    assert len(result.waiting) == 4 and not result.stop


def test_an_eodhd_refusal_stops_the_asking_and_is_reported(tmp_path):
    sources = FakeSources(FALLS, refuse_after=1)
    result, _ = _scan(tmp_path, sources)
    assert len(sources.eodhd_calls) == 1 and "refused" in result.stop
    assert len(result.waiting) == 3


def test_owned_companies_are_marked_from_the_local_file(tmp_path):
    (tmp_path / "owned.txt").write_text("# private\nalpha inc\n", encoding="utf-8")
    result, _ = _scan(tmp_path, FakeSources(FALLS))
    assert result.rows["AAA.US"]["owned"] is True and result.rows["BBB.US"]["owned"] is False


# --------------------------------------------------------------------------- #
# the report is about change
# --------------------------------------------------------------------------- #
def _previous(*tickers, **extra):
    return {"as_of": "2026-11-17", "companies": {t: {"ticker": t, "name": t, "since": "2026-11-10",
                                                     "pct_below_high": 40.0, **extra} for t in tickers}}


def test_new_left_and_fell(tmp_path):
    sources = FakeSources({**FALLS, "CCC": 95.0})            # Gamma recovered
    result, _ = _scan(tmp_path, sources)
    result.rows["AAA.US"]["week_change_pct"] = -12.0
    changes = report.compare(result, _previous("AAA.US", "CCC.US"), CFG)
    assert [r["ticker"] for r in changes.new] == ["BBB.US", "CHIP.US"]
    assert [(old["ticker"], reason[:9]) for old, reason in changes.left] == [("CCC.US", "recovered")]
    assert [r["ticker"] for r in changes.fell] == ["AAA.US"]
    assert changes.companies["AAA.US"]["since"] == "2026-11-10"
    assert report.counts_line(changes) == "New: 2 · Left: 1 · Fell 10% or more this week: 1"
    text = report.render(result, changes, CFG)
    assert text.splitlines()[2].startswith("**Alpha Inc fell 12% this week")
    assert "Chipco (chip or AI-related)" in text


def test_a_company_that_could_not_be_checked_is_kept_not_reported_as_gone(tmp_path):
    sources = FakeSources(FALLS)
    sources.no_accounts.add("AAA")                           # Yahoo gave no accounts this week
    result, _ = _scan(tmp_path, sources)
    changes = report.compare(result, _previous("AAA.US"), CFG)
    assert changes.left == [] and "AAA.US" in changes.companies
    assert changes.companies["AAA.US"]["unchecked_weeks"] == 1
    fourth = report.compare(result, _previous("AAA.US", unchecked_weeks=3), CFG)
    assert [old["ticker"] for old, _ in fourth.left] == ["AAA.US"]


def test_first_scan_and_quiet_week_headlines(tmp_path):
    result, _ = _scan(tmp_path, FakeSources(FALLS))
    first = report.compare(result, None, CFG)
    assert first.first_run and len(first.new) == 4
    assert "is new on the list, the strongest of 4 new names" in report.headline(first)
    quiet = report.compare(result, _previous("AAA.US", "BBB.US", "CCC.US", "CHIP.US"), CFG)
    assert report.headline(quiet) == "Nothing changed on the list this week."


def test_a_rerun_on_the_same_day_compares_with_the_same_earlier_list(tmp_path):
    store = Store(tmp_path)
    store.save_list(date(2026, 11, 17), {"A": {}}, {})
    store.save_list(TODAY, {"A": {}, "B": {}}, {})
    assert store.previous_list(TODAY)["as_of"] == "2026-11-17"


# --------------------------------------------------------------------------- #
# Todoist
# --------------------------------------------------------------------------- #
class FakeTodoist:
    def __init__(self, tasks=()):
        self.tasks, self.calls = list(tasks), []

    def find_project(self, name):
        return "p1" if name == "Finances" else None

    def _tasks(self, project_id):
        return iter(self.tasks)

    def _call(self, path, *, payload=None, params=None, request_id=""):
        self.calls.append((path, payload))
        return {"id": "t9"}


def test_title_and_description_wording():
    assert deliver.task_title(TODAY) == "Weekly bargain scan – 2026-11-24"
    assert deliver.task_title(TODAY, state="STOPPED").startswith("STOPPED – Weekly bargain scan")
    assert deliver.task_title(TODAY, state="FAILED").startswith("FAILED")
    body = deliver.task_description(headline="X fell 12%.", counts="New: 1 · Left: 0 · Fell 10% or more this week: 1",
                                    report_path=r"C:\r.md", problem="Stopped early: the stop was reached.")
    assert body.split("\n\n") == ["Stopped early: the stop was reached.", "**X fell 12%.**",
                                  "New: 1 · Left: 0 · Fell 10% or more this week: 1", r"Report: C:\r.md"]


def test_task_is_created_in_finances_due_that_day_and_updated_on_a_rerun():
    client = FakeTodoist()
    said = deliver.deliver(day=TODAY, project="Finances", title=deliver.task_title(TODAY),
                           description="d", client=client)
    path, payload = client.calls[0]
    assert said == "Todoist: task created in 'Finances'" and path == "tasks"
    assert payload["project_id"] == "p1" and payload["due_date"] == "2026-11-24"
    again = FakeTodoist(tasks=[{"id": "t1", "content": "Weekly bargain scan – 2026-11-24"}])
    deliver.deliver(day=TODAY, project="Finances", title=deliver.task_title(TODAY, state="FAILED"),
                    description="d", client=again)
    assert again.calls[0][0] == "tasks/t1" and again.calls[0][1]["content"].startswith("FAILED")


def test_a_missing_project_or_token_is_said_not_raised(monkeypatch, tmp_path):
    assert "no project called 'Nope'" in deliver.deliver(day=TODAY, project="Nope", title="t",
                                                          description="d", client=FakeTodoist())
    monkeypatch.setenv(deliver.TOKEN_FILE_ENV, str(tmp_path / "absent.txt"))
    monkeypatch.delenv("TODOIST_API_TOKEN", raising=False)
    assert "no token found" in deliver.deliver(day=TODAY, project="Finances", title="t", description="d")


def test_the_token_is_read_from_a_file_outside_the_repo(monkeypatch, tmp_path):
    (tmp_path / "token.txt").write_text(" abc123 \n", encoding="utf-8")
    monkeypatch.setenv(deliver.TOKEN_FILE_ENV, str(tmp_path / "token.txt"))
    assert deliver.read_token() == "abc123"
    monkeypatch.delenv(deliver.TOKEN_FILE_ENV)
    from aristos_council.bargain_scan.config import REPO_ROOT
    assert REPO_ROOT not in deliver.token_file().parents


# --------------------------------------------------------------------------- #
# the prose step can never run on a paid key
# --------------------------------------------------------------------------- #
TARGET = [dict(key="AAA.US", name="Alpha Inc", ticker="AAA.US", country="United States",
               below_high=40.0, week_change=-12.0)]


@pytest.mark.parametrize("variable", why.BLOCKING_ENV)
def test_reasons_are_refused_when_a_paid_key_is_present(monkeypatch, tmp_path, variable):
    monkeypatch.setenv(variable, "x")
    monkeypatch.setattr(why, "_run", lambda *a, **k: pytest.fail("Claude Code must not be started"))
    lines, note = why.write_lines(TARGET, model="sonnet", timeout=5, work_dir=tmp_path)
    assert lines == {} and "left out" in note and variable in note


def test_reasons_are_refused_when_claude_code_reports_a_key_login(monkeypatch, tmp_path):
    for variable in why.BLOCKING_ENV:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(why, "_claude_exe", lambda: "claude")

    class Done:
        stdout = '{"type":"system","subtype":"init","apiKeySource":"ANTHROPIC_API_KEY"}\n'

    monkeypatch.setattr(why.subprocess, "run", lambda *a, **k: Done())
    lines, note = why.write_lines(TARGET, model="sonnet", timeout=5, work_dir=tmp_path)
    assert lines == {} and "key-based login" in note


def test_reasons_under_the_subscription_login(monkeypatch, tmp_path):
    for variable in why.BLOCKING_ENV:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(why, "_claude_exe", lambda: "claude")
    seen = {}

    class Done:
        stdout = ('{"type":"system","subtype":"init","apiKeySource":"none"}\n'
                  '{"type":"result","is_error":false,"result":"{\\"line\\": \\"Profit warning in June.\\", '
                  '\\"url\\": \\"https://example.com/a\\"}"}\n')

    def fake_run(command, **kwargs):
        seen["env"] = kwargs["env"]
        return Done()

    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(why.subprocess, "run", fake_run)
    lines, note = why.write_lines(TARGET, model="sonnet", timeout=5, work_dir=tmp_path)
    assert lines == {"AAA.US": {"line": "Profit warning in June.", "url": "https://example.com/a"}}
    assert note == "" and not set(why.STRIPPED_ENV) & set(seen["env"])


def test_a_reply_that_is_not_the_asked_for_json_is_dropped():
    assert why.parse_answer("I could not search.") is None
    assert why.parse_answer('{"line": "", "url": "x"}') is None
    assert why.parse_answer('{"line": "Fell on results.", "url": "javascript:x"}')["url"] == ""


# --------------------------------------------------------------------------- #
# the boundary
# --------------------------------------------------------------------------- #
def test_the_scan_is_a_separate_tool():
    """Nothing in Council Station imports it, and it never reads the Anthropic key or loads .env."""
    root = Path(__file__).resolve().parents[1]
    assert "bargain_scan" not in (root / "app.py").read_text(encoding="utf-8")
    package = root / "src" / "aristos_council" / "bargain_scan"
    for module in package.glob("*.py"):
        text = module.read_text(encoding="utf-8")
        assert "load_dotenv" not in text, module.name
        assert "import anthropic" not in text and "from anthropic" not in text, module.name
        if module.name != "why.py":
            assert "ANTHROPIC" not in text, module.name
