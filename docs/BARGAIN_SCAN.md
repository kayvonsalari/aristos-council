# Weekly bargain scan

A separate tool that lives in this repository. Once a week it reruns one fixed screen over the
market index and reports only what **changed**: companies new to the list, companies that left
it, and companies on it that fell 10% or more in the week. It is not part of the council: no
strategy is loaded, no verdict is written, and nothing in Council Station imports it.

Code: `src/aristos_council/bargain_scan/`. Rule: `data/bargain_scan.yaml`. Local data (never
committed): `data/local/bargain_scan/`.

## The screen

The same tests as the one-off runs of 21 to 24 November 2026, in this order. A test that cannot
be computed is "not evaluated", never a failure.

| # | Test | Threshold |
|---|---|---|
| 0 | Trades enough | Median value traded over the last 60 trading days at least EUR 250,000 a day. There is no minimum company size. |
| 1 | Big fall | Last close at least 25% below the highest daily close of the past year (at least 150 days of prices, last price no older than 7 days). |
| 2 | Still profitable | Net profit above zero in each of the last three financial years. |
| 3 | Modest debt | Net debt at most 2.0 times the latest operating profit. Banks, insurers and other financial firms are set aside. |
| 4 | Forecast not being cut | Analysts' profit-per-share forecast for next year is down no more than 5% against 90, 60, 30 or 7 days ago (the window follows how long ago the high was). |
| 5 | Cheap against itself | Price over next year's expected profit is below the company's own average of price over actual profit at past year-ends (up to ten years; a year above 80 counts as 80, a year below 3 or with a loss is left out; at least 5 usable years). |

The list is ordered by how far test 5's ratio sits below the company's own average.

Markets: the US, the UK, Europe (Germany, France, Italy, Spain, Netherlands, Switzerland, Sweden,
Norway, Denmark, Finland), South Korea, Brazil, and Mexico, Chile and Argentina from a local
listing file. A company whose home country is outside these markets is dropped. Colombia, Peru
and Milan-listed companies cannot be judged on test 5 (EODHD has no data for them on this plan).

Chip and AI companies stay in and are flagged. Companies named under `exclusions` in the rule
file are never listed. Companies the owner holds are marked from the local
`data/local/bargain_scan/owned.txt` (one name or ticker per line; never committed).

## Where the data comes from, and what it costs

| Data | Source | Cost |
|---|---|---|
| Prices, trading volume, accounts, analyst cover, forecast changes | Yahoo (yfinance) | free |
| Ten years of profit per share, once per company, then stored | EODHD fundamentals | 10 units per company |

EODHD is asked only about a company that has passed tests 0 to 4 and has no stored history (or
one older than 400 days), largest falls first. Two limits apply, both in the rule file:

- **500 units per run.** When it is reached the scan stops asking, the remaining companies are
  carried to the next run and named in the report, and the Todoist title starts with `STOPPED`.
- **20,000 units a month**, the owner's own cap, which resets on the 1st. The count is kept in
  `data/local/bargain_scan/units_ledger.json`, written before each request.

EODHD's own limit (100,000 units a day; a refused request is not billed) is the backstop.
No language-model API is called. The optional "possible reason" lines are written by Claude Code
on the owner's machine under the subscription login: the step refuses to run if an Anthropic API
key is set, starts Claude Code with such variables removed, and requires Claude Code's own
statement that it is not using a key. If any of that fails the lines are left out and the report
says so.

## The report

`data/local/bargain_scan/reports/bargain_scan_<date>.md`, and one Todoist task in the project
**Finances**, due that day, titled `Weekly bargain scan – <date>`. The task holds the one bold
sentence, the three counts and the path of the report. The title starts with `STOPPED` when a
unit limit was reached and with `FAILED` when the scan did not finish, with the reason in one
line.

A company that could not be checked this week (Yahoo returned no accounts, a lookup is owed)
has **not** left the list: it is kept, named as unchecked, and dropped only after four such
scans in a row.

The Todoist token is read from outside the repository: `%USERPROFILE%\.aristos\todoist_token.txt`
(one line), or the `TODOIST_API_TOKEN` environment variable. The repository's `.env` is not used
for it.

## Running it

```
python -m aristos_council.bargain_scan run             # the weekly scan
python -m aristos_council.bargain_scan run --dry-run   # no EODHD units, no Todoist, no list saved
python -m aristos_council.bargain_scan status          # unit count, last list, token file
python -m aristos_council.bargain_scan fill --max-units N   # one-off: fetch missing histories only
```

## The schedule

`scripts\register_bargain_scan_task.ps1` registers two Windows tasks on the machine that should
do the scanning; run it once by hand (and again after moving the repository):

| Task | When | What |
|---|---|---|
| Weekly bargain scan | Mondays 07:00 | `scripts\run_bargain_scan.ps1`: the scan, with a 3.5-hour watchdog; output appended to `data\local\bargain_scan\run.log` |
| Weekly bargain scan backup | Mondays 12:00 | `robocopy` of `data\local\bargain_scan` (without the day caches) to `%USERPROFILE%\OneDrive\bargain_scan_backup` |

Both wake the machine and start as soon as possible after a missed start.

## Restoring on another machine

1. Clone the repository and install it (`pip install -e ".[yfinance]"`).
2. Put the EODHD key in the local `.env` and the Todoist token in
   `%USERPROFILE%\.aristos\todoist_token.txt`.
3. Build or copy the market index (`docs/MARKET_INDEX.md`).
4. Copy the backup folder back to `data\local\bargain_scan`. Without it the scan still works,
   but every company needs its EODHD lookup again (about 7,500 units, spread by the 500-unit
   stop over many weeks) and the first report lists every company as new.
5. Run `scripts\register_bargain_scan_task.ps1`.

## Known limits

- New listings appear only after the market index is refreshed (a separate job that spends units).
- Company sizes come from the index and can be weeks old.
- Yahoo's forecast trail is used for test 4; the one-off runs used EODHD's where they had it, so
  a few companies sit on the other side of the 5% line.
- A stored profit history is refreshed after 400 days, so the newest year can be missing from
  the average for part of a year.
