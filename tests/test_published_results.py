"""Published numbers must match ``results/`` and the documented commands must reproduce them."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import re
import shlex
import sys
import types
from pathlib import Path

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
README = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
METHODOLOGY = (REPO_ROOT / "docs" / "methodology.md").read_text(encoding="utf-8")
SUMMARY = json.loads((REPO_ROOT / "results" / "benchmark_summary.json").read_text())
V3_SUMMARY = json.loads((REPO_ROOT / "results" / "v3_study_summary.json").read_text())
V3 = V3_SUMMARY["experiments"]

NUMBER = re.compile(r"[+-]?\d+(?:\.\d+)?")


def _numbers(cell: str) -> list[str]:
    return NUMBER.findall(cell)


def _agrees(text: str, value: float) -> bool:
    """True when ``text`` is a correct rounding of ``value`` (itself stored to 4 decimals)."""
    decimals = len(text.split(".")[1]) if "." in text else 0
    return abs(float(text) - value) <= 0.5 * 10.0**-decimals + 5.1e-5


def _table(start: str, end: str) -> dict[str, list[str]]:
    section = README[README.index(start) : README.index(end)]
    rows: dict[str, list[str]] = {}
    for line in section.splitlines():
        name = re.match(r"\|\s*\**`([a-z0-9_]+)`", line)
        if name:
            rows[name.group(1)] = [c.strip() for c in line.strip().strip("|").split("|")]
    return rows


def _runs(panel: str, policy: str, cost: str) -> dict:
    core = SUMMARY["results"][panel]["runs"][cost]
    return core[policy] if policy in core else V3["readme_overlay"][panel]["runs"][cost][policy]


KF49_TABLE = _table("### 1. Survivorship-Free", "**When the performance was earned**")
US_TABLE = _table("### 2. Liquid US", "### 3. Multi-Regime")


@pytest.mark.parametrize("panel, table", [("kf49", KF49_TABLE), ("us_equities", US_TABLE)])
def test_readme_real_panel_tables_match_results(panel: str, table: dict[str, list[str]]) -> None:
    evidence = set(SUMMARY["results"][panel]["runs"]["1x"])
    evidence |= set(V3["readme_overlay"][panel]["runs"]["1x"])
    assert set(table) == evidence  # a policy may not be left out of the published table
    wrong: list[str] = []
    for policy, cells in table.items():
        run = _runs(panel, policy, "1x")
        full, oos, dev_val = run["all"], run["oos"], run["dev_val"]
        expected: list[tuple[str, float]] = [
            (_numbers(cells[i + 1])[0], run[split]["net_sharpe"])
            for i, split in enumerate(("dev", "val", "dev_val", "oos", "all"))
        ]
        if panel == "kf49":
            columns = [
                (6, [full["lo_t_stat"]]),
                (8, [full["ff_alpha_ann_pct"], full["ff_alpha_t_nw"]]),
                (9, [full["max_drawdown_pct"]]),
                (10, [full["realized_beta"], full["crisis_beta"]]),
                (11, [full["ann_cost_bps"]]),
            ]
        else:
            columns = [
                (6, [oos["lo_t_stat"], full["lo_t_stat"]]),
                (
                    8,
                    [
                        oos["ff_alpha_ann_pct"],
                        oos["ff_alpha_t_nw"],
                        dev_val["ff_alpha_ann_pct"],
                        dev_val["ff_alpha_t_nw"],
                    ],
                ),
                (9, [oos["max_drawdown_pct"], full["max_drawdown_pct"]]),
                (10, [oos["realized_beta"], oos["crisis_beta"]]),
                (11, [oos["ann_cost_bps"]]),
            ]
        columns.append((7, [full["dsr"]]))
        if policy != "equal_weight":
            stress = [_runs(panel, policy, c)["oos"]["net_sharpe"] for c in ("2x", "3x")]
            columns.append((12, stress))
        for index, values in columns:
            texts = _numbers(cells[index])
            assert len(texts) == len(values), f"{policy}: unexpected cell {cells[index]!r}"
            expected.extend(zip(texts, values))
        wrong += [f"{policy}: README {t} vs results {v}" for t, v in expected if not _agrees(t, v)]
    assert not wrong, "\n".join(wrong)


def test_headline_claims_match_results() -> None:
    kf49 = SUMMARY["results"]["kf49"]["runs"]["1x"]
    alpha = re.search(r"FF5\+Mom \$\\alpha = ([+-][\d.]+)", README)
    drawdown = re.search(r"`legacy_n0`'s `[+-][\d.]+` SR / `([+-][\d.]+)%` MaxDD", README)
    assert alpha and drawdown
    assert _agrees(alpha.group(1), kf49["premia_v2_full"]["all"]["ff_alpha_ann_pct"])
    assert _agrees(drawdown.group(1), kf49["legacy_n0"]["oos"]["max_drawdown_pct"])


def test_readme_period_table_matches_the_published_equity_curves() -> None:
    """The headline is an average over 50 years, so the README must show when it was earned."""
    curve = SUMMARY["results"]["kf49"]["monthly_equity_1x"]
    end = np.array(curve["dates"][1:])
    section = README[README.index("**When the performance was earned**") :]
    lines = [line.strip("|").split("|") for line in section.splitlines() if line.startswith("|")]
    periods = [cell.strip().split("–") for cell in lines[0][1:]]
    assert len(periods) == 7
    for cells in lines[2:5]:
        equity = np.array(curve["series"][cells[0].strip(" `")])
        steps = equity[1:] / equity[:-1] - 1.0
        for (first, last), cell in zip(periods, cells[1:], strict=True):
            x = steps[(end >= f"{first}-01-01") & (end <= f"{last}-12-31")]
            sharpe = float(x.mean() / x.std(ddof=1) * np.sqrt(6.0))
            assert abs(float(cell) - sharpe) < 0.011, (cells[0], first, sharpe)

    growth = np.log(np.array(curve["series"]["premia_v2_full"]))
    early = growth[np.searchsorted(curve["dates"], "1995-12-31", side="right") - 1] / growth[-1]
    dev = SUMMARY["results"]["kf49"]["runs"]["1x"]["premia_v2_full"]["dev"]
    assert f"breaks even at `{dev['breakeven_cost_mult_static']:.1f}x`" in README
    assert SUMMARY["results"]["kf49"]["cost_bps_stats"]["median"] * 7 < 50.0  # below 0.50%
    claim = re.search(r"`(\d+)%` of the log growth came in `1975–1995`", README)
    assert claim and abs(float(claim.group(1)) - 100.0 * early) < 0.6


def test_readme_comparisons_with_legacy_match_results() -> None:
    """Fees per unit of exposure and full-sample cost stress, next to the favourable OOS ones."""
    us = SUMMARY["results"]["us_equities"]["runs"]
    full = [
        "/".join(f"{us[c][p]['all']['net_sharpe']:+.3f}" for c in ("1x", "2x", "3x"))
        for p in ("legacy_n0", "premia_v2_full")
    ]
    text = README.replace(" / ", "/")
    assert f"`{full[0]}` at 1x/2x/3x vs `{full[1]}`" in text

    def fee_ratio(old: tuple[float, float], new: tuple[float, float]) -> float:
        return (old[0] / old[1]) / (new[0] / new[1])

    oos = [us["1x"][p]["oos"] for p in ("legacy_n0", "premia_v2_full")]
    ratio = fee_ratio(*[(m["ann_cost_bps"], m["mean_gross_exposure"]) for m in oos])
    assert f"`{ratio:.1f}x` per unit of gross exposure" in README
    null = SUMMARY["results"]["synthetic"]["scenarios"]["pure_null"]["policies"]
    rows = [null[p] for p in ("legacy_n0", "premia_v2_full")]
    pairs = [(m["ann_cost_bps_mean"], m["mean_gross_exposure_mean"]) for m in rows]
    assert f"`{fee_ratio(*pairs):.0f}x` less per unit of gross exposure" in README


def test_solver_reliability_claims_match_results() -> None:
    """Solve and fallback counts cover every v0.2 preset in the evidence, not just the best one."""
    calls = fallbacks = 0
    for panel in ("kf49", "us_equities"):
        for stats in SUMMARY["results"][panel]["allocator_summary_1x"].values():
            calls += stats["calls"]
            fallbacks += stats["fallbacks"]
    for scenario in SUMMARY["results"]["synthetic"]["scenarios"].values():
        for stats in scenario["policies"].values():
            calls += stats.get("allocator_calls", 0)
            fallbacks += stats.get("allocator_fallbacks", 0)

    bullet = next(line for line in README.splitlines() if "Convex Solver Reliability" in line)
    paragraph = next(line for line in METHODOLOGY.splitlines() if "in the benchmark suite" in line)
    for text in (bullet, paragraph.replace("{,}", ",")):
        assert f"{calls:,}" in text
        assert re.search(rf"`{fallbacks}` fallback", text)


def test_readme_names_the_data_behind_both_results_files() -> None:
    """Sources revise history, so the evidence must say which download it came from."""
    for panel in ("kf49", "us_equities"):
        data = SUMMARY["results"][panel]["data"]
        assert re.fullmatch(r"[0-9a-f]{64}", data["content_sha256"])
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", data["retrieved_utc"])
        assert V3_SUMMARY["data"][panel] == data
        assert data["retrieved_utc"] in README
        assert data["content_sha256"][:12] in README


def test_v3_specifications_count_as_deflated_sharpe_trials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every specification evaluated for v0.3 raises the trial count of the v0.3 rows.

    Failure modes: v0.3 rows deflated by the v0.2 count, a new v0.3 specification left out of
    the count, one policy reported with two counts, and evidence or README out of step.
    """
    if importlib.util.find_spec("requests") is None:  # only needed for downloads
        monkeypatch.setitem(sys.modules, "requests", types.ModuleType("requests"))
    import benchmarks.run_v3_study as study
    from benchmarks.summary import V02_TRIALS, V03_SPECIFICATIONS, V03_TRIALS

    assert V03_TRIALS == V02_TRIALS + len(V03_SPECIFICATIONS)
    evaluated = {p for exp in ("hybrid_risk", "gp_riccati") for p in V3[exp]["policies"]}
    evaluated |= set(V3["capacity"]["policies"]) | set(V3["readme_overlay"]["policies"])
    aliases = {"premia_v3_hybrid_risk": "hybrid_pca_k5", "hybrid_pca_k0": "premia_v2_full"}
    v02 = set(SUMMARY["results"]["kf49"]["runs"]["1x"])
    assert {aliases.get(p, p) for p in evaluated} - v02 == set(V03_SPECIFICATIONS)

    used: dict[str, int] = {}
    summarize = study.summarize_backtest

    def spy(result, *, n_trials, factors):
        used[result.policy_name] = n_trials
        return summarize(result, n_trials=n_trials, factors=factors)

    monkeypatch.setattr(study, "summarize_backtest", spy)
    monkeypatch.setattr(
        study, "load_kf49_panel", lambda: _stub_panel("kf49_industries", ohlcv=False)
    )
    for policy in ("premia_v2_full", "hybrid_pca_k0", "premia_v3_hybrid_risk", "gp_riccati"):
        study._real_policy_worker("kf49", policy, (1.0,), ("all",))
    assert used == {
        "premia_v2_full": V02_TRIALS,
        "hybrid_pca_k0": V02_TRIALS,
        "premia_v3_hybrid_risk": V03_TRIALS,
        "gp_riccati": V03_TRIALS,
    }
    assert SUMMARY["evaluation_protocol"]["n_trials_dsr"] == V02_TRIALS
    assert V3_SUMMARY["evaluation_protocol"]["n_trials_dsr"] == V03_TRIALS
    for text in (README, METHODOLOGY):
        assert re.search(rf"N_{{\\text{{trials}}}} = {V02_TRIALS}\b", text)
        assert re.search(rf"N_{{\\text{{trials}}}} = {V03_TRIALS}\b", text)


