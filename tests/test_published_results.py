"""Published numbers must match ``results/``."""
from __future__ import annotations

import json
import re
from pathlib import Path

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
