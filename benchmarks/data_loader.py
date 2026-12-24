"""Reproducible public market data loaders with local caching and SHA-256 verification.

Panels
------
1. **Ken French 49 Industry Portfolios Daily (1974–2025, survivorship-free)**
   Downloaded directly from the Kenneth R. French Data Library together with
   daily Fama-French 5 Factors and Momentum. Uses 1974 as a 1-year feature
   warmup buffer so Dev starts cleanly on 1975-01-01.
   * Dev: ``1975-01-01`` to ``2005-12-31``
   * Val: ``2006-01-01`` to ``2015-12-31``
   * Locked OOS: ``2016-01-01`` to ``2025-12-31``

2. **Liquid US Large-Cap Equities (2009–2025, ~150+ S&P 500 stocks, 11 GICS sectors)**
   Fetched reproducibly from the public Yahoo Finance v8 chart JSON endpoint
   (no API key required) with corporate-action adjusted returns and OHLCV,
   aligned with Ken French FF5 + Momentum daily factors. Uses 2009 as a 1-year
   warmup buffer so Dev starts cleanly on 2010-01-01.
   * Dev: ``2010-01-01`` to ``2018-12-31``
   * Val: ``2019-01-01`` to ``2021-12-31``
   * Locked OOS: ``2022-01-01`` to ``2025-12-31``
   * **Survivorship-bias disclosure**: selecting long-history contemporary
     S&P 500 constituents introduces upward survivorship bias in passive
     long-only returns (and mild selection bias in cross-sectional spreads).
     This is why the benchmark pairs US equities with the survivorship-free
     50-year Ken French 49-Industry panel.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import os
import time
import warnings
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import numpy as np
import requests

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CACHE_DIR = REPO_ROOT / "data"
PUBLISHED_SUMMARY = REPO_ROOT / "results" / "benchmark_summary.json"

KF_IND49_URL = "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/49_Industry_Portfolios_daily_CSV.zip"
KF_FF5_URL = "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/F-F_Research_Data_5_Factors_2x3_daily_CSV.zip"
KF_MOM_URL = (
    "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/F-F_Momentum_Factor_daily_CSV.zip"
)
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"

KF49_SPLITS: dict[str, tuple[str, str]] = {
    "warmup": ("1974-01-01", "1974-12-31"),
    "dev": ("1975-01-01", "2005-12-31"),
    "val": ("2006-01-01", "2015-12-31"),
    "dev_val": ("1975-01-01", "2015-12-31"),
    "oos": ("2016-01-01", "2025-12-31"),
    "all": ("1975-01-01", "2025-12-31"),
}

US_EQUITIES_SPLITS: dict[str, tuple[str, str]] = {
    "warmup": ("2009-01-01", "2009-12-31"),
    "dev": ("2010-01-01", "2018-12-31"),
    "val": ("2019-01-01", "2021-12-31"),
    "dev_val": ("2010-01-01", "2021-12-31"),
    "oos": ("2022-01-01", "2025-12-31"),
    "all": ("2010-01-01", "2025-12-31"),
}

# Deterministic liquid US large-cap universe spanning all 11 GICS sectors
# (long-history S&P 500 constituents trading continuously since <= 2009-01-02).
US_EQUITY_SECTOR_TICKERS: dict[str, list[str]] = {
    "Technology": [
        "AAPL",
        "MSFT",
        "NVDA",
        "ORCL",
        "CSCO",
        "ADBE",
        "CRM",
        "INTC",
        "AMD",
        "TXN",
        "QCOM",
        "IBM",
        "AMAT",
        "ADI",
        "LRCX",
        "KLAC",
        "INTU",
        "SNPS",
        "CDNS",
        "MU",
        "MCHP",
        "APH",
        "MSI",
        "ROP",
    ],
    "Financials": [
        "JPM",
        "BAC",
        "WFC",
        "C",
        "GS",
        "MS",
        "BLK",
        "SCHW",
        "AXP",
        "USB",
        "PNC",
        "TFC",
        "BK",
        "STT",
        "COF",
        "CB",
        "TRV",
        "PGR",
        "ALL",
        "MET",
        "PRU",
        "AFL",
        "MMC",
        "AON",
        "SPGI",
        "MCO",
        "CME",
        "ICE",
        "BRK-B",
    ],
    "HealthCare": [
        "JNJ",
        "UNH",
        "LLY",
        "PFE",
        "MRK",
        "ABT",
        "TMO",
        "DHR",
        "AMGN",
        "GILD",
        "BMY",
        "MDT",
        "SYK",
        "BDX",
        "CI",
        "ELV",
        "CVS",
        "HUM",
        "REGN",
        "VRTX",
        "ISRG",
        "BIIB",
    ],
    "Industrials": [
        "HON",
        "UNP",
        "UPS",
        "CAT",
        "DE",
        "GE",
        "RTX",
        "LMT",
        "NOC",
        "GD",
        "BA",
        "MMM",
        "ITW",
        "EMR",
        "ETN",
        "PH",
        "CSX",
        "NSC",
        "WM",
        "RSG",
        "FDX",
        "GWW",
    ],
    "ConsumerDiscretionary": [
        "AMZN",
        "HD",
        "LOW",
        "MCD",
        "SBUX",
        "NKE",
        "TJX",
        "ROST",
        "TGT",
        "MAR",
        "YUM",
        "ORLY",
        "AZO",
        "F",
        "LEN",
        "DHI",
        "EBAY",
        "BKNG",
    ],
    "ConsumerStaples": [
        "WMT",
        "COST",
        "PG",
        "KO",
        "PEP",
        "PM",
        "MO",
        "CL",
        "KMB",
        "GIS",
        "SYY",
        "ADM",
        "KR",
        "HSY",
        "MDLZ",
        "EL",
    ],
    "Energy": [
        "XOM",
        "CVX",
        "COP",
        "EOG",
        "SLB",
        "OXY",
        "HAL",
        "VLO",
        "DVN",
        "APA",
        "BKR",
        "OKE",
        "WMB",
    ],
    "Utilities": [
        "NEE",
        "DUK",
        "SO",
        "D",
        "AEP",
        "EXC",
        "SRE",
        "XEL",
        "ED",
        "EIX",
        "PEG",
        "WEC",
    ],
    "Materials": [
        "LIN",
        "APD",
        "SHW",
        "ECL",
        "NEM",
        "FCX",
        "NUE",
        "PPG",
        "VMC",
        "MLM",
        "IP",
    ],
    "CommunicationServices": [
        "GOOGL",
        "DIS",
        "CMCSA",
        "VZ",
        "T",
        "NFLX",
        "EA",
        "TTWO",
    ],
    "RealEstate": [
        "AMT",
        "PLD",
        "EQIX",
        "PSA",
        "SPG",
        "O",
        "WELL",
        "AVB",
        "EQR",
        "VTR",
    ],
}

US_EQUITY_TICKERS: list[str] = [
    ticker for tickers in US_EQUITY_SECTOR_TICKERS.values() for ticker in tickers
]
TICKER_TO_SECTOR: dict[str, str] = {
    ticker: sector for sector, tickers in US_EQUITY_SECTOR_TICKERS.items() for ticker in tickers
}


class DownloadError(RuntimeError):
    """A public source could not be reached, or answered with something unusable."""


@dataclass(frozen=True)
class MarketPanel:
    """Aligned daily market dataset ready for causal feature construction & backtesting."""

    name: str
    dates: np.ndarray  # shape (T,), dtype str 'YYYY-MM-DD'
    tickers: list[str]
    returns: np.ndarray  # shape (T, N), float64
    factors: dict[str, np.ndarray]  # aligned daily factors ('Mkt-RF','SMB','HML','RMW','CMA','Mom')
    rf: np.ndarray  # shape (T,), daily risk-free rate
    market_returns: np.ndarray  # shape (T,), equal-weight panel market return
    splits: dict[str, tuple[str, str]]
    high: Optional[np.ndarray] = None  # shape (T, N), split/div adjusted high
    low: Optional[np.ndarray] = None  # shape (T, N), split/div adjusted low
    close: Optional[np.ndarray] = None  # shape (T, N), raw close (for dollar volume)
    adj_close: Optional[np.ndarray] = None  # shape (T, N), total-return adjusted close
    volume: Optional[np.ndarray] = None  # shape (T, N), daily share volume
    sectors: Optional[list[str]] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def end_index_for_split(self, split: str) -> int:
        """Exclusive array end index for ``split`` (physically excludes later OOS rows)."""
        if split not in self.splits:
            raise ValueError(f"Unknown split {split!r}; valid: {list(self.splits)}")
        _, end_date = self.splits[split]
        # Keep rows up to end_date inclusive, PLUS 1 final sentinel row if needed?
        # No: strictly enforce zero leakage past end_date!
        return int(np.searchsorted(self.dates, end_date, side="right"))

    def date_mask(self, dates_subset: np.ndarray, split: str) -> np.ndarray:
        """Boolean mask over ``dates_subset`` selecting dates within ``split``."""
        if split not in self.splits:
            raise ValueError(f"Unknown split {split!r}; valid: {list(self.splits)}")
        start_date, end_date = self.splits[split]
        return (dates_subset >= start_date) & (dates_subset <= end_date)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _today_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def panel_content_sha256(panel: MarketPanel) -> str:
    """Hash the panel's values, independent of how the cache file was compressed."""
    h = hashlib.sha256()
    h.update("\n".join([*map(str, panel.dates), *panel.tickers]).encode())
    arrays = {"returns": panel.returns, "rf": panel.rf}
    arrays |= {f"fac_{k}": v for k, v in panel.factors.items()}
    for name in ("high", "low", "close", "adj_close", "volume"):
        if getattr(panel, name) is not None:
            arrays[name] = getattr(panel, name)
    for name in sorted(arrays):
        values = np.ascontiguousarray(arrays[name], dtype="<f8")
        h.update(f"{name}{values.shape}".encode())
        h.update(values.tobytes())
    return h.hexdigest()


