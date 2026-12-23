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
V3 = json.loads((REPO_ROOT / "results" / "v3_study_summary.json").read_text())["experiments"]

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


KF49_TABLE = _table("### 1. Survivorship-Free", "### 2. Liquid US")
US_TABLE = _table("### 2. Liquid US", "### 3. Multi-Regime")


@pytest.mark.parametrize("panel, table", [("kf49", KF49_TABLE), ("us_equities", US_TABLE)])
def test_readme_real_panel_tables_match_results(panel: str, table: dict[str, list[str]]) -> None:
    assert len(table) >= 12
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
    drawdown = re.search(r"`-0\.431` SR / `([+-][\d.]+)%` MaxDD", README)
    assert alpha and drawdown
    assert _agrees(alpha.group(1), kf49["premia_v2_full"]["all"]["ff_alpha_ann_pct"])
    assert _agrees(drawdown.group(1), kf49["legacy_n0"]["oos"]["max_drawdown_pct"])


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


def _stub_panel(name: str, *, ohlcv: bool):
    from benchmarks.data_loader import MarketPanel

    rng = np.random.default_rng(7)
    days = [dt.date(2020, 1, 1) + dt.timedelta(days=i) for i in range(305)]
    dates = np.array([d.isoformat() for d in days], dtype="U10")
    T, N = len(days), 6
    market = rng.normal(3e-4, 0.010, T)
    returns = np.outer(market, 1.0 + 0.2 * rng.standard_normal(N)) + rng.normal(0, 0.01, (T, N))
    bounds = {"dev": (260, 274), "val": (275, 289), "oos": (290, 304)}
    bounds |= {"dev_val": (260, 289), "all": (260, 304)}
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


def test_documented_benchmark_command_reproduces_the_published_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Run the README command on stub panels: same policies, DSR trials and plot inputs."""
    if importlib.util.find_spec("requests") is None:  # only needed for downloads
        monkeypatch.setitem(sys.modules, "requests", types.ModuleType("requests"))
    import benchmarks.run_benchmarks as runner

    monkeypatch.setattr(
        runner, "load_kf49_panel", lambda: _stub_panel("kf49_industries", ohlcv=False)
    )
    monkeypatch.setattr(
        runner, "load_us_equities_panel", lambda: _stub_panel("us_equities", ohlcv=True)
    )
    monkeypatch.setattr(runner, "evaluate_synthetic_suite", lambda *a, **k: {"scenarios": {}})
    monkeypatch.setattr(
        runner,
        "evaluate_legacy_toy_multiseed",
        lambda *a, **k: {"n_seeds": 0, "days": 0, "stocks": 0, "policies": {}},
    )

    command = re.search(r"^python -m benchmarks\.run_benchmarks (.+)$", README, re.MULTILINE)
    assert command
    argv = shlex.split(command.group(1))
    output = tmp_path / "summary.json"
    argv[argv.index("--output") + 1] = str(output)
    # Keep it fast: no scikit-learn baseline, and only the 1x cost runs checked below
    assert runner.main([*argv, "--no-legacy", "--cost-multipliers", "1.0"]) == 0
    report = json.loads(output.read_text())

    published = SUMMARY["results"]
    assert set(published["kf49"]["runs"]["1x"]) - {"legacy_n0"} <= set(report["policies"])
    assert report["n_trials_dsr"] == SUMMARY["evaluation_protocol"]["n_trials_dsr"]
    for panel in ("kf49", "us_equities"):
        equity = report["results"][panel]["monthly_equity_1x"]
        plotted = set(published[panel]["monthly_equity_1x"]["series"]) - {"legacy_n0"}
        assert plotted <= set(equity["series"])
        assert all(len(s) == len(equity["dates"]) for s in equity["series"].values())


def test_documented_install_covers_the_documented_v3_study() -> None:
    """``run_v3_study`` evaluates legacy_n0 unless --no-legacy, so it needs the legacy extra."""
    block = README[README.index("# 2. Reproduce full") :]
    block = block[: block.index("```")]
    study = next(line for line in block.splitlines() if "run_v3_study" in line)
    install = next(line for line in block.splitlines() if line.startswith("pip install"))
    assert "--no-legacy" in study or "legacy" in install
