"""The scan's network edge: Yahoo (free) for prices, accounts, analyst cover and forecasts, and
EODHD (10 units a call) for a company's long profit history. Nothing here decides anything.

Everything is cached on disk so a killed run resumes: prices and the analyst bundle for the day,
accounts for about a month (annual accounts change once a year), an EODHD record until it is
400 days old. yfinance is imported lazily so the package imports without it.
"""
from __future__ import annotations

import json
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import pandas as pd

from .config import REPO_ROOT, Config

RATE_WORDS = ("too many", "429", "rate", "limit")
INFO_KEEP = ["currency", "financialCurrency", "forwardPE", "forwardEps", "trailingEps",
             "trailingPE", "country", "marketCap", "longName", "sector", "industry", "quoteType",
             "currentPrice", "numberOfAnalystOpinions", "targetMeanPrice", "recommendationKey"]
EODHD_FILTER = ("Earnings::Trend,Earnings::Annual,General::CurrencyCode,General::CountryISO,"
                "General::Name,AnalystRatings")
ADR_PATTERN = r"\bADR\b|American Deposit|Depositary|\bADS\b"
UNIVERSE_COLUMNS = ["ticker", "yahoo_ticker", "name", "market", "country", "currency", "sector",
                    "industry", "gics_industry", "market_cap_usd", "isin"]


class EodhdRefused(RuntimeError):
    """EODHD said no (quota or plan). Not billed; the run stops asking."""


def _safe(name: str) -> str:
    return name.replace("/", "_").replace("\\", "_").replace(":", "_")


def _rate_limited(error: BaseException | str) -> bool:
    return any(word in str(error).lower() for word in RATE_WORDS)