def panel_data_record(panel: MarketPanel) -> dict[str, Any]:
    """Which download a result came from: sources revise history without notice."""
    return {
        "source": panel.metadata.get("source"),
        "retrieved_utc": panel.metadata.get("retrieved_utc"),
        "content_sha256": panel_content_sha256(panel),
    }


def describe_provenance(panel: MarketPanel, record: dict[str, Any]) -> str:
    """Say which data a run uses and whether it is the data behind the published results."""
    published = json.loads(PUBLISHED_SUMMARY.read_text())["results"]
    hashes = {entry["data"]["content_sha256"] for entry in published.values() if "data" in entry}
    lines = [
        f"{panel.name}: {len(panel.dates)} days x {len(panel.tickers)} assets, "
        f"retrieved {record['retrieved_utc']}, "
        + (
            "same data as the published results."
            if record["content_sha256"] in hashes
            else "not the data behind the published results, so numbers can differ."
        )
    ]
    dropped = panel.metadata.get("dropped_tickers") or {}
    if dropped:
        lines.append("  left out: " + ", ".join(f"{k} ({v})" for k, v in dropped.items()))
    return "\n".join(lines)


def _read_cache(cache_path: Path, meta_path: Path) -> Optional[tuple[dict[str, Any], dict]]:
    """Return ``(arrays, metadata)`` of a cached panel, or None when there is no cache."""
    if not (cache_path.exists() and meta_path.exists()):
        return None
    meta = json.loads(meta_path.read_text())
    if _sha256_file(cache_path) != meta.get("sha256"):
        raise ValueError(
            f"{cache_path} does not match the checksum recorded in {meta_path.name}. "
            "Delete it, or pass force_refresh=True, to download the panel again."
        )
    with np.load(cache_path, allow_pickle=False) as data:
        return dict(data), meta


