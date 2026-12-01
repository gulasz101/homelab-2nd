#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# GUL-2499: the weekly model sync must never retarget main's upstream.
#
# `git push -u origin HEAD:refs/heads/<branch>` sets the upstream of the branch
# that is CHECKED OUT, not of the branch in the refspec. The sync pushes its PR
# branch while sitting on main (protect-main rejects the direct push, ADR-119),
# so `branch.main.merge` became `refs/heads/feat/weekly-model-sync-<date>-<sha>`
# and every later `git pull` on the Air's clone died with "Diverging branches
# can't be fast-forwarded" although main held no local commit. Found 2026-11-30
# on ~/Projects/homelab-2nd; the routine "Weekly LLM model-list sync" (Paperclip,
# `0 4 * * 0`) had set it on the previous three Sunday runs.
#
# AC-1: open_sync_pr() pushes the PR branch and leaves branch.main.merge at
#       refs/heads/main. The push runs for real against a throwaway bare origin;
#       only `gh pr create` is stubbed, because it needs a network and a PR.
# AC-2: ensure_main_upstream() repairs a clone whose main was retargeted, and is
#       a no-op on a healthy one (it must not rewrite config on every run).
# AC-3: preflight() calls the guard, so a damaged clone is healed before the
#       sync commits. Asserted by behaviour: clobber the upstream, run the real
#       preflight() against a clean clone at origin/main, and require True plus a
#       repaired config - that fails if the guard is dropped from preflight.
#
# Hermetic: throwaway repos under mktemp -d, no network, no cluster, no sops, and
# nothing written inside the repo. The module is imported by path because its
# file name is not a valid module name; importing it runs nothing (main() sits
# behind `if __name__ == "__main__"`).
#
# `weekly-model-sync.py` imports `ruamel.yaml` at module level. None of the code
# under test touches YAML and CI has no third-party Python packages, so when
# ruamel is absent a minimal stand-in is registered. The real library is used
# whenever it is installed.
#
# Discovered and run by scripts/check.sh (it globs */tests/*-check.sh).
#
# Usage: bash scripts/tests/weekly-model-sync-upstream-check.sh
# Exit:  0 = AC-1, AC-2 and AC-3 pass; 1 = at least one fails. Never anything
#        else - a check that cannot run reports FAIL, it does not invent an
#        exit code the factory would read as a setup error.
# ---------------------------------------------------------------------------
set -uo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
WORK=$(mktemp -d "${TMPDIR:-/tmp}/gul2499-XXXXXX") || {
  printf 'FAIL: cannot create a temp dir\n' >&2
  exit 1
}
trap 'rm -rf "$WORK"' EXIT

python3 - "$ROOT" "$WORK" <<'PY'
import importlib.util
import os
import subprocess
import sys
import types
from pathlib import Path

ROOT = Path(sys.argv[1])
WORK = Path(sys.argv[2])
SYNC = ROOT / "apps" / "llm-hub" / "scripts" / "weekly-model-sync.py"

ACS = ("AC-1", "AC-2", "AC-3")

# Isolate git from the Air's own config so a developer's branch.autosetupmerge
# or an init.defaultBranch cannot change what this check measures.
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": str(WORK / "gitconfig"),
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "check",
    "GIT_AUTHOR_EMAIL": "check@example.invalid",
    "GIT_COMMITTER_NAME": "check",
    "GIT_COMMITTER_EMAIL": "check@example.invalid",
}
(WORK / "gitconfig").write_text("")
os.environ.update(GIT_ENV)
for _k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX"):
    os.environ.pop(_k, None)


def load_sync_module():
    """Import weekly-model-sync.py by path, stubbing ruamel.yaml if absent."""
    try:
        import ruamel.yaml  # noqa: F401
    except ImportError:
        package = types.ModuleType("ruamel")
        package.__path__ = []
        module = types.ModuleType("ruamel.yaml")

        class _UnavailableYAML:
            def __init__(self, *args, **kwargs):
                pass

            def __getattr__(self, name):
                raise RuntimeError(
                    "ruamel.yaml is not installed and the upstream check must not need it"
                )

        module.YAML = _UnavailableYAML
        package.yaml = module
        sys.modules.setdefault("ruamel", package)
        sys.modules["ruamel.yaml"] = module

    spec = importlib.util.spec_from_file_location("weekly_model_sync", SYNC)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {SYNC.relative_to(ROOT)}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(cwd, *args):
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def make_clone(name):
    """Create <origin>.git plus a clone whose main tracks origin/main, both clean."""
    origin = WORK / f"{name}-origin.git"
    clone = WORK / f"{name}"
    origin.mkdir()
    git(origin, "init", "--bare", "-b", "main")
    clone.mkdir()
    git(clone, "init", "-b", "main")
    git(clone, "remote", "add", "origin", str(origin))
    (clone / "f").write_text("start\n")
    git(clone, "add", "f")
    git(clone, "commit", "-m", "start")
    git(clone, "push", "-u", "origin", "main")
    return origin, clone


