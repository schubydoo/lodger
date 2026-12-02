#!/usr/bin/env python3
"""Lockfile-only fix for RustSec advisories and yanked crates, for
``.github/workflows/rustsec-autofix.yml``.

Usage: ``rustsec_autofix.py <out_dir>``

It runs ``cargo audit`` on ``Cargo.lock``, then
``cargo update -p <crate>@<version> --recursive`` for every vulnerable, unsound, or
yanked crate, then audits again. Renovate cannot do this: its OSV alerts cover direct dependencies only,
so a crate that only the lockfile pins waits for the weekly lockFileMaintenance. A yank
matters because ``deny.toml`` sets ``yanked = "deny"``, so one yank turns every PR red.
``fuzz/Cargo.lock`` is gitignored, so it is out of scope.

``--recursive`` is required. Without it, cargo does not select a fixed version that needs a
newer locked dependency, and it still exits 0 (scratchsmith hit this with url 2.5.9 and
form_urlencoded 1.2.3).

``cargo update -p`` stays inside the semver ranges that the manifests allow, so it never
edits a ``Cargo.toml``. Everything that the second audit finds is reported, never forced:
an advisory whose fix needs a manifest change, a yank with no newer release in range, and
anything that the update itself brought in.

Writes into ``<out_dir>``: ``body.md`` (the PR body) and ``summary.json``
(``{"fixed": [...], "remaining": [...]}``). A yank shows as ``yanked:<crate>@<version>``.
If it fixed an advisory, it also writes ``.changeset/<first advisory id>.md``. The name is
per advisory, so a later run never overwrites an unreleased fragment from an earlier run.
A yank alone writes no fragment, because it is no security fix. Stdlib only. Ported from
scratchsmith's ``scripts/rustsec_autofix.py``.
"""

import json
import pathlib
import subprocess
import sys
import time
import tomllib
from typing import NoReturn

LOCKFILE = pathlib.Path("Cargo.lock")
CHANGESETS = pathlib.Path(".changeset")


def die(msg: str) -> NoReturn:
    sys.exit(f"rustsec_autofix: {msg}")


def audit() -> list[dict]:
    """The vulnerable, unsound, and yanked crates of the lockfile. Unmaintained is ignored."""
    # cargo audit exits 1 when it finds something, so the exit code is no error signal.
    # A run that produced no JSON is one. The advisory-db fetch fails now and then, so
    # retry once before a scheduled run fails over it.
    stderr = ""
    for attempt in (1, 2):
        proc = subprocess.run(
            ["cargo", "audit", "--json", "--file", str(LOCKFILE)],
            capture_output=True,
            text=True,
            check=False,
        )
        try:
            report = json.loads(proc.stdout)
        except json.JSONDecodeError:
            stderr = proc.stderr
            if attempt == 1:
                time.sleep(30)
            continue
        # A yanked entry has the same `package` shape, with `advisory: null`. An unsound
        # entry has an advisory (deny.toml fails on it: `unsound = "all"`).
        warnings = report["warnings"]
        return (
            report["vulnerabilities"]["list"]
            + warnings.get("unsound", [])
            + warnings.get("yanked", [])
        )
    die(f"cargo audit on {LOCKFILE} gave no JSON:\n{stderr}")


def ident(v: dict) -> str:
    """The advisory ID, or for a yank (no advisory) the crate and version it covers."""
    if v.get("advisory"):
        return v["advisory"]["id"]
    return f"yanked:{v['package']['name']}@{v['package']['version']}"


def is_yank(r: dict) -> bool:
    return r["id"].startswith("yanked:")


def locked() -> set[tuple[str, str]]:
    """The (name, version) pairs that the lockfile holds now."""
    lock = tomllib.loads(LOCKFILE.read_text())
    return {(p["name"], p["version"]) for p in lock.get("package", [])}