def _write_arrays(path: Path, arrays: dict[str, np.ndarray]) -> None:
    """Write an ``.npz`` file in one step, so an interrupted run leaves no partial file."""
    partial = path.with_suffix(".partial.npz")
    np.savez_compressed(partial, **arrays)
    os.replace(partial, path)


def _http_get(
    url: str,
    *,
    headers: dict[str, str],
    params: Optional[dict[str, Any]] = None,
    timeout: int = 30,
    attempts: int = 5,
) -> Optional[Any]:
    """GET ``url``, retrying rate limits, server errors and dropped connections.

    Returns None when the source answers that it has no such data (HTTP 400 or 404).
    """
    problem = ""
    for attempt in range(attempts):
        if attempt > 0:
            time.sleep(1.5 * 2.0 ** (attempt - 1))
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=timeout)
        except OSError as exc:  # base class of requests.RequestException
            problem = str(exc)
            continue
        if resp.status_code == 200:
            return resp
        if resp.status_code in (400, 404):
            return None
        problem = f"HTTP {resp.status_code}"
        if resp.status_code != 429 and resp.status_code < 500:
            break
    raise DownloadError(f"Could not download {url}: {problem}")


def _download_table(url: str) -> tuple[np.ndarray, list[str], np.ndarray]:
    """Download a Ken French zip archive and parse its first daily table."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; premia-lab-benchmark/1.0)"}
    resp = _http_get(url, headers=headers)
    if resp is None:
        raise DownloadError(f"{url} does not exist")
    try:
        return _parse_ken_french_first_table(resp.content)
    except (zipfile.BadZipFile, ValueError) as exc:
        raise DownloadError(f"{url} did not return a daily table: {exc}") from exc


def _parse_ken_french_first_table(zip_bytes: bytes) -> tuple[np.ndarray, list[str], np.ndarray]:
    """Parse the first daily CSV table from a Ken French zip archive.

    Returns ``(dates_iso, column_names, values_decimal)``.
    Missing sentinels (``<= -99.0``) are converted to ``np.nan``.
    """
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        csv_name = zf.namelist()[0]
        raw_text = zf.read(csv_name).decode("latin1")

    lines = raw_text.splitlines()
    header_idx: Optional[int] = None
    for i, line in enumerate(lines):
        # Header precedes the first 8-digit YYYYMMDD data line
        if i + 1 < len(lines):
            nxt = lines[i + 1].strip()
            if len(nxt) >= 8 and nxt[:8].isdigit() and "," in nxt:
                header_idx = i
                break
    if header_idx is None:
        raise ValueError("Could not locate daily table header in Ken French CSV.")

    cols = [c.strip() for c in lines[header_idx].split(",")[1:] if c.strip()]
    n_cols = len(cols)
    dates_list: list[str] = []
    rows_list: list[list[float]] = []

    for line in lines[header_idx + 1 :]:
        s = line.strip()
        if not s:
            if rows_list:
                break  # End of first table (e.g. before Equal-Weighted table)
            continue
        parts = [p.strip() for p in s.split(",")]
        if len(parts[0]) != 8 or not parts[0].isdigit():
            if rows_list:
                break
            continue
        if len(parts) - 1 < n_cols:
            continue
        d_raw = parts[0]
        dates_list.append(f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}")
        vals = []
        for token in parts[1 : 1 + n_cols]:
            v = float(token)
            vals.append(np.nan if v <= -99.0 else v / 100.0)
        rows_list.append(vals)

    dates = np.asarray(dates_list, dtype="U10")
    values = np.asarray(rows_list, dtype=np.float64)
    return dates, cols, values


def load_ff_factors(
    cache_dir: Path = DEFAULT_CACHE_DIR,
    force_refresh: bool = False,
) -> tuple[np.ndarray, dict[str, np.ndarray], np.ndarray]:
    """Load daily Fama-French 5 Factors + Momentum (decimal daily returns)."""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / "ken_french_ff5_mom_daily.npz"

    if cache_path.exists() and not force_refresh:
        data = np.load(cache_path, allow_pickle=False)
        dates = data["dates"].astype("U10")
        factors = {
            k: data[k].astype(np.float64) for k in ("Mkt-RF", "SMB", "HML", "RMW", "CMA", "Mom")
        }
        rf = data["RF"].astype(np.float64)
        return dates, factors, rf

    ff5_dates, ff5_cols, ff5_vals = _download_table(KF_FF5_URL)
    mom_dates, _, mom_vals = _download_table(KF_MOM_URL)

    # Align by exact date intersection
    common, idx_ff, idx_mom = np.intersect1d(ff5_dates, mom_dates, return_indices=True)
    ff5_map = {col: ff5_vals[idx_ff, j] for j, col in enumerate(ff5_cols)}
    mom_arr = mom_vals[idx_mom, 0]

    # Filter strictly finite rows
    arrays = [
        ff5_map["Mkt-RF"],
        ff5_map["SMB"],
        ff5_map["HML"],
        ff5_map["RMW"],
        ff5_map["CMA"],
        ff5_map["RF"],
        mom_arr,
    ]
    valid = np.all(np.isfinite(np.column_stack(arrays)), axis=1)

    dates = common[valid]
    factors = {
        "Mkt-RF": ff5_map["Mkt-RF"][valid],
        "SMB": ff5_map["SMB"][valid],
        "HML": ff5_map["HML"][valid],
        "RMW": ff5_map["RMW"][valid],
        "CMA": ff5_map["CMA"][valid],
        "Mom": mom_arr[valid],
    }
    rf = ff5_map["RF"][valid]

    _write_arrays(cache_path, {"dates": dates, "RF": rf, **factors})
    return dates, factors, rf


def _load_factors_through(
    last_date: str, cache_dir: Path, force_refresh: bool
) -> tuple[np.ndarray, dict[str, np.ndarray], np.ndarray]:
    """Load the factors, downloading them again when the cached ones end before ``last_date``."""
    loaded = load_ff_factors(cache_dir=cache_dir, force_refresh=force_refresh)
    if loaded[0][-1] < last_date and not force_refresh:
        loaded = load_ff_factors(cache_dir=cache_dir, force_refresh=True)
    return loaded


def _warn_if_short(name: str, last_date: str, end_date: str) -> None:
    """Warn when a panel stops over ten days before the requested end (sources publish late)."""
    if dt.date.fromisoformat(end_date) - dt.date.fromisoformat(last_date) > dt.timedelta(days=10):
        warnings.warn(f"{name} ends on {last_date}, before the requested {end_date}", stacklevel=3)


def load_kf49_panel(
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    start_date: str = "1974-01-01",
    end_date: str = "2025-12-31",
    force_refresh: bool = False,
) -> MarketPanel:
    """Load survivorship-free Ken French 49 Industry Portfolios daily panel (1974–2025)."""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    stem = "kf49_daily_1974_2025"
    if (start_date, end_date) != ("1974-01-01", "2025-12-31"):
        stem = f"kf49_daily_{start_date}_{end_date}"
    cache_path, meta_path = cache_dir / f"{stem}.npz", cache_dir / f"{stem}.json"

    cached = None if force_refresh else _read_cache(cache_path, meta_path)
    if cached is not None:
        data, meta = cached
        dates = data["dates"].astype("U10")
        returns = data["returns"].astype(np.float64)
        factors = {
            k: data[f"fac_{k}"].astype(np.float64)
            for k in ("Mkt-RF", "SMB", "HML", "RMW", "CMA", "Mom")
        }
        rf = data["rf"].astype(np.float64)
        return MarketPanel(
            name="kf49_industries",
            dates=dates,
            tickers=list(meta["tickers"]),
            returns=returns,
            factors=factors,
            rf=rf,
            market_returns=returns.mean(axis=1),
            splits=dict(KF49_SPLITS),
            metadata=meta,
        )

    ind_dates, ind_cols, ind_vals = _download_table(KF_IND49_URL)

    # Restrict to date window & intersect with FF5+Mom dates
    in_range = (ind_dates >= start_date) & (ind_dates <= end_date)
    ind_dates = ind_dates[in_range]
    ind_vals = ind_vals[in_range]
    ff_dates, ff_factors, ff_rf = _load_factors_through(ind_dates[-1], cache_dir, force_refresh)

    common, idx_ind, idx_ff = np.intersect1d(ind_dates, ff_dates, return_indices=True)
    _warn_if_short("kf49_industries", str(common[-1]), end_date)
    rets = ind_vals[idx_ind]
    missing_per_col = np.isnan(rets).sum(axis=0)
    keep_cols = missing_per_col == 0
    dropped = [c for c, ok in zip(ind_cols, keep_cols) if not ok]
    kept_tickers = [c for c, ok in zip(ind_cols, keep_cols) if ok]
    rets = rets[:, keep_cols]

    aligned_factors = {k: v[idx_ff] for k, v in ff_factors.items()}
    aligned_rf = ff_rf[idx_ff]

    arrays = {"dates": common, "returns": rets, "rf": aligned_rf}
    _write_arrays(cache_path, arrays | {f"fac_{k}": v for k, v in aligned_factors.items()})
    meta = {
        "name": "kf49_industries",
        "source": KF_IND49_URL,
        "survivorship_bias": (
            "None — CRSP value-weighted industry portfolios include all delisted firms."
        ),
        "start_date": str(common[0]),
        "end_date": str(common[-1]),
        "n_days": int(len(common)),
        "n_assets": int(len(kept_tickers)),
        "tickers": kept_tickers,
        "dropped_industries": dropped,
        "missing_values_after_filter": int(np.isnan(rets).sum()),
        "retrieved_utc": _today_utc(),
        "sha256": _sha256_file(cache_path),
    }
    meta_path.write_text(json.dumps(meta, indent=2))

    return MarketPanel(
        name="kf49_industries",
        dates=common,
        tickers=kept_tickers,
        returns=rets,
        factors=aligned_factors,
        rf=aligned_rf,
        market_returns=rets.mean(axis=1),
        splits=dict(KF49_SPLITS),
        metadata=meta,
    )


def _fetch_yahoo_ohlcv(
    ticker: str, period1: int, period2: int
) -> Optional[dict[str, np.ndarray]]:
    """Fetch daily OHLCV + AdjClose from Yahoo Finance v8 chart JSON API.

    Returns None when Yahoo has no data for ``ticker``. Raises :class:`DownloadError` when it
    could not be reached or its answer could not be read.
    """
    url = YAHOO_CHART_URL.format(ticker=ticker)
    params = {"period1": period1, "period2": period2, "interval": "1d", "events": "div,splits"}
    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
    resp = _http_get(url, params=params, headers=headers, timeout=20)
    if resp is None:
        return None
    try:
        results = resp.json()["chart"]["result"]
        if not results or not results[0].get("timestamp"):
            return None
        # Yahoo daily bars are timestamped at market open (~13:30 or 14:30 UTC), so the UTC date
        # is the US trading date
        dates = np.array(
            [
                dt.datetime.fromtimestamp(t, tz=dt.timezone.utc).strftime("%Y-%m-%d")
                for t in results[0]["timestamp"]
            ],
            dtype="U10",
        )
        quote = results[0]["indicators"]["quote"][0]
        columns = {name: quote[name] for name in ("close", "high", "low", "volume")}
        columns["adj_close"] = results[0]["indicators"]["adjclose"][0]["adjclose"]
        bars = {
            name: np.array([np.nan if v is None else float(v) for v in values], dtype=np.float64)
            for name, values in columns.items()
        }
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise DownloadError(f"Could not read Yahoo's answer for {ticker}: {exc!r}") from exc
    if any(values.shape != dates.shape for values in bars.values()):
        raise DownloadError(f"Yahoo's answer for {ticker} has columns of different lengths")

    # Deduplicate dates if Yahoo includes a duplicate final bar
    dates, uniq_idx = np.unique(dates, return_index=True)
    return {"dates": dates} | {name: values[uniq_idx] for name, values in bars.items()}


def load_us_equities_panel(
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    start_date: str = "2008-12-26",
    end_date: str = "2025-12-31",
    min_coverage: float = 0.995,
    max_workers: int = 8,
    force_refresh: bool = False,
) -> MarketPanel:
    """Load liquid US large-cap equities daily OHLCV panel (2009–2025) with FF5+Mom factors."""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    stem = "us_equities_2009_2025"
    if (start_date, end_date, min_coverage) != ("2008-12-26", "2025-12-31", 0.995):
        stem = f"us_equities_{start_date}_{end_date}_{min_coverage:g}"
    cache_path, meta_path = cache_dir / f"{stem}.npz", cache_dir / f"{stem}.json"

    cached = None if force_refresh else _read_cache(cache_path, meta_path)
    if cached is not None:
        data, meta = cached
        dates = data["dates"].astype("U10")
        returns = data["returns"].astype(np.float64)
        factors = {
            k: data[f"fac_{k}"].astype(np.float64)
            for k in ("Mkt-RF", "SMB", "HML", "RMW", "CMA", "Mom")
        }
        rf = data["rf"].astype(np.float64)
        return MarketPanel(
            name="us_equities",
            dates=dates,
            tickers=list(meta["tickers"]),
            returns=returns,
            factors=factors,
            rf=rf,
            market_returns=returns.mean(axis=1),
            splits=dict(US_EQUITIES_SPLITS),
            high=data["high"].astype(np.float64),
            low=data["low"].astype(np.float64),
            close=data["close"].astype(np.float64),
            adj_close=data["adj_close"].astype(np.float64),
            volume=data["volume"].astype(np.float64),
            sectors=list(meta["sectors"]),
            metadata=meta,
        )

    p1 = int(
        dt.datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp()
    )
    p2 = int(
        (dt.datetime.strptime(end_date, "%Y-%m-%d") + dt.timedelta(days=2))
        .replace(tzinfo=dt.timezone.utc)
        .timestamp()
    )

    # Fetch SPY first for authoritative NYSE trading calendar
    spy = _fetch_yahoo_ohlcv("SPY", p1, p2)
    if spy is None:
        raise DownloadError("Yahoo Finance has no data for SPY, which sets the trading calendar.")

    # Intersect SPY dates with FF5+Mom dates and clip to [2008-12-26, end_date]
    cal_raw = spy["dates"]
    cal_raw = cal_raw[(cal_raw >= start_date) & (cal_raw <= end_date)]
    ff_dates, ff_factors, ff_rf = _load_factors_through(cal_raw[-1], cache_dir, force_refresh)
    cal_dates, _, idx_ff_cal = np.intersect1d(cal_raw, ff_dates, return_indices=True)
    _warn_if_short("us_equities", str(cal_dates[-1]), end_date)
    # Require the first row to be prior to 2009-01-01 so return on first 2009 trading day is exact
    T_cal = len(cal_dates)
    date_to_pos = {str(d): i for i, d in enumerate(cal_dates)}

    # Parallel polite download for all candidate tickers
    raw_by_ticker: dict[str, dict[str, np.ndarray]] = {}
    failed: list[str] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(_fetch_yahoo_ohlcv, tk, p1, p2): tk for tk in US_EQUITY_TICKERS}
        for fut in as_completed(futs):
            tk = futs[fut]
            try:
                res = fut.result()
            except DownloadError:
                failed.append(tk)
                continue
            if res is not None:
                raw_by_ticker[tk] = res
    if failed:
        raise DownloadError(
            f"{len(failed)} of {len(US_EQUITY_TICKERS)} tickers failed to download "
            f"({', '.join(sorted(failed))}). Nothing was cached, because a panel without them "
            "would silently change every result. Run again later."
        )

    kept_tickers: list[str] = []
    dropped_reasons: dict[str, str] = {}
    adj_cols: list[np.ndarray] = []
    close_cols: list[np.ndarray] = []
    high_cols: list[np.ndarray] = []
    low_cols: list[np.ndarray] = []
    vol_cols: list[np.ndarray] = []
    filled_cells = 0

    for tk in US_EQUITY_TICKERS:
        d = raw_by_ticker.get(tk)
        if d is None:
            dropped_reasons[tk] = "no_data"
            continue

        adj_a = np.full(T_cal, np.nan, dtype=np.float64)
        cls_a = np.full(T_cal, np.nan, dtype=np.float64)
        hi_a = np.full(T_cal, np.nan, dtype=np.float64)
        lo_a = np.full(T_cal, np.nan, dtype=np.float64)
        vol_a = np.full(T_cal, np.nan, dtype=np.float64)

        for j, d_str in enumerate(d["dates"]):
            pos = date_to_pos.get(str(d_str))
            if pos is not None:
                adj_a[pos] = d["adj_close"][j]
                cls_a[pos] = d["close"][j]
                hi_a[pos] = d["high"][j]
                lo_a[pos] = d["low"][j]
                vol_a[pos] = d["volume"][j]

        valid_adj = np.isfinite(adj_a) & (adj_a > 0.0) & np.isfinite(cls_a) & (cls_a > 0.0)
        coverage = float(valid_adj.mean())
        if coverage < min_coverage or not valid_adj[0]:
            dropped_reasons[tk] = f"insufficient_coverage({coverage:.4f})"
            continue

        # Forward-fill any isolated single-day missing bars (<0.5%)
        n_missing = int((~valid_adj).sum())
        filled_cells += n_missing
        for arr in (adj_a, cls_a, hi_a, lo_a, vol_a):
            bad = (~np.isfinite(arr)) | (arr <= 0.0)
            if bad[0]:
                first_ok = int(np.argmax(~bad))
                arr[:first_ok] = arr[first_ok]
                bad[:first_ok] = False
            for idx in np.flatnonzero(bad):
                arr[idx] = arr[idx - 1]

        # Sanity check: reject extreme corrupted data ticks (>150% single-day jump or <=-95%)
        day_r = adj_a[1:] / adj_a[:-1] - 1.0
        if (
            not np.isfinite(day_r).all()
            or float(np.max(day_r)) > 1.5
            or float(np.min(day_r)) < -0.95
        ):
            dropped_reasons[tk] = (
                f"extreme_return_glitch(min={day_r.min():.3f},max={day_r.max():.3f})"
            )
            continue

        # Adjust high/low by split+dividend factor so high/low/adj_close are on identical scale
        ratio = adj_a / cls_a
        hi_adj = np.maximum(hi_a * ratio, adj_a)
        lo_adj = np.minimum(lo_a * ratio, adj_a)
        lo_adj = np.maximum(lo_adj, 1e-8)

        kept_tickers.append(tk)
        adj_cols.append(adj_a)
        close_cols.append(cls_a)
        high_cols.append(hi_adj)
        low_cols.append(lo_adj)
        vol_cols.append(vol_a)

    if len(kept_tickers) < 50:
        raise RuntimeError(
            f"Only {len(kept_tickers)} US equity tickers passed quality filters; expected >= 50."
        )

    adj_mat = np.column_stack(adj_cols)
    close_mat = np.column_stack(close_cols)
    high_mat = np.column_stack(high_cols)
    low_mat = np.column_stack(low_cols)
    vol_mat = np.column_stack(vol_cols)

    # Compute close-to-close total returns and drop index 0 (2008 anchor) so panel starts in 2009
    rets_all = adj_mat[1:] / adj_mat[:-1] - 1.0
    dates_all = cal_dates[1:]
    keep_from_2009 = dates_all >= "2009-01-01"

    dates_final = dates_all[keep_from_2009]
    rets_final = rets_all[keep_from_2009]
    adj_final = adj_mat[1:][keep_from_2009]
    close_final = close_mat[1:][keep_from_2009]
    high_final = high_mat[1:][keep_from_2009]
    low_final = low_mat[1:][keep_from_2009]
    vol_final = vol_mat[1:][keep_from_2009]

    # Align FF5 + Mom factors to dates_final
    idx_ff_final = idx_ff_cal[1:][keep_from_2009]
    aligned_factors = {k: v[idx_ff_final] for k, v in ff_factors.items()}
    aligned_rf = ff_rf[idx_ff_final]
    sectors = [TICKER_TO_SECTOR[tk] for tk in kept_tickers]

    arrays = {
        "dates": dates_final,
        "returns": rets_final,
        "adj_close": adj_final,
        "close": close_final,
        "high": high_final,
        "low": low_final,
        "volume": vol_final,
        "rf": aligned_rf,
    }
    _write_arrays(cache_path, arrays | {f"fac_{k}": v for k, v in aligned_factors.items()})

    sector_counts: dict[str, int] = {}
    for s in sectors:
        sector_counts[s] = sector_counts.get(s, 0) + 1

    meta = {
        "name": "us_equities",
        "source": "Yahoo Finance v8 chart JSON API + Ken French FF5/Mom daily factors",
        "survivorship_bias": (
            "MODERATE — Universe consists of contemporary liquid S&P 500 constituents "
            "continuously listed since 2009-01-01. Always evaluate jointly with the "
            "survivorship-free Ken French 49 Industry panel."
        ),
        "start_date": str(dates_final[0]),
        "end_date": str(dates_final[-1]),
        "n_days": int(len(dates_final)),
        "n_assets": int(len(kept_tickers)),
        "candidate_tickers": len(US_EQUITY_TICKERS),
        "tickers": kept_tickers,
        "sectors": sectors,
        "sector_counts": sector_counts,
        "dropped_tickers": dropped_reasons,
        "isolated_cells_ffilled": int(filled_cells),
        "missing_values_after_filter": int(np.isnan(rets_final).sum()),
        "retrieved_utc": _today_utc(),
        "sha256": _sha256_file(cache_path),
    }
    meta_path.write_text(json.dumps(meta, indent=2))

    return MarketPanel(
        name="us_equities",
        dates=dates_final,
        tickers=kept_tickers,
        returns=rets_final,
        factors=aligned_factors,
        rf=aligned_rf,
        market_returns=rets_final.mean(axis=1),
        splits=dict(US_EQUITIES_SPLITS),
        high=high_final,
        low=low_final,
        close=close_final,
        adj_close=adj_final,
        volume=vol_final,
        sectors=sectors,
        metadata=meta,
    )


def compute_causal_adv(
    panel: MarketPanel,
    *,
    window: int = 21,
    floor_usd: float = 1e5,
) -> np.ndarray:
    """Strictly causal trailing daily dollar ADV (USD/day) from OHLCV ``close * volume``.

    Uses trailing ``window``-day median (expanding median for ``t < window - 1``)
    so value at row ``t`` depends ONLY on bars ``<= t`` and is robust to single-day
    index-rebalance volume spikes.
    """
    if panel.close is None or panel.volume is None:
        raise ValueError("compute_causal_adv requires close and volume on MarketPanel.")
    from numpy.lib.stride_tricks import sliding_window_view

    dv = np.maximum(panel.close * panel.volume, floor_usd)
    T, N = dv.shape
    out = np.empty((T, N), dtype=np.float64)
    for t in range(min(window - 1, T)):
        out[t] = np.median(dv[: t + 1], axis=0)
    if T >= window:
        win = sliding_window_view(dv, window, axis=0)  # (T - w + 1, N, w)
        out[window - 1 :] = np.median(win, axis=2)
    return np.maximum(out, floor_usd)


def compute_causal_vol(
    panel: MarketPanel,
    *,
    window: int = 21,
    floor_vol: float = 0.005,
    default_init_vol: float = 0.015,
) -> np.ndarray:
    """Strictly causal trailing ``window``-day realized daily return volatility."""
    from numpy.lib.stride_tricks import sliding_window_view

    r = panel.returns
    T, N = r.shape
    out = np.empty((T, N), dtype=np.float64)
    if T > 0:
        out[0] = default_init_vol
    for t in range(1, min(window - 1, T)):
        out[t] = np.std(r[: t + 1], axis=0, ddof=0)
    if T >= window:
        win = sliding_window_view(r, window, axis=0)
        out[window - 1 :] = np.std(win, axis=2, ddof=0)
    return np.maximum(out, floor_vol)
