"""Release helper: SemVer bump rules, CHANGELOG, VERSION, tag.

    python -m app.release {patch|minor|major|X.Y.Z} [--dry-run] [--skip-tests] [--allow-branch] [--push]

Checks the rules, runs the tests, moves CHANGELOG [Unreleased] into the new version, bumps VERSION
(app/config.py) and the README badge, writes release-notes-vX.Y.Z.md (not tracked), commits "Release vX.Y.Z"
and makes an annotated tag. Pushes only with --push.
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "app" / "config.py"
CHANGELOG = ROOT / "CHANGELOG.md"
README = ROOT / "README.md"

VERSION_RX = re.compile(r'^VERSION = "(\d+)\.(\d+)\.(\d+)"', re.M)
BADGE_RX = re.compile(r"badge/version-\d+\.\d+\.\d+-")
UNRELEASED = "## [Unreleased]"
BREAKING = "### Несовместимые изменения"
NOT_PATCH = (BREAKING, "### Возможности", "### Удалено")


class ReleaseError(Exception):
    pass


# ------------------------------------------------------------------ pure helpers (unit-tested)
def parse_version(s: str) -> tuple[int, int, int]:
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", s.strip())
    if not m:
        raise ReleaseError(f"не версия: {s!r} (нужно X.Y.Z)")
    return int(m[1]), int(m[2]), int(m[3])


def fmt(v: tuple[int, int, int]) -> str:
    return ".".join(map(str, v))


def bump(cur: tuple[int, int, int], kind: str) -> tuple[int, int, int]:
    major, minor, patch = cur
    if kind == "major":
        return (major + 1, 0, 0)
    if kind == "minor":
        return (major, minor + 1, 0)
    if kind == "patch":
        return (major, minor, patch + 1)
    new = parse_version(kind)
    if new <= cur:
        raise ReleaseError(f"{fmt(new)} не больше текущей {fmt(cur)}")
    return new


def release_kind(cur: tuple[int, int, int], new: tuple[int, int, int]) -> str:
    if new[0] > cur[0]:
        return "major"
    return "minor" if new[1] > cur[1] else "patch"


def unreleased_section(changelog: str) -> str:
    """Body of ## [Unreleased] (without the header)."""
    i = changelog.find(UNRELEASED)
    if i < 0:
        raise ReleaseError(f"в CHANGELOG.md нет раздела «{UNRELEASED}»")
    body_start = i + len(UNRELEASED)
    nxt = changelog.find("\n## [", body_start)
    return changelog[body_start: nxt if nxt >= 0 else len(changelog)].strip("\n")


def check_rules(section: str, cur: tuple[int, int, int], new: tuple[int, int, int]) -> None:
    if not re.search(r"^\s*- \S", section, re.M):
        raise ReleaseError("раздел [Unreleased] пуст — опишите изменения в CHANGELOG.md перед релизом")
    kind = release_kind(cur, new)
    present = [h for h in NOT_PATCH if re.search(rf"^{re.escape(h)}\s*$", section, re.M)]
    if kind == "patch" and present:
        raise ReleaseError(f"PATCH не подходит: в [Unreleased] есть {', '.join(present)} — нужен minor"
                           + (" или major" if new[0] >= 1 else ""))
    has_breaking = BREAKING in present or re.search(rf"^{re.escape(BREAKING)}\s*$", section, re.M)
    if has_breaking and cur[0] >= 1 and kind != "major":
        raise ReleaseError("есть «Несовместимые изменения» — с версии 1.0.0 это MAJOR")


def apply_changelog(changelog: str, version: str, date: str) -> str:
    return changelog.replace(UNRELEASED, f"{UNRELEASED}\n\n## [{version}] — {date}", 1)


def apply_config(src: str, version: str) -> str:
    if not VERSION_RX.search(src):
        raise ReleaseError("в app/config.py не найдена строка VERSION = \"X.Y.Z\"")
    return VERSION_RX.sub(f'VERSION = "{version}"', src, count=1)


