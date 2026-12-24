"""Data loaders on fabricated sources: retries, incomplete downloads, caching, and causality."""
from __future__ import annotations

import datetime as dt
import importlib.util
import io
import json
import sys
import types
import zipfile
from pathlib import Path

import numpy as np
import pytest

N_DAYS = 60
FIRST_DAY = dt.date(2008, 12, 26)
DATES = [(FIRST_DAY + dt.timedelta(days=i)).isoformat() for i in range(N_DAYS)]
FF5 = ("Mkt-RF", "SMB", "HML", "RMW", "CMA", "RF")


def _zip_csv(columns: tuple[str, ...], n_days: int = N_DAYS) -> bytes:
    rng = np.random.default_rng(len(columns))
    lines = ["Source notes", "", "," + ",".join(columns)]
    for date in DATES[:n_days]:
        values = ",".join(f"{v:.2f}" for v in rng.normal(0.0, 1.0, len(columns)))
        lines.append(f"{date.replace('-', '')},{values}")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("table.csv", "\n".join([*lines, "", "Second table"]))
    return buffer.getvalue()


def _chart(ticker: str) -> dict:
    rng = np.random.default_rng(sum(map(ord, ticker)))
    close = (50.0 * np.cumprod(1.0 + rng.normal(0.0, 0.01, N_DAYS))).tolist()
    midnight = dt.datetime.combine(FIRST_DAY, dt.time(14, 30), tzinfo=dt.timezone.utc)
    quote = {"close": close, "high": close, "low": close, "volume": [1e6] * N_DAYS}
    result = {
        "timestamp": [int(midnight.timestamp()) + 86400 * i for i in range(N_DAYS)],
        "indicators": {"quote": [quote], "adjclose": [{"adjclose": close}]},
    }
    return {"chart": {"result": [result]}}


class _Response:
    def __init__(self, status_code: int, content: bytes = b"", payload: dict | None = None):
        self.status_code, self.content, self.payload = status_code, content, payload

    def json(self) -> dict:
        if self.payload is None:
            raise ValueError("not JSON")
        return self.payload