def eodhd_key() -> str:
    """The key, read from the repo's local ``.env`` without loading anything else from it."""
    env = REPO_ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.strip().startswith("EODHD_API_KEY"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


class RealSources:
    def __init__(self, root: Path, cfg: Config, today: date, *, log=print) -> None:
        self.root, self.cfg, self.today, self.log = root, cfg, today, log
        self.day_dir = root / "cache" / today.isoformat()
        self.accounts_dir = root / "accounts"
        self.meta_path = root / "quote_currency.json"
        for folder in (self.day_dir / "prices", self.day_dir / "info", self.accounts_dir):
            folder.mkdir(parents=True, exist_ok=True)
        self._meta = json.loads(self.meta_path.read_text()) if self.meta_path.exists() else {}
        self._fx_monthly: Optional[pd.DataFrame] = None
        self._universe: Optional[pd.DataFrame] = None
        self._purge_old_days()

    def _purge_old_days(self) -> None:
        for folder in (self.root / "cache").iterdir():
            try:
                age = (self.today - date.fromisoformat(folder.name)).days
            except ValueError:
                continue
            if age > 10:
                shutil.rmtree(folder, ignore_errors=True)

    # ---------------------------------------------------------------- universe
    def universe(self) -> pd.DataFrame:
        """One row per company from the market index, plus the local extra listings (markets
        the index does not hold: Mexico, Chile, Argentina)."""
        import os
        if self._universe is not None:           # the holdings check and the scan both ask
            return self._universe.copy()
        from .. import market_index as mi
        here = os.getcwd()
        os.chdir(REPO_ROOT)                      # the index location is repo-relative
        try:
            pool = mi.clean_pool()
        finally:
            os.chdir(here)
        frame = pd.DataFrame([{k: getattr(r, k) for k in mi.COLUMNS} for r in pool.rows])
        frame = frame[[c for c in UNIVERSE_COLUMNS if c in frame.columns]]
        extra = self.root / "extra_universe.csv"
        if extra.exists():
            more = pd.read_csv(extra)
            frame = pd.concat([frame, more[[c for c in UNIVERSE_COLUMNS if c in more.columns]]],
                              ignore_index=True)
        frame = frame[~frame["name"].fillna("").str.contains(ADR_PATTERN, case=False, regex=True)]
        frame = frame[frame.yahoo_ticker.fillna("") != ""]
        self._universe = frame.drop_duplicates("yahoo_ticker").reset_index(drop=True)
        return self._universe.copy()

    # ---------------------------------------------------------------- daily prices
    def _download(self, tickers, **kwargs):
        import yfinance as yf
        frame = yf.download(tickers, auto_adjust=False, progress=False, group_by="column", **kwargs)
        close, volume = frame["Close"], frame["Volume"]
        if isinstance(close, pd.Series):
            close, volume = close.to_frame(tickers[0]), volume.to_frame(tickers[0])
        return close, volume

    def daily(self, tickers: list[str], *, cache: str = "prices") -> tuple[pd.DataFrame, pd.DataFrame]:
        """A year of daily closes and volumes. Batches of 80, each cached for the day. ``cache``
        names the day-cache folder: a second, smaller request (the holdings check) must use its
        own, because a changed ticker list empties the folder it is given."""
        folder, batch = self.day_dir / cache, 80
        folder.mkdir(parents=True, exist_ok=True)
        manifest = folder / "tickers.json"
        if manifest.exists() and json.loads(manifest.read_text()) != tickers:
            shutil.rmtree(folder); folder.mkdir(parents=True)
        manifest.write_text(json.dumps(tickers))
        failures = 0
        for index, start in enumerate(range(0, len(tickers), batch)):
            close_file, vol_file = folder / f"close_{index:04d}.parquet", folder / f"vol_{index:04d}.parquet"
            if close_file.exists() and vol_file.exists():
                continue
            chunk, got = tickers[start:start + batch], None
            for attempt in range(2):
                try:
                    close, volume = self._download(chunk, period="1y", interval="1d", threads=True)
                    if len(chunk) > 10 and close.notna().any().mean() < 0.3:
                        raise RuntimeError("suspiciously empty batch (possible rate limit)")
                    got = (close, volume)
                    break
                except Exception as error:      # noqa: BLE001 - a batch failing must not end the run
                    self.log(f"  price batch {index} error: {str(error)[:100]}")
                    time.sleep(60 if _rate_limited(error) or "empty" in str(error) else 20)
            if got is None:
                failures += 1
                if failures >= 3:
                    raise RuntimeError("Yahoo refused three price batches in a row")
                continue
            failures = 0
            got[0].to_parquet(close_file); got[1].to_parquet(vol_file)
            if index % 20 == 0:
                self.log(f"  prices: batch {index} of {-(-len(tickers) // batch)}")
            time.sleep(2)
        closes, volumes = self._load(folder, "close"), self._load(folder, "vol")
        # one retry, in small unthreaded batches, for tickers that came back empty
        retry_marker = folder / "retried.json"
        if not retry_marker.exists():
            empty = [t for t in tickers if t not in closes.columns or closes[t].notna().sum() == 0]
            for k, start in enumerate(range(0, min(len(empty), 2000), 40)):
                chunk = empty[start:start + 40]
                try:
                    close, volume = self._download(chunk, period="1y", interval="1d", threads=False)
                    close.to_parquet(folder / f"close_9{k:03d}.parquet")
                    volume.to_parquet(folder / f"vol_9{k:03d}.parquet")
                except Exception as error:      # noqa: BLE001
                    self.log(f"  price retry error: {str(error)[:100]}")
                    time.sleep(30)
                time.sleep(3)
            retry_marker.write_text(json.dumps(len(empty)))
            closes, volumes = self._load(folder, "close"), self._load(folder, "vol")
        return closes, volumes

    @staticmethod
    def _load(folder: Path, prefix: str) -> pd.DataFrame:
        parts = [pd.read_parquet(f) for f in sorted(folder.glob(prefix + "_*.parquet"))]
        if not parts:
            return pd.DataFrame()
        frame = pd.concat(parts, axis=1).sort_index()
        frame.index = pd.to_datetime(frame.index).tz_localize(None)
        return frame.T.groupby(level=0).first().T

    # ---------------------------------------------------------------- currencies
    def fx_to_eur(self, currencies: list[str]) -> dict:
        import yfinance as yf
        cache = self.day_dir / "fx_eur.json"
        rates = json.loads(cache.read_text()) if cache.exists() else {"EUR": 1.0}
        for code in currencies:
            if code in rates or not code:
                continue
            for _ in range(2):
                try:
                    history = yf.Ticker(f"{code}EUR=X").history(period="5d")["Close"].dropna()
                    rates[code] = float(history.iloc[-1])
                    break
                except Exception:               # noqa: BLE001
                    time.sleep(20)
            time.sleep(0.5)
        cache.write_text(json.dumps(rates))
        return rates

    def quote_currency(self, ticker: str) -> Optional[str]:
        """London lines quote in pence, pounds or a foreign currency; Yahoo knows which."""
        if ticker not in self._meta:
            import yfinance as yf
            try:
                self._meta[ticker] = yf.Ticker(ticker).get_history_metadata().get("currency")
            except Exception as error:          # noqa: BLE001
                if _rate_limited(error):
                    time.sleep(60)
                return None
            if len(self._meta) % 50 == 0:
                self.flush()
            time.sleep(0.3)
        return self._meta[ticker]

    def flush(self) -> None:
        self.meta_path.write_text(json.dumps(self._meta))

    def fx_monthly(self, a: str, b: str) -> Optional[pd.Series]:
        """Monthly history of one unit of ``a`` in ``b`` (direct pair, else through USD)."""
        if a == b:
            return None
        cache = self.day_dir / "fx_monthly.parquet"
        if self._fx_monthly is None:
            self._fx_monthly = pd.read_parquet(cache) if cache.exists() else pd.DataFrame()
        column = f"{a}{b}=X"
        if column not in self._fx_monthly.columns:
            series = self._fx_pair(column)
            if len(series) < 12 and "USD" not in (a, b):
                first, second = self._fx_pair(f"{a}USD=X"), self._fx_pair(f"USD{b}=X")
                series = (first * second).dropna() if len(first) >= 12 and len(second) >= 12 else series
            elif len(series) < 12:
                inverse = self._fx_pair(f"{b}{a}=X")
                series = (1 / inverse) if len(inverse) >= 12 else series
            named = series.rename(column)
            self._fx_monthly = (self._fx_monthly.join(named, how="outer") if len(self._fx_monthly.columns)
                                else named.to_frame())
            self._fx_monthly.to_parquet(cache)
        return self._fx_monthly[column].dropna()

    def _fx_pair(self, column: str) -> pd.Series:
        import yfinance as yf
        try:
            series = yf.download(column, period="11y", interval="1mo", auto_adjust=False,
                                 progress=False)["Close"]
        except Exception:                       # noqa: BLE001
            return pd.Series(dtype=float)
        if isinstance(series, pd.DataFrame):
            series = series.iloc[:, 0] if series.shape[1] else pd.Series(dtype=float)
        series.index = pd.to_datetime(series.index).tz_localize(None)
        return series.dropna()

    # ---------------------------------------------------------------- accounts
    def _accounts_fresh(self, path: Path, ticker: str) -> bool:
        if not path.exists():
            return False
        age = (datetime.now() - datetime.fromtimestamp(path.stat().st_mtime)).days
        return age <= 28 + zlib.crc32(ticker.encode()) % 21      # staggered, 4 to 7 weeks

    def accounts(self, ticker: str) -> Optional[dict]:
        """Net profit and operating profit for the last years (newest first) and the latest net
        debt. None when Yahoo rate-limited twice: not evaluated this week, never a failure."""
        import yfinance as yf
        path = self.accounts_dir / (_safe(ticker) + ".json")
        if self._accounts_fresh(path, ticker):
            return json.loads(path.read_text())
        for attempt in range(2):
            out: dict = {"ticker": ticker}
            try:
                tk = yf.Ticker(ticker)
                income, balance = tk.income_stmt, tk.balance_sheet
                if income is None or income.empty:
                    out["error"] = "no income statement"
                else:
                    columns = sorted(income.columns, reverse=True)

                    def line(frame, names):
                        for name in names:
                            if frame is not None and name in frame.index:
                                return frame.loc[name]
                        return None

                    def values(series, cols):
                        return [None if series is None or pd.isna(series[c]) else float(series[c]) for c in cols]

                    out["fy"] = [str(c.date()) for c in columns]
                    out["net_income"] = values(line(income, ["Net Income", "Net Income Common Stockholders"]), columns)
                    out["operating_income"] = values(line(income, ["Operating Income", "EBIT"]), columns)
                    if balance is not None and not balance.empty:
                        latest = sorted(balance.columns, reverse=True)[0]
                        for key, names in (("net_debt", ["Net Debt"]), ("total_debt", ["Total Debt"]),
                                           ("cash", ["Cash Cash Equivalents And Short Term Investments",
                                                     "Cash And Cash Equivalents"])):
                            row = line(balance, names)
                            out[key] = None if row is None or pd.isna(row[latest]) else float(row[latest])
            except Exception as error:          # noqa: BLE001
                out["error"] = f"{type(error).__name__}: {error}"[:200]
                if _rate_limited(out["error"]):
                    time.sleep(60)
                    continue
            if out.get("error") and path.exists():
                return json.loads(path.read_text())      # keep the older good record
            path.write_text(json.dumps(out))
            time.sleep(0.4)
            return out
        return json.loads(path.read_text()) if path.exists() else None

    # ---------------------------------------------------------------- analysts
    def info(self, ticker: str) -> dict:
        import yfinance as yf
        path = self.day_dir / "info" / (_safe(ticker) + ".json")
        if path.exists():
            return json.loads(path.read_text())
        out: dict = {"ticker": ticker}
        for attempt in range(2):
            out, limited = {"ticker": ticker}, False
            try:
                tk = yf.Ticker(ticker)
                info = tk.info or {}
                out["info"] = {k: info.get(k) for k in INFO_KEEP}
                try:
                    trend = tk.eps_trend
                    out["eps_trend"] = None if trend is None else json.loads(trend.to_json(orient="index"))
                except Exception as error:      # noqa: BLE001
                    out["eps_trend_error"] = str(error)[:100]
                    limited = _rate_limited(error)
            except Exception as error:          # noqa: BLE001
                out["error"] = f"{type(error).__name__}: {error}"[:200]
                limited = _rate_limited(out["error"])
            if limited and attempt == 0:
                time.sleep(60)
                continue
            break
        path.write_text(json.dumps(out))
        time.sleep(0.4)
        return out

    def monthly(self, tickers: list[str]) -> pd.DataFrame:
        """Eleven years of month-end closes, for the price at each past year-end."""
        folder = self.day_dir / "monthly"
        folder.mkdir(exist_ok=True)
        have = self._load(folder, "m")
        missing = [t for t in tickers if t not in have.columns]
        for k, start in enumerate(range(0, len(missing), 60)):
            chunk = missing[start:start + 60]
            for attempt in range(2):
                try:
                    close, _ = self._download(chunk, period="11y", interval="1mo")
                    close.to_parquet(folder / f"m_{len(list(folder.glob('m_*.parquet'))):04d}.parquet")
                    break
                except Exception as error:      # noqa: BLE001
                    self.log(f"  monthly price error: {str(error)[:100]}")
                    time.sleep(60)
            time.sleep(2)
        return self._load(folder, "m")

    # ---------------------------------------------------------------- EODHD
    def eodhd(self, symbol: str) -> dict:
        """ONE attempt. The caller has already written the 10 units down."""
        key = eodhd_key()
        if not key:
            raise EodhdRefused("no EODHD key in the local .env")
        url = (f"https://eodhd.com/api/fundamentals/{urllib.parse.quote(symbol)}"
               f"?api_token={key}&fmt=json&filter={EODHD_FILTER}")
        try:
            with urllib.request.urlopen(url, timeout=40) as reply:
                document = json.loads(reply.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code in (402, 403):
                raise EodhdRefused(f"EODHD refused the request (HTTP {error.code})") from None
            if error.code == 429:
                time.sleep(30)
            document = {"_error": f"HTTP {error.code}"}
        except Exception as error:              # noqa: BLE001 - never let the key reach a log
            document = {"_error": type(error).__name__}
        time.sleep(0.25)
        return document if isinstance(document, dict) else {"_error": "unexpected reply"}