def apply_readme(src: str, version: str) -> str:
    return BADGE_RX.sub(f"badge/version-{version}-", src, count=1)


def release_notes(section: str, version: str, repo_url: str | None) -> str:
    out = [f"# BlinkParse v{version}", "", section.strip(), ""]
    if repo_url:
        out += [f"**Полный список изменений:** [CHANGELOG.md]({repo_url}/blob/v{version}/CHANGELOG.md)", ""]
    return "\n".join(out)


# ------------------------------------------------------------------ git / io
def git(*args: str, check: bool = True) -> str:
    r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    if check and r.returncode != 0:
        raise ReleaseError(f"git {' '.join(args)}: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip()


def repo_url() -> str | None:
    url = git("remote", "get-url", "origin", check=False)
    if not url:
        return None
    url = re.sub(r"^git@github\.com:", "https://github.com/", url)
    return url[:-4] if url.endswith(".git") else url


def read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def write(p: Path, s: str) -> None:
    p.write_text(s, encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.release", description="Выпуск версии BlinkParse")
    ap.add_argument("kind", help="patch | minor | major | X.Y.Z")
    ap.add_argument("--dry-run", action="store_true", help="только показать, ничего не менять")
    ap.add_argument("--skip-tests", action="store_true", help="не запускать pytest")
    ap.add_argument("--allow-branch", action="store_true", help="разрешить релиз не с main")
    ap.add_argument("--push", action="store_true", help="после релиза: git push origin <ветка> --follow-tags")
    args = ap.parse_args(argv)
    try:
        cur = parse_version(VERSION_RX.search(read(CONFIG)).group(0).split('"')[1])  # type: ignore[union-attr]
        new = bump(cur, args.kind.lower())
        version = fmt(new)
        changelog = read(CHANGELOG)
        section = unreleased_section(changelog)
        check_rules(section, cur, new)

        branch = git("rev-parse", "--abbrev-ref", "HEAD")
        problems = []
        if branch != "main" and not args.allow_branch:
            problems.append(f"текущая ветка {branch}, релизы — с main (или --allow-branch)")
        if git("status", "--porcelain"):
            problems.append("есть незакоммиченные изменения — закоммитьте их до релиза")
        if git("tag", "-l", f"v{version}"):
            problems.append(f"тег v{version} уже есть")
        if problems and not args.dry_run:
            raise ReleaseError("; ".join(problems))
        for p in problems:
            print(f"! {p}")

        date = dt.date.today().isoformat()
        print(f"BlinkParse {fmt(cur)} → {version} ({release_kind(cur, new)}), {date}")
        print("-" * 60 + f"\n{section}\n" + "-" * 60)
        if args.dry_run:
            print("--dry-run: ничего не изменено.")
            return 0

        if not args.skip_tests:
            print("Тесты: python -m pytest -q …")
            if subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=ROOT).returncode != 0:
                raise ReleaseError("тесты не прошли — релиз отменён, файлы не тронуты")

        write(CHANGELOG, apply_changelog(changelog, version, date))
        write(CONFIG, apply_config(read(CONFIG), version))
        write(README, apply_readme(read(README), version))
        notes = ROOT / f"release-notes-v{version}.md"
        write(notes, release_notes(section, version, repo_url()))
        git("add", "CHANGELOG.md", "README.md", "app/config.py")
        git("commit", "-q", "-m", f"Release v{version}")
        git("tag", "-a", f"v{version}", "-m", f"BlinkParse v{version}")
        print(f"Готово: коммит «Release v{version}», тег v{version}, описание релиза — {notes.name}")
        if args.push:
            git("push", "origin", branch, "--follow-tags")
            print(f"Отправлено: origin/{branch} + тег v{version}")
        else:
            print(f"Дальше: git push origin {branch} --follow-tags")
        print(f'Release на GitHub: gh release create v{version} -t "BlinkParse v{version}" -F {notes.name}')
        return 0
    except ReleaseError as e:
        print(f"Релиз остановлен: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
