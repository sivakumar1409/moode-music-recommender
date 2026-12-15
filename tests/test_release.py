#!/usr/bin/env python3
"""release.sh in a throwaway git repository: bumping, the changelog, the tag, and the refusals."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="release-"))
passed = []
GIT = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]


def check(c, m):
    print(("  ok   " if c else "  FAIL ") + m)
    if not c:
        raise AssertionError(m)
    passed.append(m)


def sh(*a, cwd):
    return subprocess.run(a, capture_output=True, text=True, cwd=cwd, input="n\n")


def repo(version="1.0.0", unreleased="- something new\n", branch="main"):
    r = TMP / "r"
    shutil.rmtree(r, ignore_errors=True)
    r.mkdir()
    for f in ("release.sh", "versioning.py"):
        shutil.copy(ROOT / f, r / f)
    (r / "VERSION").write_text(version + "\n")
    (r / "CHANGELOG.md").write_text(f"# Changelog\n\n## Unreleased\n\n{unreleased}\n## {version}\n\n- first\n")
    subprocess.run(["git", "init", "-q", "-b", branch], cwd=r)
    subprocess.run(GIT + ["add", "-A"], cwd=r)
    subprocess.run(GIT + ["commit", "-qm", "start"], cwd=r)
    return r


def rel(r, *args):
    return subprocess.run(["bash", "release.sh", "--skip-tests", *args], capture_output=True, text=True, cwd=r,
                          env={"PATH": "/usr/bin:/bin:/usr/local/bin", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "HOME": str(TMP)})


def main():
    r = repo()
    p = rel(r, "minor")
    check(p.returncode == 0 and (r / "VERSION").read_text().strip() == "1.1.0", "minor: 1.0.0 -> 1.1.0")
    tags = subprocess.run(["git", "tag"], cwd=r, capture_output=True, text=True).stdout.split()
    check(tags == ["v1.1.0"], "the tag v1.1.0 is made")
    log = subprocess.run(["git", "log", "--format=%s", "-1"], cwd=r, capture_output=True, text=True).stdout.strip()
    check(log == "Release 1.1.0", "with its own commit")
    ch = (r / "CHANGELOG.md").read_text()
    check("## Unreleased\n\n## 1.1.0 - " in ch and ch.index("something new") > ch.index("## 1.1.0"), "the changelog: the notes now sit under the dated version, and a fresh Unreleased is on top")
    check("git push origin main v1.1.0" in p.stdout, "it tells how to publish, and does not push by itself")

    for bump, want in (("patch", "1.0.1"), ("major", "2.0.0"), ("1.4.0", "1.4.0")):
        r = repo()
        rel(r, bump)
        check((r / "VERSION").read_text().strip() == want, f"{bump} gives {want}")

    r = repo(unreleased="\n")
    p = rel(r, "patch")
    check(p.returncode != 0 and "nothing under" in p.stderr and (r / "VERSION").read_text().strip() == "1.0.0", "an empty changelog entry is refused, nothing changes")
    r = repo()
    p = rel(r, "1.0.0")
    check(p.returncode == 0 and (r / "VERSION").read_text().strip() == "1.0.0" and "v1.0.0" in sh("git", "tag", cwd=r).stdout,
          "the number already in VERSION can be released when it has no tag yet (the first release)")
    p = rel(r, "1.0.0")
    check(p.returncode != 0 and "not newer" in p.stderr, "a number that is not newer (or already tagged) is refused")
    r = repo()
    p = rel(r, "banana")
    check(p.returncode != 0 and (r / "VERSION").read_text().strip() == "1.0.0", "so is a bump that is not patch, minor, major or a number")
    r = repo(branch="player-ui")
    p = rel(r, "patch")
    check(p.returncode != 0 and "from main" in p.stderr, "releasing from a branch other than main is refused ...")
    p = rel(r, "patch", "--allow-branch")
    check(p.returncode == 0, "... unless asked for with --allow-branch")
    r = repo()
    (r / "dirty.txt").write_text("x")
    p = rel(r, "patch")
    check(p.returncode != 0 and "uncommitted" in p.stderr, "uncommitted changes are refused")
    r = repo()
    subprocess.run(GIT + ["tag", "v1.0.1"], cwd=r)
    p = rel(r, "patch")
    check(p.returncode != 0 and "already exists" in p.stderr, "a tag that already exists is refused")
    print(f"\nall {len(passed)} checks passed")


if __name__ == "__main__":
    main()
