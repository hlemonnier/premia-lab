"""Repository hygiene and zero-scikit-learn dependency verification tests."""
from __future__ import annotations

import os
import re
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
    """The core package must not use scikit-learn, not even through a lazy import."""
    modules = sorted(SRC_PKG_DIR.rglob("*.py"))
    assert modules and not [m.name for m in modules if "sklearn" in m.read_text(encoding="utf-8")]