def upstream(clone):
    """Return (remote, merge) as git records it, '' when a key is unset."""
    def get(key):
        proc = subprocess.run(
            ["git", "config", "--get", f"branch.main.{key}"],
            cwd=clone, capture_output=True, text=True,
        )
        return proc.stdout.strip()

    return get("remote"), get("merge")


def clobber(clone):
    """Reproduce the damage the -u push did."""
    git(clone, "config", "branch.main.merge", "refs/heads/feat/weekly-model-sync-2026-11-29-9e4737f")


def ac1(sync):
    origin, clone = make_clone("ac1")
    (clone / "f").write_text("sync change\n")
    git(clone, "commit", "-am", "feat(llm-hub): weekly model sync")

    real_run = sync.run

    def fake_run(cmd, cwd=None, check=False):
        if cmd and Path(str(cmd[0])).name == "gh":
            return "https://example.invalid/pr/1\n"
        return real_run(cmd, cwd=cwd, check=check)

    sync.run = fake_run
    sync.REPO = clone
    try:
        url = sync.open_sync_pr("feat(llm-hub): weekly model sync", "body")
    finally:
        sync.run = real_run

    if not url.startswith("http"):
        return f"open_sync_pr did not return the PR URL, got {url!r}"
    remote, merge = upstream(clone)
    if (remote, merge) != ("origin", "refs/heads/main"):
        return (
            "open_sync_pr retargeted main's upstream: it is now "
            f"{remote or '<unset>'}/{merge or '<unset>'}, expected origin/refs/heads/main"
        )
    heads = git(origin, "for-each-ref", "--format=%(refname)", "refs/heads")
    pushed = [h for h in heads.splitlines() if "weekly-model-sync-" in h]
    if len(pushed) != 1:
        return f"expected exactly one pushed sync branch on the origin, found {pushed}"
    return None


def ac2(sync):
    _origin, healthy = make_clone("ac2-healthy")
    sync.REPO = healthy
    if not sync.ensure_main_upstream():
        return "ensure_main_upstream() returned False on a healthy clone"
    if upstream(healthy) != ("origin", "refs/heads/main"):
        return "ensure_main_upstream() damaged a healthy clone's upstream"

    _origin, damaged = make_clone("ac2-damaged")
    clobber(damaged)
    sync.REPO = damaged
    if not sync.ensure_main_upstream():
        return "ensure_main_upstream() returned False on a retargeted clone"
    remote, merge = upstream(damaged)
    if (remote, merge) != ("origin", "refs/heads/main"):
        return (
            "ensure_main_upstream() left the upstream at "
            f"{remote or '<unset>'}/{merge or '<unset>'}, expected origin/refs/heads/main"
        )
    return None


def ac3(sync):
    _origin, clone = make_clone("ac3")
    clobber(clone)
    sync.REPO = clone
    if not sync.preflight():
        return "preflight() refused a clean clone at origin/main with a retargeted upstream"
    remote, merge = upstream(clone)
    if (remote, merge) != ("origin", "refs/heads/main"):
        return (
            "preflight() ran without repairing main's upstream: it is "
            f"{remote or '<unset>'}/{merge or '<unset>'}"
        )
    return None


def main():
    try:
        sync = load_sync_module()
        for name in ("open_sync_pr", "ensure_main_upstream", "preflight"):
            if not callable(getattr(sync, name, None)):
                raise RuntimeError(f"{name} is not defined in apps/llm-hub/scripts/weekly-model-sync.py")
        results = [(ac, fn(sync)) for ac, fn in zip(ACS, (ac1, ac2, ac3))]
    except BaseException as exc:  # noqa: BLE001 - last resort, still one line per AC
        results = [(ac, f"check crashed: {type(exc).__name__}: {exc}") for ac in ACS]

    failed = 0
    for ac, reason in results:
        if reason is None:
            print(f"{ac}: PASS")
        else:
            failed = 1
            print(f"{ac}: FAIL {reason}")
    return 1 if failed else 0


sys.exit(main())
PY