def _stub_panel(name: str, *, ohlcv: bool):
    from benchmarks.data_loader import MarketPanel

    rng = np.random.default_rng(7)
    days = [dt.date(2020, 1, 1) + dt.timedelta(days=i) for i in range(330)]
    dates = np.array([d.isoformat() for d in days], dtype="U10")
    T, N = len(days), 6
    market = rng.normal(3e-4, 0.010, T)
    returns = np.outer(market, 1.0 + 0.2 * rng.standard_normal(N)) + rng.normal(0, 0.01, (T, N))
    bounds = {"dev": (260, 274), "val": (275, 289), "oos": (290, 329)}
    bounds |= {"dev_val": (260, 289), "all": (260, 329)}
    extra = {}
    if ohlcv:
        close = 100.0 * np.cumprod(1.0 + returns, axis=0)
        extra = {
            "high": 1.01 * close,
            "low": 0.99 * close,
            "close": close,
            "adj_close": close,
            "volume": np.full((T, N), 3e6),
        }
    return MarketPanel(
        name=name,
        dates=dates,
        tickers=[f"S{i}" for i in range(N)],
        returns=returns,
        factors={"Mkt-RF": market, "SMB": rng.normal(0.0, 0.005, T)},
        rf=np.full(T, 1e-4),
        market_returns=returns.mean(axis=1),
        splits={k: (str(dates[a]), str(dates[b])) for k, (a, b) in bounds.items()},
        **extra,
    )


