"""Release helper: version bump rules and CHANGELOG / VERSION / README rewriting (no git)."""
import pytest

from app import release as R

CL = """# Changelog

## [Unreleased]

### Возможности
- Новое

### Исправления
- Фикс

## [0.1.0] — 2026-12-07
- старое
"""


def test_bump():
    assert R.bump((0, 1, 0), "minor") == (0, 2, 0) and R.bump((0, 2, 3), "patch") == (0, 2, 4)
    assert R.bump((1, 4, 2), "major") == (2, 0, 0) and R.bump((0, 1, 0), "v0.3.0") == (0, 3, 0)
    with pytest.raises(R.ReleaseError):
        R.bump((0, 2, 0), "0.1.9")
    with pytest.raises(R.ReleaseError):
        R.bump((0, 2, 0), "next")


def test_rules():
    sec = R.unreleased_section(CL)
    assert sec.startswith("### Возможности") and "старое" not in sec
    R.check_rules(sec, (0, 1, 0), (0, 2, 0))                                  # features -> minor: ok
    with pytest.raises(R.ReleaseError, match="PATCH"):
        R.check_rules(sec, (0, 1, 0), (0, 1, 1))                              # features can't be a patch
    R.check_rules("### Исправления\n- Фикс", (0, 1, 0), (0, 1, 1))           # fixes only -> patch: ok
    with pytest.raises(R.ReleaseError, match="пуст"):
        R.check_rules("### Исправления\n", (0, 1, 0), (0, 1, 1))
    breaking = "### Несовместимые изменения\n- Переименуйте X в Y"
    R.check_rules(breaking, (0, 2, 0), (0, 3, 0))                             # 0.x: minor is enough
    with pytest.raises(R.ReleaseError, match="MAJOR"):
        R.check_rules(breaking, (1, 2, 0), (1, 3, 0))
    R.check_rules(breaking, (1, 2, 0), (2, 0, 0))


def test_rewrites():
    out = R.apply_changelog(CL, "0.2.0", "2026-12-09")
    assert "## [Unreleased]\n\n## [0.2.0] — 2026-12-09\n\n### Возможности" in out
    assert R.unreleased_section(out) == ""
    assert R.apply_config('X = 1\nVERSION = "0.1.0"\n', "0.2.0") == 'X = 1\nVERSION = "0.2.0"\n'
    assert "badge/version-0.2.0-blue" in R.apply_readme("![s](https://img.shields.io/badge/version-0.1.0-blue)",
                                                        "0.2.0")
    notes = R.release_notes(R.unreleased_section(CL), "0.2.0", "https://github.com/u/r")
    assert notes.startswith("# BlinkParse v0.2.0") and "/blob/v0.2.0/CHANGELOG.md" in notes


def test_real_files_are_releasable():
    """The repo's own CHANGELOG / config / README have what the script rewrites."""
    assert R.VERSION_RX.search(R.read(R.CONFIG)) and R.BADGE_RX.search(R.read(R.README))
    R.unreleased_section(R.read(R.CHANGELOG))
