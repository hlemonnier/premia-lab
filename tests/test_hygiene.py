"""Repository hygiene and zero-scikit-learn dependency verification tests."""
from __future__ import annotations

import ast
import importlib
import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_PKG_DIR = REPO_ROOT / "src" / "premia_lab"

EXCLUDED_DIRS = {
    ".git",
    "data",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "build",
    "dist",
    "premia_lab.egg-info",
}

BINARY_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".pdf",
    ".zip",
    ".gz",
    ".tar",
    ".npz",
    ".npy",
    ".parquet",
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".whl",
}

# Assemble forbidden tokens programmatically so this test file itself never embeds literals.
FORBIDDEN_TOKENS = (
    "".join(("con", "tinual")),
    "".join(("ban", "ayev")),
    "".join(("take", "home")),
    "".join(("take", "-", "home")),
    "".join(("/opt/", "codex")),
    "".join(("redacted", "-", "email")),
    "".join(("MIGRA", "TION.json")),
)


def test_no_forbidden_confidential_or_slop_strings_in_repo() -> None:
    """Assert zero confidential, employer, recruiter, assessment, or agent-slop strings exist."""
    pattern = re.compile("|".join(re.escape(tok) for tok in FORBIDDEN_TOKENS), re.IGNORECASE)
    violations: list[str] = []

    for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() in BINARY_EXTENSIONS:
                continue
            try:
                content = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for match in pattern.finditer(content):
                line_no = content.count("\n", 0, match.start()) + 1
                rel = fpath.relative_to(REPO_ROOT)
                violations.append(f"{rel}:{line_no}: matched {match.group(0)!r}")

    assert not violations, "Forbidden strings found:\n" + "\n".join(violations)


def test_zero_sklearn_imports_in_src_premia_lab() -> None:
    """Parse AST of every module in src/premia_lab/ to assert zero scikit-learn imports."""
    py_files = sorted(SRC_PKG_DIR.rglob("*.py"))
    assert py_files, f"No Python files found under {SRC_PKG_DIR}"

    bad_imports: list[str] = []
    for fpath in py_files:
        tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
        rel = fpath.relative_to(REPO_ROOT)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = alias.name.split(".")[0]
                    if root_mod in ("sklearn", "scikit_learn"):
                        bad_imports.append(f"{rel}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".")[0]
                if mod in ("sklearn", "scikit_learn"):
                    bad_imports.append(f"{rel}:{node.lineno}: from {node.module} import ...")
            elif isinstance(node, ast.Call):
                func_name = ""
                if isinstance(node.func, ast.Name):
                    func_name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    func_name = node.func.attr
                if func_name in ("__import__", "import_module") and node.args:
                    arg0 = node.args[0]
                    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                        if arg0.value.split(".")[0] in ("sklearn", "scikit_learn"):
                            bad_imports.append(f"{rel}:{node.lineno}: {func_name}({arg0.value!r})")

    assert not bad_imports, "Forbidden sklearn imports in src/premia_lab/:\n" + "\n".join(
        bad_imports
    )


def test_premia_lab_imports_without_sklearn(monkeypatch) -> None:
    """All core premia_lab modules must import cleanly when sklearn is unavailable."""
    monkeypatch.setitem(sys.modules, "sklearn", None)
    core_modules = (
        "premia_lab",
        "premia_lab.config",
        "premia_lab.transforms",
        "premia_lab.risk",
        "premia_lab.premia",
        "premia_lab.residuals",
        "premia_lab.allocator",
        "premia_lab.policy",
        "premia_lab.gp_dynamic",
        "premia_lab.backtest",
        "premia_lab.metrics",
    )
    for mod_name in core_modules:
        mod = importlib.import_module(mod_name)
        assert mod is not None