class _Sources:
    """Stand-in for ``requests``: serves the public files and counts the calls."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.failures: dict[str, list[_Response]] = {}  # URL ending -> answers served first
        self.factor_days = N_DAYS

    def get(self, url: str, **_: object) -> _Response:
        self.calls.append(url)
        for ending, answers in self.failures.items():
            if url.endswith(ending) and answers:
                return answers.pop(0)
        if "49_Industry" in url:
            return _Response(200, _zip_csv(tuple(f"Ind{i}" for i in range(6))))
        if "5_Factors" in url:
            return _Response(200, _zip_csv(FF5, self.factor_days))
        if "Momentum" in url:
            return _Response(200, _zip_csv(("Mom",), self.factor_days))
        return _Response(200, payload=_chart(url.rsplit("/", 1)[1]))


@pytest.fixture
def loader(monkeypatch: pytest.MonkeyPatch):
    if importlib.util.find_spec("requests") is None:  # only needed for real downloads
        monkeypatch.setitem(sys.modules, "requests", types.ModuleType("requests"))
    import benchmarks.data_loader as module

    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    return module


@pytest.fixture
def sources(loader, monkeypatch: pytest.MonkeyPatch) -> _Sources:
    fake = _Sources()
    monkeypatch.setattr(loader, "requests", fake)
    return fake


WINDOW = {"start_date": DATES[0], "end_date": DATES[-1]}


@pytest.mark.parametrize("name", ["load_kf49_panel", "load_us_equities_panel"])
def test_cached_panel_equals_the_download(loader, sources, tmp_path: Path, name: str) -> None:
    load = getattr(loader, name)
    first = load(tmp_path, **WINDOW)
    n_calls = len(sources.calls)
    again = load(tmp_path, **WINDOW)
    assert len(sources.calls) == n_calls
    assert loader.panel_content_sha256(again) == loader.panel_content_sha256(first)
    assert again.tickers == first.tickers and again.metadata == first.metadata


def test_changed_cache_file_is_refused(loader, sources, tmp_path: Path) -> None:
    loader.load_kf49_panel(tmp_path, **WINDOW)
    path = next(tmp_path.glob("kf49*.npz"))
    data = dict(np.load(path))
    data["returns"][3, 1] += 0.01
    np.savez_compressed(path, **data)
    with pytest.raises(ValueError, match="checksum"):
        loader.load_kf49_panel(tmp_path, **WINDOW)
    refreshed = loader.load_kf49_panel(tmp_path, **WINDOW, force_refresh=True)
    assert refreshed.returns[3, 1] != data["returns"][3, 1]


def test_cache_is_not_reused_for_another_request(loader, sources, tmp_path: Path) -> None:
    whole = loader.load_kf49_panel(tmp_path, **WINDOW)
    short = loader.load_kf49_panel(tmp_path, start_date=DATES[10], end_date=DATES[-1])
    assert str(whole.dates[0]) == DATES[0] and str(short.dates[0]) == DATES[10]

    sources.failures["/AAPL"] = [_Response(200, payload=_chart("AAPL")) for _ in range(2)]
    for answer in sources.failures["/AAPL"]:
        bars = answer.payload["chart"]["result"][0]["indicators"]
        bars["quote"][0]["close"][5:9] = [None] * 4
    strict = loader.load_us_equities_panel(tmp_path, **WINDOW)
    loose = loader.load_us_equities_panel(tmp_path, **WINDOW, min_coverage=0.9)
    assert "AAPL" not in strict.tickers and "AAPL" in loose.tickers


def test_temporary_errors_are_retried(loader, sources, tmp_path: Path) -> None:
    sources.failures["/MSFT"] = [_Response(503), _Response(429)]
    sources.failures["49_Industry_Portfolios_daily_CSV.zip"] = [_Response(500)]
    assert "MSFT" in loader.load_us_equities_panel(tmp_path, **WINDOW).tickers
    assert loader.load_kf49_panel(tmp_path, **WINDOW).returns.shape == (N_DAYS, 6)


def test_incomplete_equity_download_is_not_cached(loader, sources, tmp_path: Path) -> None:
    """A panel that lost tickers to an outage must not pass for the full universe."""
    sources.failures["/JPM"] = [_Response(503) for _ in range(50)]
    sources.failures["/XOM"] = [_Response(200, b"<html>busy</html>") for _ in range(50)]
    with pytest.raises(loader.DownloadError, match="JPM.*XOM"):
        loader.load_us_equities_panel(tmp_path, **WINDOW)
    assert not list(tmp_path.glob("us_equities*"))


def test_unknown_ticker_is_dropped_and_recorded(loader, sources, tmp_path: Path) -> None:
    sources.failures["/JPM"] = [_Response(404)]
    panel = loader.load_us_equities_panel(tmp_path, **WINDOW)
    assert "JPM" not in panel.tickers
    assert panel.metadata["dropped_tickers"] == {"JPM": "no_data"}
    assert sum(url.endswith("/JPM") for url in sources.calls) == 1


@pytest.mark.parametrize("answer", [_Response(200, b"<html>moved</html>"), _Response(404)])
def test_unusable_archive_gives_a_clear_error(loader, sources, tmp_path, answer) -> None:
    sources.failures["49_Industry_Portfolios_daily_CSV.zip"] = [answer]
    with pytest.raises(loader.DownloadError, match="49_Industry"):
        loader.load_kf49_panel(tmp_path, **WINDOW)


def test_factor_cache_that_ends_too_early_is_refreshed(loader, sources, tmp_path: Path) -> None:
    sources.factor_days = 30
    with pytest.warns(UserWarning, match=f"ends on {DATES[29]}"):
        assert len(loader.load_kf49_panel(tmp_path, **WINDOW).dates) == 30
    sources.factor_days = N_DAYS
    later = loader.load_kf49_panel(tmp_path, start_date=DATES[1], end_date=DATES[-1])
    assert len(later.dates) == N_DAYS - 1


def test_provenance_says_whether_the_published_data_was_used(loader, sources, tmp_path) -> None:
    published = json.loads(loader.PUBLISHED_SUMMARY.read_text())["results"]["kf49"]["data"]
    sources.failures["/JPM"] = [_Response(404)]
    panel = loader.load_us_equities_panel(tmp_path, **WINDOW)
    message = loader.describe_provenance(panel, loader.panel_data_record(panel))
    assert "numbers can differ" in message and "JPM (no_data)" in message
    assert "same data as the published results" in loader.describe_provenance(panel, published)


def _ohlcv_panel(loader, seed: int = 0):
    rng = np.random.default_rng(seed)
    T, N = 420, 12
    market = rng.normal(3e-4, 0.01, T)
    returns = np.outer(market, 1.0 + 0.2 * rng.standard_normal(N)) + rng.normal(0, 0.01, (T, N))
    close = 50.0 * np.cumprod(1.0 + returns, axis=0)
    first = dt.date(2009, 1, 1)
    return loader.MarketPanel(
        name="fabricated",
        dates=np.array([(first + dt.timedelta(days=i)).isoformat() for i in range(T)]),
        tickers=[f"S{i}" for i in range(N)],
        returns=returns,
        factors={},
        rf=np.zeros(T),
        market_returns=returns.mean(axis=1),
        splits={},
        high=1.01 * close,
        low=0.99 * close,
        close=close,
        adj_close=close,
        volume=np.exp(rng.normal(15.0, 0.5, (T, N))),
    )


@pytest.mark.parametrize(
    "name",
    [
        "build_equity_features",
        "build_kf49_features",
        "estimate_equity_costs",
        "estimate_kf49_costs",
        "compute_causal_adv",
        "compute_causal_vol",
    ],
)
def test_panel_inputs_never_use_later_rows(loader, name: str) -> None:
    """Characteristics, costs, ADV and volatility at row ``t`` depend only on rows ``<= t``."""
    import benchmarks.features as features

    build = getattr(features, name, None) or getattr(loader, name)
    panel, cut = _ohlcv_panel(loader), 300
    reference = build(panel).copy()
    other = _ohlcv_panel(loader, seed=1)
    for field in ("returns", "market_returns", "high", "low", "close", "adj_close", "volume"):
        getattr(panel, field)[cut:] = getattr(other, field)[cut:]
    changed = build(panel)
    assert np.array_equal(changed[:cut], reference[:cut])
    assert not np.array_equal(changed[cut:], reference[cut:])


@pytest.mark.parametrize("name", ["RankLongShortBaseline", "RidgeDiagBaseline"])
def test_baseline_forecasts_never_use_later_rows(name: str) -> None:
    import benchmarks.baselines as baselines

    rng = np.random.default_rng(3)
    R, X = rng.normal(0.0, 0.01, (400, 15)), rng.standard_normal((400, 15, 4))
    policy, cut = getattr(baselines, name)(), 330
    reference = np.array(policy.forecast(R, X))
    R[cut:], X[cut:] = -3.0 * R[cut:], 0.5
    assert np.array_equal(np.asarray(policy.forecast(R, X))[: cut + 1], reference[: cut + 1])


def test_partial_study_does_not_overwrite_the_published_file(loader, monkeypatch) -> None:
    import benchmarks.run_v3_study as study

    def no_work(*_: object, **__: object) -> None:
        raise AssertionError("arguments must be checked before any work")

    monkeypatch.setattr(study, "load_kf49_panel", no_work)
    for argv in (["--experiments", "capacity"], ["--no-legacy"]):
        with pytest.raises(SystemExit, match="--output"):
            study.main(argv)
    with pytest.raises(SystemExit, match="capactiy"):
        study.main(["--experiments", "capactiy", "--output", "x.json"])


def test_missing_scikit_learn_is_reported(loader, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without it the runner used to leave ``legacy_n0`` out of the results silently."""
    import benchmarks.run_benchmarks as runner

    def unavailable() -> None:
        raise ImportError("No module named 'sklearn'")

    monkeypatch.setattr(runner, "make_legacy_n0_baseline", unavailable)
    with pytest.raises(SystemExit, match="--no-legacy"):
        runner.main(["--panels", "legacy_toy", "--legacy-seeds", "1"])
    assert "legacy_n0" not in runner._policy_factories(include_legacy=False)