def _missing_keys(expected: object, actual: object, path: str = "") -> list[str]:
    """Paths present in ``expected`` but not in ``actual`` (dictionary keys only)."""
    if not isinstance(expected, dict):
        return []
    if not isinstance(actual, dict):
        return [f"{path}: not a mapping"]
    out = [f"{path}/{k}" for k in expected if k not in actual]
    for k in expected.keys() & actual.keys():
        out += _missing_keys(expected[k], actual[k], f"{path}/{k}")
    return out


def test_documented_benchmark_command_writes_the_published_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Run the README command on stub panels and compare its output with the committed file.

    Failure modes: a published field the command does not write, a field it writes that was
    never published, NaN tokens that are not valid JSON, and raw detail that gets lost.
    """
    if importlib.util.find_spec("requests") is None:  # only needed for downloads
        monkeypatch.setitem(sys.modules, "requests", types.ModuleType("requests"))
    import benchmarks.run_benchmarks as runner
    from benchmarks.synthetic import SYNTHETIC_SCENARIOS

    synthetic, toy = runner.evaluate_synthetic_suite, runner.evaluate_legacy_toy_multiseed
    monkeypatch.setattr(
        runner, "load_kf49_panel", lambda: _stub_panel("kf49_industries", ohlcv=False)
    )
    monkeypatch.setattr(
        runner, "load_us_equities_panel", lambda: _stub_panel("us_equities", ohlcv=True)
    )
    # Two policies cover both row shapes (with and without an allocator)
    shapes = ("rank_ls", "premia_v2_full")
    small = {"days": 420, "stocks": 12}

    def small_synthetic(policies, **kwargs):
        few = {p: policies[p] for p in shapes}
        suite = synthetic(few, **(kwargs | small | {"scenarios": ("pure_null",)}))
        row = suite["scenarios"]["pure_null"]
        row["policies"] = {p: row["policies"].get(p, row["policies"][shapes[1]]) for p in policies}
        for p in ("equal_weight", "ridge_diag"):
            row["policies"][p] = row["policies"]["rank_ls"]
        return suite | {"scenarios": dict.fromkeys(SYNTHETIC_SCENARIOS, row)}

    def small_toy(policies, **kwargs):
        summary = toy({"rank_ls": policies["rank_ls"]}, **(kwargs | small))
        return summary | {"policies": dict.fromkeys(policies, summary["policies"]["rank_ls"])}

    bootstrap = runner.paired_sharpe_bootstrap
    monkeypatch.setattr(
        runner,
        "paired_sharpe_bootstrap",
        lambda a, b, **kwargs: bootstrap(a, b, **(kwargs | {"n_bootstrap": 20})),
    )
    monkeypatch.setattr(runner, "evaluate_synthetic_suite", small_synthetic)
    monkeypatch.setattr(runner, "evaluate_legacy_toy_multiseed", small_toy)

    command = re.search(r"^python -m benchmarks\.run_benchmarks (.+)$", README, re.MULTILINE)
    assert command
    argv = shlex.split(command.group(1))
    output, raw = tmp_path / "summary.json", tmp_path / "raw.json"
    argv[argv.index("--output") + 1] = str(output)
    # Keep it fast: no scikit-learn baseline and one seed per generator
    fast = ["--no-legacy", "--synthetic-seeds", "1", "--legacy-seeds", "1"]
    assert runner.main([*argv, *fast, "--raw-output", str(raw)]) == 0

    def reject(token: str) -> None:
        raise AssertionError(f"{token} is not valid JSON")

    report = json.loads(output.read_text(), parse_constant=reject)
    missing = [k for k in _missing_keys(SUMMARY, report) if "legacy_n0" not in k]
    assert not missing, "\n".join(missing)
    extra = _missing_keys(report, SUMMARY)
    assert not extra, "\n".join(extra)
    assert report["evaluation_protocol"] == SUMMARY["evaluation_protocol"] | {
        k: report["evaluation_protocol"][k] for k in ("kf49_splits", "us_equities_splits")
    }
    for panel in ("kf49", "us_equities"):
        equity = report["results"][panel]["monthly_equity_1x"]
        assert all(len(s) == len(equity["dates"]) for s in equity["series"].values())

    full = json.loads(raw.read_text())["results"]["kf49"]["runs"]["1x"]["baseline_ols"]["all"]
    short = report["results"]["kf49"]["runs"]["1x"]["baseline_ols"]["all"]
    assert short["net_sharpe"] == round(full["net_sharpe"], 4)
    assert "risk_calibration" in full and "risk_calibration" not in short


def test_panel_content_hash_tracks_values_not_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same values give the same hash; any revised value, date or missing cell changes it."""
    if importlib.util.find_spec("requests") is None:  # only needed for downloads
        monkeypatch.setitem(sys.modules, "requests", types.ModuleType("requests"))
    from benchmarks.data_loader import panel_content_sha256

    reference = panel_content_sha256(_stub_panel("us_equities", ohlcv=True))
    assert panel_content_sha256(_stub_panel("us_equities", ohlcv=True)) == reference

    def revised(change) -> str:
        panel = _stub_panel("us_equities", ohlcv=True)
        change(panel)
        return panel_content_sha256(panel)

    hashes = {
        reference,
        revised(lambda p: p.returns.__setitem__((3, 1), p.returns[3, 1] + 1e-12)),
        revised(lambda p: p.returns.__setitem__((3, 1), np.nan)),
        revised(lambda p: p.factors["SMB"].__setitem__(5, 0.0)),
        revised(lambda p: p.volume.__setitem__((0, 0), 1.0)),
        revised(lambda p: p.dates.__setitem__(0, "2019-12-31")),
        revised(lambda p: p.tickers.reverse()),
    }
    assert len(hashes) == 7


def test_documented_install_covers_the_documented_v3_study() -> None:
    """``run_v3_study`` evaluates legacy_n0 unless --no-legacy, so it needs the legacy extra."""
    block = README[README.index("# 2. Reproduce full") :]
    block = block[: block.index("```")]
    study = next(line for line in block.splitlines() if "run_v3_study" in line)
    install = next(line for line in block.splitlines() if line.startswith("pip install"))
    assert "--no-legacy" in study or "legacy" in install