def new_versions(
    before: set[tuple[str, str]], after: set[tuple[str, str]], name: str
) -> str:
    """The versions of `name` that the update added, or "removed" if it added none."""
    # Another locked major of the same crate (base64 0.22 and 0.23) is not what it moved to.
    added = sorted(v for n, v in after - before if n == name)
    return ", ".join(added) or "removed"


def row(v: dict) -> dict:
    return {
        "id": ident(v),
        "crate": v["package"]["name"],
        "from": v["package"]["version"],
    }


def main() -> None:
    if len(sys.argv) != 2:
        die("usage: rustsec_autofix.py <out_dir>")
    out = pathlib.Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)

    original = LOCKFILE.read_text()
    before = audit()
    locked_before = locked()
    for pkg in sorted(
        {(v["package"]["name"], v["package"]["version"]) for v in before}
    ):
        spec = f"{pkg[0]}@{pkg[1]}"
        # A recursive update of an earlier crate can move this one too. cargo then finds
        # no package that matches the spec and fails, though nothing is wrong, so skip it.
        if pkg not in locked():
            print(f"{spec} already moved with an earlier update")
            continue
        upd = subprocess.run(
            ["cargo", "update", "-p", spec, "--recursive"],
            capture_output=True,
            text=True,
            check=False,
        )
        if upd.returncode != 0:
            print(
                f"::warning::cargo update -p {spec} --recursive failed:\n{upd.stderr}"
            )
    # Everything that the second audit finds is remaining, including an advisory that the
    # update brought in. A subtraction from the first audit would drop that one.
    after = audit()
    remaining = [row(v) for v in after]
    after_ids = {ident(v) for v in after}
    locked_after = locked()
    fixed: list[dict] = []
    for v in before:
        if ident(v) not in after_ids:
            r = row(v)
            r["to"] = new_versions(locked_before, locked_after, r["crate"])
            fixed.append(r)

    lines = [
        (
            "Automated by `rustsec-autofix.yml`. It ran `cargo update -p <crate>@<version> "
            "--recursive` for each RustSec advisory and yanked crate in `Cargo.lock`, so the "
            "crate's own dependencies can move too. Only the lockfile changed: no `Cargo.toml` "
            "edits, and every update stays within the semver ranges that the manifests allow."
        ),
        "",
        "| Advisory | Crate | From | To |",
        "|---|---|---|---|",
    ]
    for r in sorted(fixed, key=lambda r: r["id"]):
        if is_yank(r):
            what = "yanked"
        else:
            what = f"[{r['id']}](https://rustsec.org/advisories/{r['id']})"
        lines.append(f"| {what} | {r['crate']} | {r['from']} | {r['to']} |")
    if remaining:
        lines += [
            "",
            (
                "Still in the lockfile after the update (needs a manifest change, no newer "
                "release is in range, or the update brought it in):"
            ),
            "",
        ]
        lines += [
            f"- {r['id']}: {r['crate']} {r['from']}"
            for r in sorted(remaining, key=lambda r: r["id"])
        ]
    (out / "body.md").write_text("\n".join(lines) + "\n")

    security = [r for r in fixed if not is_yank(r)]
    if not fixed:
        # An update can move a crate without a fix, for example when only a new major
        # version fixes it. Without a fix the workflow's `git diff` gate must see no change.
        LOCKFILE.write_text(original)
    elif security:
        ids = sorted({r["id"] for r in security})
        crates = sorted({f"{r['crate']} {r['to']}" for r in security})
        # knope consumes every fragment at release, so the directory can be absent.
        CHANGESETS.mkdir(exist_ok=True)
        # scripts/lint_changesets.sh allows a one-line body only.
        (CHANGESETS / f"{ids[0].lower()}.md").write_text(
            "---\ndefault: security\n---\n\n"
            f"A lockfile update ({', '.join(crates)}) fixes {', '.join(ids)}.\n"
        )

    summary = {
        "fixed": sorted({r["id"] for r in fixed}),
        "remaining": sorted({r["id"] for r in remaining}),
    }
    (out / "summary.json").write_text(json.dumps(summary))
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
