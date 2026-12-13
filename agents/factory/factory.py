#!/usr/bin/env python3
"""factory.py - deterministic stage checks for the Pi code factory.

Contract: agents/factory/CONTRACT.md. A script decides whether a stage passed,
not a model. Python 3 standard library only; run as
`python3 -I agents/factory/factory.py <subcommand>`.

Every subcommand prints exactly one JSON line on stdout
({"ok": bool, "check": name, "reasons": [...], ...}) and a short human
summary on stderr. Exit 0 = pass, 1 = fail, 2 = usage or setup error.

Orchestration is not here: agents/factory/engine.py owns the work order, the
stages and the merges (ENGINE.md). This file holds the checks the engine runs,
plus the small helpers it imports (fill_template, slugify,
fix_round_findings_block, merge_contains, unlanded_reason). No Paperclip calls:
the only network user is `gh`, inside check-gate and open-pr, and its binary
comes from env FACTORY_GH.
"""

import argparse
import base64
import datetime
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
NEVER_PATHS_FILE = os.path.join(HERE, "never-paths.json")
# The list inside a repository, for a repo that brings its own (GUL-2238). Read at
# the PR's base commit, never at its head: a branch may not widen its own safety net.
NEVER_PATHS_REL = "agents/factory/never-paths.json"
# The checkout this script runs from: agents/factory/../../ = the repo root.
# check-gate needs it for the one check that reads git objects and the cluster
# (scripts/helmrelease-pin-vs-cluster.sh). FACTORY_GATE_REPO overrides it so the
# self-test can point that check at a fixture instead of the real repo.
REPO_ROOT = os.path.dirname(os.path.dirname(HERE))

SPEC_KINDS = {"docs", "tests", "manifest", "code", "agent-rules"}

# GUL-2615: the factory-guard blocks every write to these paths
# (agents/factory-guard/policy.ts, isProtectedPath/isSecretPath), so a spec that
# names one hands the Builder a file it could never change: green would fail on
# every attempt for a reason the spec author chose, never the code.
GUARD_PROTECTED_MD = {"AGENTS.md", "SOUL.md", "CLAUDE.md", "HEARTBEAT.md", "TOOLS.md"}
GUARD_PROTECTED_FILES = {".sops.yaml", ".sops.yml", "factory-builder-test-paths.json"}
GUARD_TREES = ((".github", "workflows"), ("agents", "factory-guard"),
               ("extensions", "factory-guard"))
# GUL-297: never spell the board token file name literally in this file (the
# containment check greps for it); split so the source is not a reader either.
BOARD_TOKEN_FILE = "auth" + ".json"


class SetupError(Exception):
    """The check could not be trusted: unreadable inputs, git/gh broken,
    a check command violating its protocol. Exit code 2."""


def emit(ok: bool, check: str, reasons: list, extra: dict | None = None) -> None:
    out = {"ok": ok, "check": check, "reasons": reasons}
    if extra:
        out.update(extra)
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    if ok:
        sys.stderr.write("%s: PASS\n" % check)
    else:
        sys.stderr.write("%s: FAIL (%d reasons)\n" % (check, len(reasons)))
        for r in reasons[:20]:
            sys.stderr.write("  - %s\n" % r)


# --------------------------------------------------------------------------
# git helpers (argument lists, never a shell string)
# --------------------------------------------------------------------------

def git(repo: str, *args: str, allow_fail: bool = False) -> str:
    cmd = ["git", "-C", repo] + list(args)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True)
    if proc.returncode != 0 and not allow_fail:
        raise SetupError("git %s failed (exit %d): %s"
                         % (" ".join(args), proc.returncode, proc.stderr.strip()[:300]))
    return proc.stdout


def git_bytes(repo: str, *args: str) -> bytes:
    cmd = ["git", "-C", repo] + list(args)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return proc.stdout if proc.returncode == 0 else b""


def head_exists(repo: str) -> bool:
    proc = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "--quiet", "HEAD"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc.returncode == 0


def diff_touched(repo: str, sha: str) -> dict:
    """Union of `git diff --name-status <sha>` (committed+staged+unstaged)
    and untracked files, per CONTRACT.md point 6. Returns path -> status
    ('A' added, 'M' modified, 'D' deleted, 'R' renamed; rename sides are
    'R' and 'A'). Untracked count as 'A'."""
    touched: dict = {}
    raw = git(repo, "diff", "--name-status", "-z", sha)
    fields = [f for f in raw.split("\0") if f != ""]
    i = 0
    while i < len(fields):
        token = fields[i]  # e.g. "M", "A", "D", "R100"
        letter = token[0]
        if letter in ("R", "C"):
            old, new = fields[i + 1], fields[i + 2]
            touched[old] = "D" if letter == "C" else "R"
            touched[new] = "A"
            i += 3
        else:
            touched[fields[i + 1]] = letter
            i += 2
    others = git(repo, "ls-files", "--others", "--exclude-standard", "-z")
    for p in [p for p in others.split("\0") if p]:
        touched.setdefault(p, "A")
    return touched


# --------------------------------------------------------------------------
# the base branch's own work vs the stage's (GUL-1801)
# --------------------------------------------------------------------------

def _blob_at(repo: str, rev: str, path: str):
    """The bytes of `path` at `rev`, or None when the path is not there."""
    proc = subprocess.run(["git", "-C", repo, "cat-file", "-p", "%s:%s" % (rev, path)],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return proc.stdout if proc.returncode == 0 else None


def _worktree_bytes(repo: str, path: str):
    """The bytes of `path` in the worktree, untracked files included."""
    full = os.path.join(repo, path)
    try:
        if os.path.islink(full):
            return os.fsencode(os.readlink(full))
        if not os.path.isfile(full):
            return None
        with open(full, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def base_ref(repo: str, base: str) -> str:
    """The commit that holds the base's own work: `origin/<base>`, else a local `<base>`."""
    if not base:
        return ""
    for ref in ("refs/remotes/origin/%s" % base, "refs/heads/%s" % base):
        proc = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "--quiet",
                               ref + "^{commit}"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if proc.returncode == 0:
            return proc.stdout.decode().strip()
    return ""


def from_base(repo: str, red: str, path: str, base: str) -> bool:
    """True when this path's change against `red` is the base's work, not the stage's.

    GUL-1801: an update-branch merge brings the base's commits into the work order's
    branch, and every one of them used to be counted as a stage change. A merged
    test change can never match the red commit byte for byte, so the green stage
    failed on work nobody in the stage did (GUL-1598: six reasons, not one of them
    the stage's). The comparison is status *and* content: the base moved the path away
    from `red`, and the worktree holds exactly what the base holds.
    """
    if not base:
        return False
    base_state = _blob_at(repo, base, path)
    if base_state == _blob_at(repo, red, path):
        return False  # the base never touched this path: whatever changed it, the stage did
    return _worktree_bytes(repo, path) == base_state


def stage_changes(repo: str, red: str, touched: dict, base: str = "") -> dict:
    """`touched` minus the paths whose change came from the base (GUL-1801)."""
    if not base:
        return touched
    return {p: s for p, s in touched.items() if not from_base(repo, red, p, base)}


# --------------------------------------------------------------------------
# globs (CONTRACT.md point 1: ** crosses folders)
# --------------------------------------------------------------------------

def glob_to_regex(pat: str) -> "re.Pattern":
    out: list = []
    i, n = 0, len(pat)
    while i < n:
        if pat.startswith("/**/", i):
            out.append("/(?:[^/]+/)*")
            i += 4
        elif pat.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
        elif pat.startswith("/**", i) and i + 3 == n:
            out.append("/.+")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def glob_match(globs: list, path: str) -> bool:
    return any(glob_to_regex(g).match(path) for g in globs)


# --------------------------------------------------------------------------
# test-path classification — must agree with looksLikeTestPath in
# agents/factory-guard/policy.ts (parity-tested in agents/factory/tests/)
# --------------------------------------------------------------------------

def _last_index(segs: list, needle: str) -> int:
    for i in range(len(segs) - 1, -1, -1):
        if segs[i] == needle:
            return i
    return -1


def looks_like_test_path(p: str) -> bool:
    segs = [s for s in re.split(r"[\\/]", p) if s]
    low = [s.lower() for s in segs]
    for needle in ("tests", "test"):
        idx = _last_index(low, needle)
        if idx != -1 and idx < len(low) - 1:
            return True
    base = low[-1] if low else ""
    if re.search(r"\.test\.[a-z0-9]+\Z", base):
        return True
    if re.search(r"_test\.[a-z0-9]+\Z", base):
        return True
    if re.search(r"^test_.*\.py\Z", base):
        return True
    return False


# --------------------------------------------------------------------------
# fenced JSON blocks (specs, findings, verdicts)
# --------------------------------------------------------------------------

_FENCE_OPEN = re.compile(r"^```json[ \t]*$")
_FENCE_CLOSE = re.compile(r"^```[ \t]*$")


def extract_json_block(text: str, what: str):
    """Return the parsed value of the exactly-one fenced json block.
    Contract violation (zero or 2+ blocks, invalid JSON, wrong top-level
    shape) is a finding, not a setup error, EXCEPT unreadable files — those
    raise SetupError at the caller. Returns (value, reasons)."""
    lines = text.splitlines()
    starts = [i for i, ln in enumerate(lines) if _FENCE_OPEN.match(ln)]
    if len(starts) == 0:
        return None, ["%s: no fenced ```json block found" % what]
    if len(starts) > 1:
        return None, ["%s: %d fenced json blocks, want exactly 1" % (what, len(starts))]
    body = []
    closed = False
    for ln in lines[starts[0] + 1:]:
        if _FENCE_CLOSE.match(ln):
            closed = True
            break
        body.append(ln)
    if not closed:
        return None, ["%s: fenced json block is never closed" % what]
    try:
        return json.loads("\n".join(body)), []
    except json.JSONDecodeError as e:
        return None, ["%s: json block does not parse: %s" % (what, e)]


def read_text_file(path: str) -> str:
    if not os.path.isfile(path):
        raise SetupError("file not found: %s" % path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError) as e:
        raise SetupError("cannot read %s: %s" % (path, e))


# --------------------------------------------------------------------------
# spec validation (CONTRACT.md point 1)
# --------------------------------------------------------------------------

# GUL-853: a check that cannot print an `AC-<n>: PASS|FAIL` line is a work order
# that can never pass the red stage, whatever the Tester writes — `check-red`
# answers "setup error: no AC line for AC-n" three rounds running and the whole
# work order escalates. Bash is Turing-complete, so lint cannot prove that a
# command reports; it can reject the shapes that are *structurally* unable to:
# a command that never mentions its own AC ids, and one that is not a
# delegation to a script that might print them. Everything else is decided by
# running the check (check-red is the proof), as point 2 says.
_SCRIPT_CHECK = re.compile(
    r"^(?:bash|sh|dash|zsh|python3?|node|deno|bun|tsx)\s+"
    r"(?:-[A-Za-z-]+(?:[ =][^\s]+)?\s+)*"          # runner flags, e.g. -I, --yes
    r"[\w./@%+-]+\.(?:sh|bash|py|js|mjs|cjs|ts|mts)\b"
)


def _check_reports(cmd: str, aid: str) -> bool:
    """The command mentions the AC id it has to report: `echo "AC-1: FAIL x"`."""
    return re.search(r"(?<![\w-])%s:(?!\w)" % re.escape(aid), cmd) is not None


def _silent_check_reason(aid: str, cmd: str) -> str:
    return (
        "%s: check %r can never print an AC line: name the id in the command "
        "(sh -c 'if <test>; then echo \"%s: PASS\"; else echo \"%s: FAIL <reason>\"; "
        "exit 1; fi') or delegate to a script that prints it (bash path/to/check.sh). "
        "Use the if/else form, not `test && echo PASS || echo FAIL`: that one exits 0 "
        "after printing FAIL, which check-red reads as a setup error. A check that only "
        "runs `test`, `grep` or a validator is a setup error in every stage and the red "
        "stage can never pass it (GUL-853)"
        % (aid, cmd, aid, aid)
    )


def validate_spec(value, is_lint: bool) -> list:
    reasons: list = []
    if not isinstance(value, dict):
        return ["spec: top level must be a JSON object"]
    expected = {"repo", "base", "kind", "allowedPaths", "acs", "maxDiffLines"}
    # optional (GUL-2037 phase 4, decision 8): checks the engine runs on `main` after the merge
    # optional (GUL-2204): test files the Builder may change (a check script that is product code)
    optional = {"liveChecks", "builderTestPaths"}
    extra = sorted(set(value) - expected - optional)
    missing = sorted(expected - set(value))
    if extra:
        reasons.append("spec: unknown keys %s" % extra)
    if missing:
        reasons.append("spec: missing keys %s" % missing)
    if reasons:
        return reasons
    repo = value["repo"]
    if not (isinstance(repo, str) and re.match(r"^[^/]+/[^/]+$", repo)):
        reasons.append("spec: repo must be OWNER/REPO")
    if not (isinstance(value["base"], str) and value["base"]):
        reasons.append("spec: base must be a non-empty string")
    if value["kind"] not in SPEC_KINDS:
        reasons.append("spec: kind %r not in %s" % (value["kind"], sorted(SPEC_KINDS)))
    ap = value["allowedPaths"]
    if not (isinstance(ap, list) and len(ap) >= 1
            and all(isinstance(g, str) and g for g in ap)):
        reasons.append("spec: allowedPaths must be a list of >=1 non-empty globs")
    md = value["maxDiffLines"]
    if not (isinstance(md, int) and not isinstance(md, bool) and md > 0):
        reasons.append("spec: maxDiffLines must be an integer > 0")
    acs = value["acs"]
    if not isinstance(acs, list) or len(acs) < 1:
        reasons.append("spec: acs must be a list with at least one AC")
        return reasons
    seen_ids = set()
    for ac in acs:
        if not isinstance(ac, dict) or set(ac) != {"id", "text", "check"}:
            reasons.append("spec: each ac must be exactly {id, text, check}: %r" % (ac,))
            continue
        aid = ac["id"]
        if not (isinstance(aid, str) and re.match(r"^AC-[0-9]+$", aid)
                and not re.match(r"^AC-0[0-9]+$", aid)):
            reasons.append("spec: ac id %r must be AC-<n>, no leading zeros" % (aid,))
        elif aid in seen_ids:
            reasons.append("spec: duplicate ac id %r" % aid)
        seen_ids.add(aid)
        if not (isinstance(ac["text"], str) and ac["text"].strip()):
            reasons.append("spec: %s: text must be non-empty" % aid)
        chk = ac["check"]
        if not (isinstance(chk, str) and chk.strip() and "\n" not in chk):
            reasons.append("spec: %s: check must be one single-line command" % aid)
        elif (is_lint and isinstance(aid, str) and re.match(r"^AC-[1-9][0-9]*$", aid)
              and not (_check_reports(chk, aid) or _SCRIPT_CHECK.match(chk.strip()))):
            reasons.append(_silent_check_reason(aid, chk))
    reasons.extend(_live_check_reasons(value.get("liveChecks")))
    reasons.extend(_builder_test_path_reasons(value))
    if is_lint and isinstance(ap, list) and all(isinstance(g, str) and g for g in ap):
        if not value.get("builderTestPaths") and all(looks_like_test_path(g) for g in ap):
            reasons.append(
                "spec: the Builder can write none of allowedPaths %s: every glob is a test "
                "path, which is frozen after red, so green can never change anything. Add the "
                "non-test path the fix lives in, or name the test files green may change in "
                "builderTestPaths (GUL-2204)" % ap)
    if is_lint:
        reasons.extend(_guard_path_reasons(value))
    return reasons


def builder_test_paths(spec: dict) -> list:
    """GUL-2204: the spec's builderTestPaths, or [] (older specs have none)."""
    v = spec.get("builderTestPaths") if isinstance(spec, dict) else None
    return [p for p in v if isinstance(p, str)] if isinstance(v, list) else []


def _builder_test_path_reasons(value: dict) -> list:
    """`builderTestPaths`: optional list of exact repo-relative test files green may change.
    Each must be a test path inside allowedPaths, and no AC check may name it: the files
    that prove the fix stay frozen after red (GUL-2204)."""
    if "builderTestPaths" not in value:
        return []
    btp = value["builderTestPaths"]
    if not (isinstance(btp, list) and len(btp) >= 1 and all(isinstance(p, str) and p for p in btp)):
        return ["spec: builderTestPaths must be a list of >=1 non-empty paths"]
    reasons: list = []
    ap = value.get("allowedPaths") if isinstance(value.get("allowedPaths"), list) else []
    checks = [a.get("check") for a in value.get("acs") or [] if isinstance(a, dict)]
    checks = [c for c in checks if isinstance(c, str)]
    seen = set()
    for p in btp:
        if p in seen:
            reasons.append("spec: builderTestPaths lists %s twice" % p)
            continue
        seen.add(p)
        if (p.startswith("/") or re.search(r"[*?\[\]]", p)
                or ".." in re.split(r"[\\/]", p) or p != p.strip()):
            reasons.append("spec: builderTestPaths entry %r must be an exact repo-relative "
                           "file path (no glob, no leading /, no ..)" % p)
            continue
        if not looks_like_test_path(p):
            reasons.append("spec: builderTestPaths entry %s is not a test path; the Builder "
                           "may write it already, list it in allowedPaths only" % p)
        if not glob_match(ap, p):
            reasons.append("spec: builderTestPaths entry %s is outside allowedPaths" % p)
        for c in checks:
            if p in c:
                reasons.append("spec: builderTestPaths entry %s is named in the AC check %r: "
                               "a file that proves the fix must stay frozen after red" % (p, c))
    return reasons


# --------------------------------------------------------------------------
# factory-guard-blocked paths in a spec (GUL-2615)
# --------------------------------------------------------------------------

def _glob_literal_prefix(glob: str) -> str:
    """The literal repo-relative path a glob starts with, up to its first wildcard."""
    cut = len(glob)
    for ch in "*?[":
        i = glob.find(ch)
        if i != -1 and i < cut:
            cut = i
    return glob[:cut].rstrip("/")


def _guard_blocked_reason(path: str):
    """Why the factory-guard blocks `path` (policy.ts), or None when it does not.

    Only the path shape matters here: a glob is judged by the literal prefix it
    starts with and by a literal final segment, so `.github/workflows/**` and
    `**/AGENTS.md` are caught as well as an exact file."""
    p = path.strip()
    segs = [s for s in re.split(r"[\\/]", p) if s]
    low = [s.lower() for s in segs]
    base = segs[-1] if segs else p
    if base in GUARD_PROTECTED_MD or base in GUARD_PROTECTED_FILES:
        return "%s is a factory-guard protected file" % base
    for first, second in GUARD_TREES:
        for i in range(len(low) - 1):
            if low[i] == first and low[i + 1] == second:
                return "%s/%s is a factory-guard protected tree" % (first, second)
    if base == ".env" or base.startswith(".env."):
        return "%s is a factory-guard secret path" % p
    if base.endswith(".pem") or base.endswith(".key"):
        return "%s is a factory-guard secret path" % p
    if base.startswith(("id_ed25519", "id_rsa")) or ".ssh" in low:
        return "%s is a factory-guard secret path" % p
    if re.search(r"(?:^|/)age(?:/|$)", p):
        return "%s is a factory-guard secret path" % p
    if (base.startswith(("age-", "age_", "age."))
            or re.search(r"age[-._].*key|.*[-._]age[-._]key", base, re.I)):
        return "%s is a factory-guard secret path" % p
    if base == "mcp-" + BOARD_TOKEN_FILE:
        return "%s is a factory-guard secret path" % p
    if base == BOARD_TOKEN_FILE and (".paperclip" in low or "agent" in low):
        return "%s is a factory-guard secret path" % p
    return None


def _guard_path_reasons(value: dict) -> list:
    """A spec may not name a factory-guard-blocked path as work the stage may write."""
    reasons: list = []
    ap = value.get("allowedPaths")
    if isinstance(ap, list):
        for glob in ap:
            if not (isinstance(glob, str) and glob):
                continue
            probes = [_glob_literal_prefix(glob)]
            tail = re.split(r"[\\/]", glob.rstrip("/"))[-1]
            if tail and not re.search(r"[*?\[\]]", tail):
                probes.append(tail)
            for probe in probes:
                reason = _guard_blocked_reason(probe) if probe else None
                if reason:
                    reasons.append(
                        "spec: allowedPaths %r names %s; the factory-guard blocks every write "
                        "there, so the stage could never change it" % (glob, reason))
                    break
    btp = value.get("builderTestPaths")
    if isinstance(btp, list):
        for p in btp:
            if not (isinstance(p, str) and p):
                continue
            reason = _guard_blocked_reason(p)
            if reason:
                reasons.append(
                    "spec: builderTestPaths %r names %s; the factory-guard blocks every write "
                    "there, so green could never change it" % (p, reason))
    return reasons


def _live_check_reasons(live) -> list:
    """`liveChecks`: optional list of {id: LIVE-<n>, check: one command}. The engine runs
    them from the repo root at the merge commit, after Flux reports Ready; exit 0 = pass."""
    if live is None:
        return []
    if not isinstance(live, list):
        return ["spec: liveChecks must be a list"]
    reasons, seen = [], set()
    for lc in live:
        if not isinstance(lc, dict) or set(lc) != {"id", "check"}:
            reasons.append("spec: each liveCheck must be exactly {id, check}: %r" % (lc,))
            continue
        lid = lc["id"]
        if not (isinstance(lid, str) and re.match(r"^LIVE-[1-9][0-9]*$", lid)):
            reasons.append("spec: liveCheck id %r must be LIVE-<n>" % (lid,))
        elif lid in seen:
            reasons.append("spec: duplicate liveCheck id %r" % lid)
        seen.add(lid)
        chk = lc["check"]
        if not (isinstance(chk, str) and chk.strip() and "\n" not in chk):
            reasons.append("spec: %s: check must be one single-line command" % lid)
    return reasons


def load_spec(path: str) -> dict:
    value, reasons = extract_json_block(read_text_file(path), "spec")
    if reasons:
        raise SetupError("; ".join(reasons))
    spec_reasons = validate_spec(value, False)
    if spec_reasons:
        raise SetupError("spec invalid: " + "; ".join(spec_reasons))
    return value


# --------------------------------------------------------------------------
# AC check engine (CONTRACT.md point 2)
# --------------------------------------------------------------------------

_AC_LINE = re.compile(r"^(AC-[0-9]+): (PASS|FAIL)(?: (.+))?$")


def group_acs(spec: dict) -> dict:
    groups: dict = {}
    for ac in spec["acs"]:
        groups.setdefault(ac["check"], []).append(ac["id"])
    return groups


def run_ac_checks(repo: str, spec: dict, expect: str, repeats: int = 1):
    """Run every unique check command `repeats` times. expect is 'PASS' or 'FAIL'.
    A red check only passes red when every run reported FAIL: one FAIL then a PASS
    proves nothing about the tree (GUL-2930).
    Returns (violations, setup_errors)."""
    violations: list = []
    setup: list = []
    repeats = max(1, int(repeats))
    for cmd, ac_ids in group_acs(spec).items():
        runs: list = []  # (run_no, reported) for every completed run
        broken = False
        for run_no in range(1, repeats + 1):
            where = " (run %d of %d)" % (run_no, repeats) if repeats > 1 else ""
            proc = subprocess.run(["bash", "-c", cmd], cwd=repo,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            sys.stderr.write(proc.stderr)
            rc = proc.returncode
            if rc not in (0, 1):
                setup.append("setup error: check %r exited %d (protocol allows 0 or 1)%s"
                             % (cmd, rc, where))
                broken = True
                break
            reported: dict = {}
            run_setup = False
            for line in proc.stdout.splitlines():
                m = _AC_LINE.match(line.strip())
                if not m:
                    continue
                aid, status = m.group(1), m.group(2)
                if aid in ac_ids:
                    if aid in reported and reported[aid] != status:
                        setup.append("setup error: check %r reports %s twice with different status%s"
                                     % (cmd, aid, where))
                        run_setup = True
                    reported[aid] = status
                else:
                    setup.append("setup error: check %r reports %s, which it does not cover%s"
                                 % (cmd, aid, where))
                    run_setup = True
            for aid in ac_ids:
                if aid not in reported:
                    setup.append("setup error: no AC line for %s from check %r%s"
                                 % (aid, cmd, where))
                    run_setup = True
            fails = [a for a in ac_ids if reported.get(a) == "FAIL"]
            if rc == 0 and fails:
                setup.append("setup error: check %r exited 0 but reports FAIL (%s)%s"
                             % (cmd, ",".join(fails), where))
                run_setup = True
            if rc == 1 and not fails:
                setup.append("setup error: check %r exited 1 but no covered AC reports FAIL%s"
                             % (cmd, where))
                run_setup = True
            runs.append((run_no, reported))
            if run_setup:
                broken = True
                break
        if broken:
            continue
        for aid in ac_ids:
            seq = [reported.get(aid) for _, reported in runs]
            if expect == "FAIL":
                for i, status in enumerate(seq):
                    if status != "PASS":
                        continue
                    run_no = runs[i][0]
                    shown = " (run %d of %d)" % (run_no, repeats) if repeats > 1 else ""
                    if "FAIL" in seq[:i]:
                        violations.append(
                            "%s reported FAIL then PASS during red%s: the check is flaky, "
                            "and a flaky check cannot pass red (it must FAIL on every run)"
                            % (aid, shown))
                    else:
                        violations.append("%s reported PASS during red%s" % (aid, shown))
            else:
                for i, status in enumerate(seq):
                    if status == "FAIL":
                        shown = " (run %d of %d)" % (runs[i][0], repeats) if repeats > 1 else ""
                        violations.append("%s reported FAIL: %s%s" % (aid, cmd, shown))
    return violations, setup


# --------------------------------------------------------------------------
# never paths (CONTRACT.md point 5)
# --------------------------------------------------------------------------

def validate_never_paths(cfg, source: str) -> dict:
    if not isinstance(cfg, dict):
        raise SetupError("%s is not a JSON object" % source)
    for key in ("globs", "newFilesUnder", "contentRules"):
        if key not in cfg:
            raise SetupError("%s missing key %r" % (source, key))
    return cfg


def load_never_paths(path: str | None = None) -> dict:
    path = path or NEVER_PATHS_FILE
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise SetupError("never-paths.json unreadable: %s" % e)
    return validate_never_paths(cfg, "never-paths.json")


def load_never_paths_at(repo: str, rel: str, ref: str) -> dict:
    """The never-path list as `rel` reads in `ref` (the PR's base commit).

    GUL-2238: a repo that joins the factory ships its own list, and the gate has to
    read it from the base commit. Reading it from the PR head would let a branch
    delete the safety globs that condemn it. A list that is missing or unreadable
    at the base ref is a setup error, not a pass, and not a FAIL the stages own.
    """
    proc = subprocess.run([gh_bin(), "api",
                           "/repos/%s/contents/%s?ref=%s" % (repo, rel, ref)],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    shown = ref[:12] if ref else "?"
    if proc.returncode != 0:
        raise SetupError("never-paths %s is not readable at the base commit %s (exit %d): %s"
                         % (rel, shown, proc.returncode, proc.stderr.strip()[:200]))
    try:
        payload = json.loads(proc.stdout)
        cfg = json.loads(base64.b64decode(payload["content"]).decode("utf-8"))
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        raise SetupError("never-paths %s at %s is not readable JSON: %r" % (rel, shown, e))
    return validate_never_paths(cfg, "never-paths.json at %s" % shown)


def _kind_lines_hit(text: str, kinds: list) -> bool:
    for kind in kinds:
        if re.search(r"^[ \t]*kind:[ \t]+%s[ \t]*(#.*)?$" % re.escape(kind),
                     text, re.MULTILINE):
            return True
    return False


def _sops_root(text: str) -> bool:
    return bool(re.search(r"^sops:[ \t]*$", text, re.MULTILINE))


def never_path_reasons(cfg: dict, path: str, status: str, text_provider) -> list:
    """text_provider(path) -> new-version text or None. Returns reasons []
    when the path is fine (not a never path)."""
    reasons: list = []
    if glob_match(cfg["globs"], path):
        reasons.append("never path (glob): %s" % path)
        return reasons
    for prefix in cfg.get("newFilesUnder", []):
        if status == "A" and path.startswith(prefix):
            reasons.append("never path (new file under %s): %s" % (prefix, path))
            return reasons
    rules = cfg.get("contentRules", {})
    exts = tuple(rules.get("extensions", []))
    if exts and path.endswith(exts):
        text = text_provider(path)
        if text is not None:
            kinds = rules.get("forbiddenKinds", [])
            if kinds and _kind_lines_hit(text, kinds):
                reasons.append("never path (content kind): %s" % path)
            if rules.get("forbiddenSopsKey") and _sops_root(text):
                reasons.append("never path (sops-encrypted): %s" % path)
    return reasons


def worktree_text(repo: str, path: str):
    full = os.path.join(repo, path)
    if not os.path.isfile(full):
        return None
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


# --------------------------------------------------------------------------
# gh helper (check-gate / open-pr only)
# --------------------------------------------------------------------------

def gh_bin() -> str:
    return os.environ.get("FACTORY_GH", "gh")


def gh_json(args: list) -> object:
    cmd = [gh_bin()] + args
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise SetupError("gh %s failed (exit %d): %s"
                         % (" ".join(args[:3]), proc.returncode, proc.stderr.strip()[:300]))
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise SetupError("gh %s returned non-JSON: %s" % (" ".join(args[:3]), e))


def gh_text(args: list) -> str:
    cmd = [gh_bin()] + args
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise SetupError("gh %s failed (exit %d): %s"
                         % (" ".join(args[:3]), proc.returncode, proc.stderr.strip()[:300]))
    return proc.stdout


def parse_pr_ref(ref: str):
    if "#" not in ref:
        raise SetupError("--pr must be OWNER/REPO#N, got %r" % ref)
    repo_part, _, num = ref.rpartition("#")
    if not re.match(r"^[^/]+/[^/]+$", repo_part) or not num.isdigit():
        raise SetupError("--pr must be OWNER/REPO#N, got %r" % ref)
    return repo_part, num



# --------------------------------------------------------------------------
# merged-PR helpers (GUL-1801): used by the engine's awaiting_merge step
# --------------------------------------------------------------------------

def merge_contains(repo: str, head, merge, live=None):
    """Is `head` in `merge`'s history? True / False / None when it cannot be settled.

    GUL-1801: the merge commit is the proof that the round landed, and a merged PR
    whose merge commit does not contain the branch head is a work order that must
    say so instead of "already settled" (GUL-1598 lost its whole round-2 diff to
    that sentence). `None` means the objects are neither in the checkout nor
    fetchable, so the caller keeps the answer it already had instead of guessing.

    GUL-2700: `live` is the PR's head at merge time (gh `headRefOid`), optional so
    every three-argument caller keeps working. A PR that took `main` in after the
    gate has a later head that descends from the gated head; GitHub's squash then
    commits that later head's tree on main, so neither ancestry nor an equal tree
    against the gated `head` can see it. When the live head descends from `head`
    and the merge carries exactly the live head's tree, the round landed.
    """
    if not (repo and head and merge):
        return None
    live = live or ""
    wanted = [head, merge]
    if live and live != head:
        wanted.append(live)

    def present(sha: str) -> bool:
        return subprocess.run(["git", "-C", repo, "cat-file", "-e", sha + "^{commit}"],
                              stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0

    if not all(present(sha) for sha in wanted):
        git(repo, "fetch", "--quiet", "origin", allow_fail=True)
        for sha in wanted:
            if not present(sha):
                git(repo, "fetch", "--quiet", "origin", sha, allow_fail=True)
    if not all(present(sha) for sha in wanted):
        return None
    rc = subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", head, merge],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    if rc == 0:
        return True
    if rc != 1:
        return None
    # GUL-2700: the branch took `main` in after the gate, so the squash on main has
    # the later head's tree, not the gated head's. Accept it only when the live head
    # really descends from the gated head (never a rebuild of the same tree) and the
    # merge carries that live head's tree exactly (a squash that dropped part of the
    # round carries a different one). Equal to the gated head is no evidence at all.
    if live and live != head:
        live_rc = subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor",
                                  head, live],
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL).returncode
        if live_rc not in (0, 1):
            return None
        if live_rc == 0:
            same_live_tree = subprocess.run(["git", "-C", repo, "diff", "--quiet",
                                             live, merge],
                                            stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL).returncode
            if same_live_tree == 0:
                return True
            if same_live_tree != 1:
                return None
    # A squash or rebase merge leaves the branch head out of main's history even
    # though the content landed. Equal trees are the honest test for that; a
    # different tree means this head's work is still not on main.
    same_tree = subprocess.run(["git", "-C", repo, "diff", "--quiet", head, merge],
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL).returncode
    if same_tree == 0:
        return True
    # GUL-1812: equal trees are too strict once the branch takes main in after the
    # squash (or main moves on after it): the two trees differ for ever although
    # the round landed. The merge commit's own patch is the set of hunks that
    # landed on main, so the round is on main when every file that patch touches
    # holds the same content at the branch head and in the merge. A merge that
    # rewrote one of those files (or never touched them) is still unlanded.
    landed = git(repo, "diff", "--name-only", "--no-renames", merge + "^", merge,
                 allow_fail=True)
    paths = [ln.strip() for ln in (landed or "").splitlines() if ln.strip()]
    if not paths:
        return False
    return subprocess.run(["git", "-C", repo, "diff", "--quiet", head, merge, "--"] + paths,
                          stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def unlanded_reason(number, head, merge_sha) -> str:
    return ("PR #%s is merged in %s, but the work order's branch head %s is not in that "
            "merge: land %s on the base branch, then re-run (the round that commit carries "
            "never reached it)" % (number, merge_sha or "?", head, head))


# --------------------------------------------------------------------------
# subcommands
# --------------------------------------------------------------------------

def cmd_lint_spec(args) -> int:
    text = read_text_file(args.spec)
    value, reasons = extract_json_block(text, "spec")
    if reasons:
        emit(False, "lint-spec", reasons)
        return 1
    reasons = validate_spec(value, True)
    if reasons:
        emit(False, "lint-spec", reasons)
        return 1
    emit(True, "lint-spec", [])
    return 0


def tmpdir_problem() -> str | None:
    """GUL-2091: a TMPDIR that is set but gone made the self-tests' fixture repos
    run git in the work-order checkout. Returns the ENV reason, or None if fine."""
    t = os.environ.get("TMPDIR")
    if t is None:
        return None
    if not (os.path.isdir(t) and os.access(t, os.W_OK | os.X_OK)):
        return "ENV: TMPDIR %s does not exist or is not writable" % t
    return None


def cmd_check_red(args) -> int:
    env = tmpdir_problem()
    if env:
        emit(False, "check-red", [env])
        return 2
    spec = load_spec(args.spec)
    touched = diff_touched(args.repo, args.base)
    reasons: list = []
    btp = set(builder_test_paths(spec))
    for path, status in sorted(touched.items()):
        if not looks_like_test_path(path):
            reasons.append("red stage touched a non-test path: %s" % path)
        elif path in btp:
            reasons.append("red stage touched a builderTestPaths file (green changes it): %s" % path)
        elif not glob_match(spec["allowedPaths"], path):
            reasons.append("test path outside allowedPaths: %s" % path)
    if not touched:
        reasons.append("nothing changed: red requires failing tests")
    if args.repeats < 1:
        emit(False, "check-red", ["setup error: --repeats must be at least 1 (got %d)"
                                  % args.repeats])
        return 2
    violations, setup = run_ac_checks(args.repo, spec, "FAIL", args.repeats)
    reasons.extend(violations)
    if setup:
        emit(False, "check-red", reasons + setup)
        return 2
    emit(len(reasons) == 0, "check-red", reasons)
    return 0 if not reasons else 1


def cmd_check_green(args) -> int:
    env = tmpdir_problem()
    if env:
        emit(False, "check-green", [env])
        return 2
    spec = load_spec(args.spec)
    touched = diff_touched(args.repo, args.red)
    # GUL-1801: the base branch's own commits reach this branch through an update-branch
    # merge, and they are not stage work. A path whose state here is exactly what
    # the base holds — and which the base moved away from the red commit — is dropped
    # before the test-path comparison and the allowedPaths check. A path the stage
    # really changed still fails, including a test path the base changed and the stage
    # changed again on top of it.
    base = base_ref(args.repo, spec["base"])
    stage_touched = stage_changes(args.repo, args.red, touched, base)
    dropped = sorted(set(touched) - set(stage_touched))
    reasons: list = []
    btp = set(builder_test_paths(spec))
    for path, status in sorted(stage_touched.items()):
        if looks_like_test_path(path) and path not in btp:
            reasons.append("test path differs from the red commit: %s (%s)" % (path, status))
        if not glob_match(spec["allowedPaths"], path):
            reasons.append("changed path outside allowedPaths: %s" % path)
    violations, setup = run_ac_checks(args.repo, spec, "PASS")
    reasons.extend(violations)
    if setup:
        emit(False, "check-green", reasons + setup)
        return 2
    check_sh = os.path.join(args.repo, "scripts", "check.sh")
    if os.path.isfile(check_sh):
        proc = subprocess.run(["bash", "scripts/check.sh"], cwd=args.repo,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        sys.stderr.write(proc.stdout)
        if proc.returncode != 0:
            reasons.append("scripts/check.sh exited %d" % proc.returncode)
    emit(len(reasons) == 0, "check-green", reasons,
         {"fromMain": dropped} if dropped else None)
    return 0 if not reasons else 1


def cmd_check_baseline(args) -> int:
    """GUL-2228: an AC that already reports PASS on the base tree proves nothing.

    The red stage runs the same checks on the same tree (the worktree the engine cut at
    `baseSha`); if one of them already PASSes there, red can never fail it and the stage
    proves nothing. So this refuses only the ACs that report PASS, and a check that cannot
    run yet — no script (127), a setup error (2), any exit outside 0/1 — is not a PASS.
    A FAIL line counts even when the command exits 1 (several ACs may share one check)."""
    spec = load_spec(args.spec)
    if not os.path.isdir(args.repo):
        raise SetupError("repo %s is not a directory" % args.repo)
    reasons: list = []
    for cmd, ac_ids in group_acs(spec).items():
        proc = subprocess.run(["bash", "-c", cmd], cwd=args.repo,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        sys.stderr.write(proc.stderr)
        if proc.returncode not in (0, 1):
            continue  # cannot run yet: not written, or a setup error. Not a PASS.
        passing = set()
        for line in proc.stdout.splitlines():
            m = _AC_LINE.match(line.strip())
            if m and m.group(1) in ac_ids and m.group(2) == "PASS":
                passing.add(m.group(1))
        reasons.extend(
            "%s reports PASS on the tree this spec starts from, so the red stage can never "
            "fail it (GUL-2228)" % aid
            for aid in ac_ids if aid in passing)
    emit(len(reasons) == 0, "check-baseline", reasons)
    return 0 if not reasons else 1


def validate_findings(value):
    if not isinstance(value, list):
        return None, ["findings: top level must be a JSON list (empty list = no findings)"]
    reasons: list = []
    seen = set()
    for f in value:
        if not isinstance(f, dict) or set(f) != {"id", "file", "line", "severity", "claim"}:
            reasons.append("finding must be exactly {id, file, line, severity, claim}: %r" % (f,))
            continue
        if not (isinstance(f["id"], str) and re.match(r"^F-[0-9]+$", f["id"])):
            reasons.append("finding id %r must be F-<n>" % (f["id"],))
        elif f["id"] in seen:
            reasons.append("duplicate finding id %r" % f["id"])
        seen.add(f["id"])
        if not (isinstance(f["file"], str) and f["file"]):
            reasons.append("%s: file must be a non-empty repo-relative path" % f["id"])
        if not (isinstance(f["line"], int) and not isinstance(f["line"], bool) and f["line"] >= 1):
            reasons.append("%s: line must be an integer >= 1" % f["id"])
        if f["severity"] not in ("blocking", "minor"):
            reasons.append("%s: severity %r must be blocking|minor" % (f["id"], f["severity"]))
        if not (isinstance(f["claim"], str) and f["claim"].strip()):
            reasons.append("%s: claim must be non-empty" % f["id"])
    return value if not reasons else None, reasons


def cmd_check_findings(args) -> int:
    value, reasons = extract_json_block(read_text_file(args.findings), "findings")
    if reasons:
        emit(False, "check-findings", reasons)
        return 1
    findings, vreasons = validate_findings(value)
    if vreasons:
        emit(False, "check-findings", vreasons)
        return 1
    touched = set(diff_touched(args.repo, args.base))
    for f in findings:
        if f["file"] not in touched:
            reasons.append("%s: file %s is not in the diff from %s" % (f["id"], f["file"], args.base))
            continue
        text = worktree_text(args.repo, f["file"])
        if text is None:
            reasons.append("%s: no new version of %s to check line %d against"
                           % (f["id"], f["file"], f["line"]))
            continue
        n_lines = len(text.splitlines())
        if f["line"] > n_lines:
            reasons.append("%s: line %d does not exist in %s (%d lines)"
                           % (f["id"], f["line"], f["file"], n_lines))
    emit(len(reasons) == 0, "check-findings", reasons)
    return 0 if not reasons else 1


def cmd_check_verdicts(args) -> int:
    f_value, reasons = extract_json_block(read_text_file(args.findings), "findings")
    if reasons:
        emit(False, "check-verdicts", reasons)
        return 1
    findings, vreasons = validate_findings(f_value)
    if vreasons:
        emit(False, "check-verdicts", vreasons)
        return 1
    v_value, v2reasons = extract_json_block(read_text_file(args.verdicts), "verdicts")
    if v2reasons:
        emit(False, "check-verdicts", v2reasons)
        return 1
    reasons = []
    if not isinstance(v_value, list):
        emit(False, "check-verdicts", ["verdicts: top level must be a JSON list"])
        return 1
    seen = set()
    by_id = {}
    for v in v_value:
        if not isinstance(v, dict) or set(v) != {"id", "verdict", "evidence"}:
            reasons.append("verdict must be exactly {id, verdict, evidence}: %r" % (v,))
            continue
        if not (isinstance(v["id"], str) and re.match(r"^F-[0-9]+$", v["id"])):
            reasons.append("verdict id %r must be F-<n>" % (v["id"],))
        elif v["id"] in seen:
            reasons.append("duplicate verdict for %s" % v["id"])
        else:
            seen.add(v["id"])
            by_id[v["id"]] = v
        if v.get("verdict") not in ("confirmed", "rejected", "unproven"):
            reasons.append("%s: verdict %r must be confirmed|rejected|unproven" % (v.get("id"), v.get("verdict")))
        if not (isinstance(v.get("evidence"), str) and v["evidence"].strip()):
            reasons.append("%s: evidence must be non-empty" % v.get("id"))
    f_ids = [f["id"] for f in findings if isinstance(f, dict) and "id" in f]
    for fid in f_ids:
        if fid not in seen:
            reasons.append("finding %s has no verdict" % fid)
    for vid in sorted(seen):
        if vid not in f_ids:
            reasons.append("verdict %s has no matching finding" % vid)
    blocking_findings = []
    for f in findings:
        if not isinstance(f, dict) or f.get("id") not in by_id:
            continue
        if f.get("severity") != "blocking" or by_id[f["id"]]["verdict"] != "confirmed":
            continue
        # The claim, file, line and the verifier's evidence travel with the id:
        # `blockingConfirmed` alone is what cost GUL-1922 a whole round.
        blocking_findings.append({
            "id": f["id"], "file": f["file"], "line": f["line"],
            "claim": f["claim"], "evidence": by_id[f["id"]]["evidence"],
        })
    blocking_confirmed = [b["id"] for b in blocking_findings]
    ok = len(reasons) == 0
    emit(ok, "check-verdicts", reasons,
         {"blockingConfirmed": blocking_confirmed if ok else [],
          "blockingFindings": blocking_findings if ok else []})
    return 0 if ok else 1


# --------------------------------------------------------------------------
# chart pin vs cluster (GUL-552, ADR-097)
#
# scripts/helmrelease-pin-vs-cluster.sh, not this file, owns the judgement: it
# diffs two refs, reads the live HelmReleases with kubectl and fails a pin that
# sits below the chart version the cluster is already running. Keeping it in
# bash means one implementation for the gate and for a human running the same
# check by hand on an ordinary PR.
# --------------------------------------------------------------------------

PIN_CHECK = os.path.join("scripts", "helmrelease-pin-vs-cluster.sh")
PIN_HEAD_REF = "refs/factory/pr-%s"


def ref_sha(repo: str, ref: str) -> str:
    """Full sha of ref, or "" when it is not in this checkout."""
    return git(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}",
               allow_fail=True).strip()


def ensure_pin_refs(repo: str, pr_num: str, base_oid: str, head_oid: str) -> tuple:
    """Return (base_ref, head_ref) that both resolve in `repo`.

    The gate runs from the tooling checkout, which is force-moved to
    origin/main on every call (CONTRACT point 0), so the PR's commits are
    usually absent. Fetch the PR head into its own ref plus the base tip, then
    insist the head resolves to exactly the sha gh reported: a stale ref left
    behind by an earlier PR would otherwise diff the wrong thing and pass."""
    head_ref = PIN_HEAD_REF % pr_num
    git(repo, "fetch", "--quiet", "--no-tags", "origin",
        "+refs/pull/%s/head:%s" % (pr_num, head_ref), base_oid, allow_fail=True)
    if ref_sha(repo, head_ref) != head_oid:
        if ref_sha(repo, head_oid) == head_oid:
            head_ref = head_oid
        else:
            raise SetupError("PR head %s not in %s and could not be fetched"
                             % (head_oid[:12], repo))
    if ref_sha(repo, base_oid) != base_oid:
        raise SetupError("PR base %s not in %s and could not be fetched"
                         % (base_oid[:12], repo))
    return base_oid, head_ref


def pin_reasons(repo: str, pr_num: str, base_oid: str, head_oid: str) -> list:
    """Reasons from the pin-vs-cluster check: exit 1 gives one reason per FAIL
    line, exit 0 gives none, anything else is a setup error - a check that
    could not read the cluster must never pass a PR."""
    script = os.path.join(repo, PIN_CHECK)
    if not os.path.isfile(script):
        raise SetupError("check-gate needs %s (run from the repo checkout)" % PIN_CHECK)
    base_ref, head_ref = ensure_pin_refs(repo, pr_num, base_oid, head_oid)
    proc = subprocess.run(["bash", script, base_ref, head_ref], cwd=repo,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for line in proc.stdout.splitlines():
        sys.stderr.write("  pin-vs-cluster: %s\n" % line)
    if proc.returncode == 0:
        return []
    if proc.returncode == 1:
        fails = [l.strip() for l in proc.stdout.splitlines() if l.startswith("FAIL ")]
        if not fails:
            raise SetupError("pin-vs-cluster exited 1 without a FAIL line")
        return fails
    raise SetupError("pin-vs-cluster exited %d: %s"
                     % (proc.returncode,
                        (proc.stderr.strip() or proc.stdout.strip())[-300:]))


def touches_helmrelease(files: list, head_oid: str, text_for_path, globs: list) -> bool:
    """True when the PR changes a HelmRelease document. Deletions do not count
    (nothing left to pin), and neither do never-path globs: those already fail
    the gate, and their content is deliberately not fetched. Keeps the cluster
    check off PRs that never touch a release, and on every PR that does."""
    for entry in files:
        path = entry.get("path") or ""
        if not path.endswith((".yaml", ".yml")) or looks_like_test_path(path):
            continue
        if entry.get("changeType") == "DELETED" or glob_match(globs, path):
            continue
        try:
            text = text_for_path(path, head_oid) or ""
        except SetupError:
            # An unreadable changed YAML already fails the never-path loop
            # above; it cannot also be the release that needs the pin check.
            continue
        if re.search(r"^kind:[ \t]+HelmRelease[ \t]*(#.*)?$", text, re.MULTILINE):
            return True
    return False


def mark_pr_ready(repo: str, number) -> str:
    """`gh pr ready` on a draft PR. Returns "" on success, the failure reason.

    GUL-1801: `open-pr` opens the PR as a draft so a merge cannot land a round the
    factory has not passed. The gate is what ends that: when the PR passes, the
    human must find a mergeable PR, not one still marked draft.
    """
    last = ""
    for _ in range(2):  # one transient gh hiccup should not fail a passing gate
        proc = subprocess.run([gh_bin(), "pr", "ready", str(number), "--repo", repo],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if proc.returncode == 0:
            return ""
        last = (proc.stderr or proc.stdout).strip()[:200]
    return last or "gh pr ready exited non-zero"


def cmd_check_gate(args) -> int:
    spec = load_spec(args.spec)
    repo, num = parse_pr_ref(args.pr)
    view = gh_json(["pr", "view", num, "--repo", repo, "--json",
                    "headRefOid,baseRefOid,additions,deletions,files,mergeable,isDraft"])
    reasons: list = []
    try:
        head_oid = view["headRefOid"]
        base_oid = view["baseRefOid"]
        additions = int(view["additions"])
        deletions = int(view["deletions"])
        files = view["files"]
    except (KeyError, TypeError, ValueError) as e:
        raise SetupError("gh pr view json missing field: %r" % e)
    try:
        checks = gh_json(["pr", "checks", num, "--repo", repo, "--json", "name,state"])
    except SetupError as e:
        # `gh pr checks` exits 1 with "no checks reported" when the branch has no
        # run yet (a fresh PR, or a CONFLICTING one GitHub never built a merge ref
        # for). That is a state of the PR the gate judges, not a broken tool
        # (GUL-1155): judge it as "no green check" so the stage gets a real answer
        # instead of a protocol error.
        if "no checks reported" not in str(e):
            raise
        checks = []
    named = [c for c in checks if isinstance(c, dict) and c.get("name") == "check"]
    if not named:
        reasons.append("no check run named 'check' on this PR")
        if isinstance(view, dict) and str(view.get("mergeable") or "").upper() == "CONFLICTING":
            reasons.append("PR is CONFLICTING with its base, so GitHub never builds the "
                           "merge ref and the check workflow cannot start: rebase the branch")
    elif not any(str(c.get("state", "")).upper() == "SUCCESS" for c in named):
        states = sorted({str(c.get("state")) for c in named})
        reasons.append("check run is not SUCCESS (states: %s)" % ",".join(states))
    total = additions + deletions
    # GUL-1730: diff size warns, it does not block. The cap was measured against
    # the whole PR and killed work that was otherwise green (GUL-1597: 559 lines
    # against 500, GUL-1693: 728 against 240), escalating to the owner for a
    # number the PM raised by hand the same morning. Wojtek sees the PR at merge
    # anyway, so between 1x and 3x the gate passes and carries a size note; the
    # 3x hard stop stays for a PR nobody could review in one sitting.
    size_note = None
    cap = spec["maxDiffLines"]
    if total > 3 * cap:
        reasons.append("diff too big: %d lines > 3 * maxDiffLines %d (hard stop)"
                       % (total, cap))
    elif total > cap:
        size_note = "size note: %d lines > maxDiffLines %d" % (total, cap)
    # GUL-2238: --never-paths-ref reads the list from the PR's base commit (a repo
    # that brings its own list); --never-paths names that file inside the repo.
    # Without the flag the shipped list still governs, exactly as before (point 5).
    never_ref = getattr(args, "never_paths_ref", None)
    never_rel = getattr(args, "never_paths", None) or NEVER_PATHS_REL
    gate_repo = os.environ.get("FACTORY_GATE_REPO") or REPO_ROOT
    if never_ref:
        cfg = load_never_paths_at(repo, never_rel, never_ref)
    elif getattr(args, "never_paths", None):
        cfg = load_never_paths(os.path.join(gate_repo, never_rel))
    else:
        cfg = load_never_paths()
    # GUL-2037 phase 4: with --split-safety a never path is not a gate failure but
    # a SAFETY flag. The gate passes, and the engine leaves the merge to the owner
    # instead of merging it itself. Without the flag (the old factory) it still fails.
    split = bool(getattr(args, "split_safety", False))
    safety: list = []
    content_cache: dict = {}

    def pr_content_text(path: str, ref: str):
        key = (path, ref)
        if key not in content_cache:
            out = subprocess.run([gh_bin(), "api",
                                  "/repos/%s/contents/%s?ref=%s" % (repo, path, ref)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            payload = None
            if out.returncode == 0:
                try:
                    payload = json.loads(out.stdout)
                except json.JSONDecodeError:
                    raise SetupError("gh api contents for %s returned non-JSON" % path)
            if payload is None:
                raise SetupError("gh api contents for %s failed (exit %d): %s"
                                 % (path, out.returncode, out.stderr.strip()[:200]))
            try:
                content_cache[key] = base64.b64decode(
                    payload["content"]).decode("utf-8", errors="replace")
            except (KeyError, TypeError, ValueError) as e:
                raise SetupError("gh api contents for %s: bad payload (%r)" % (path, e))
        return content_cache[key]

    for entry in files:
        path = entry.get("path")
        if not path:
            raise SetupError("gh pr view files entry without path: %r" % entry)
        status = "A" if entry.get("changeType") == "ADDED" else \
                 "D" if entry.get("changeType") == "DELETED" else "M"

        def provider(p: str, _path=path, _status=status):
            ref = head_oid if _status != "D" else base_oid
            return pr_content_text(_path, ref)

        hits = never_path_reasons(cfg, path, status, provider)
        (safety if split else reasons).extend(hits)
    # ADR-097: a pin is a floor too. Any PR that touches a HelmRelease has to
    # pass the cluster comparison before the gate can pass (GUL-552).
    if touches_helmrelease(files, head_oid, pr_content_text, cfg["globs"]):
        reasons.extend(pin_reasons(gate_repo, num, base_oid, head_oid))
    # GUL-1801: a passing gate is the end of the draft. `open-pr` opened it as a
    # draft so no merge could land an unpassed round; if it is still a draft here,
    # mark it ready — a gate that passes and leaves the PR a draft leaves the human
    # with a merge button GitHub refuses, which reads as a broken factory.
    if not reasons and isinstance(view, dict) and bool(view.get("isDraft")):
        failed = mark_pr_ready(repo, num)
        if failed:
            reasons.append("PR #%s is still a draft and `gh pr ready` failed: %s"
                           % (num, failed))
    extra: dict = {}
    if size_note:
        extra["sizeNote"] = size_note
    if split:
        extra["safety"] = safety
    emit(len(reasons) == 0, "check-gate", reasons, extra or None)
    return 0 if not reasons else 1


def cmd_commit(args) -> int:
    if args.stage not in ("red", "green"):
        raise SetupError("--stage must be red or green")
    if not re.match(r"^GUL-[0-9]+$", args.issue):
        raise SetupError("--issue must be GUL-<n>, got %r" % args.issue)
    if head_exists(args.repo):
        touched = diff_touched(args.repo, "HEAD")
    else:
        touched = {p: "A" for p in
                   [q for q in git(args.repo, "ls-files", "--others", "--exclude-standard", "-z").split("\0") if q]}
    reasons: list = []
    btp = set(builder_test_paths(load_spec(args.spec))) if getattr(args, "spec", None) else set()
    for path in sorted(touched):
        is_test = looks_like_test_path(path)
        if args.stage == "red" and not is_test:
            reasons.append("red commit touches a non-test path: %s" % path)
        if args.stage == "red" and path in btp:
            reasons.append("red commit touches a builderTestPaths file: %s" % path)
        if args.stage == "green" and is_test and path not in btp:
            reasons.append("green commit touches a test path: %s" % path)
    if not touched:
        # A decide that died after its commit (Paperclip error, crash, cancelled
        # run) is re-run against a clean tree. The stage's own commit IS HEAD
        # then, so hand back that sha instead of refusing: otherwise a stage
        # that already did its work can never be recorded, and the work order
        # stalls with a null sha in the ledger (GUL-497).
        head_subject = git(args.repo, "log", "-1", "--format=%s").strip() if head_exists(args.repo) else ""
        wanted = "factory(%s): %s" % (args.issue, args.stage)
        if head_subject == wanted:
            emit(True, "commit", ["already committed: HEAD is this stage's commit"],
                 {"sha": git(args.repo, "rev-parse", "HEAD").strip()})
            return 0
        reasons.append("nothing to commit")
    if reasons:
        emit(False, "commit", reasons)
        return 1
    git(args.repo, "add", "-A")
    message = "factory(%s): %s\n\nCo-Authored-By: Paperclip <noreply@paperclip.ing>\n" % (args.issue, args.stage)
    git(args.repo, "-c", "user.name=factory", "-c", "user.email=factory@paperclip.ing",
        "commit", "-m", message)
    sha = git(args.repo, "rev-parse", "HEAD").strip()
    emit(True, "commit", [], {"sha": sha})
    return 0


def cmd_push(args) -> int:
    """Push the checkout's branch to origin (GUL-1267 F-1).

    A fix round commits on the same branch the first green stage opened its PR
    from, so the PR head is only the round's work once that commit is pushed.
    Round 1 opened the PR *and* pushed; a later round reuses the PR and must
    still push, or the gate reads the round-1 head and offers to merge it.
    """
    if not re.match(r"^GUL-[0-9]+$", args.issue):
        raise SetupError("--issue must be GUL-<n>, got %r" % args.issue)
    branch = git(args.repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if branch in ("main", "master"):
        emit(False, "push", ["refusing to push %s" % branch])
        return 1
    git(args.repo, "push", "-u", "origin", branch)
    emit(True, "push", [], {"branch": branch,
                            "sha": git(args.repo, "rev-parse", "HEAD").strip()})
    return 0


def cmd_open_pr(args) -> int:
    if not re.match(r"^GUL-[0-9]+$", args.issue):
        raise SetupError("--issue must be GUL-<n>, got %r" % args.issue)
    branch = git(args.repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if branch in ("main", "master"):
        emit(False, "open-pr", ["refusing to open a PR from %s" % branch])
        return 1
    if head_exists(args.repo) and git(args.repo, "status", "--porcelain").strip():
        emit(False, "open-pr", ["uncommitted changes: run `commit` first"])
        return 1
    remote_url = git(args.repo, "remote", "get-url", "origin").strip()
    m = re.search(r"([^/:]+)/([^/]+?)(?:\.git)?$", remote_url)
    if not m or ":" not in remote_url and "/" not in remote_url.replace("://", ""):
        raise SetupError("cannot derive OWNER/REPO from origin %r" % remote_url)
    owner_repo = "%s/%s" % (m.group(1), m.group(2))
    git(args.repo, "push", "-u", "origin", branch)
    body = "Work order: [%s](https://paperclip.voitech.dev/GUL/issues/%s)\n" % (args.issue, args.issue)
    # GUL-1801: the gate cannot stop a human clicking merge, so the PR itself is
    # the guard. `open-pr` runs inside the green stage, which means the round it
    # belongs to is never finished at this moment — review, verify and the gate
    # still have to pass, and a fix round can still rewrite the head. So the PR is
    # opened as a draft, which GitHub refuses to merge, and `check-gate` marks it
    # ready when it passes. `--ready` is for a caller that knows the round is over.
    create_args = ["pr", "create", "--repo", owner_repo, "--title", args.title,
                   "--body", body, "--head", branch]
    if not args.ready:
        create_args.append("--draft")
    url = gh_text(create_args).strip()
    if not url.startswith("http"):
        raise SetupError("gh pr create did not print a URL: %r" % url[:200])
    emit(True, "open-pr", [], {"url": url, "draft": not args.ready})
    return 0



# --------------------------------------------------------------------------
# helpers the engine imports from this file
# --------------------------------------------------------------------------

def fill_template(stage: str, values: dict) -> str:
    path = os.path.join(HERE, "templates", stage + ".md")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        raise SetupError("cannot read template %s: %s" % (path, exc))
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", str(value))
    leftover = re.findall(r"\{\{([a-z][a-zA-Z0-9_]*)\}\}", text)
    if leftover:
        raise SetupError("template %s has unfilled placeholders: %s"
                         % (stage, ", ".join(sorted(set(leftover)))))
    return text


def slugify(text: str, limit: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (slug[:limit].rstrip("-") or "work")


def _brief_line(value, limit=400):
    """One line of text, whitespace collapsed, capped so a rambling claim cannot
    push a stage description past what the board will store."""
    text = " ".join(str(value if value is not None else "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def fix_round_findings_block(blocking, detail, round_no, verify_identifier) -> str:
    """The verified-findings brief a fix round's green stage is opened with (GUL-1929).

    `blocking` is `check-verdicts`'s `blockingConfirmed` (ids only) and `detail`
    its `blockingFindings` (claim + file + line + the verifier's evidence).

    Ids alone are a wild goose chase: the Builder has to find the review issue,
    open its `findings` document and match ids to claims, and GUL-1922's green
    r2 spent its whole 40-turn cap doing exactly that and committed nothing. So
    the text travels in the brief, and the verify issue is named as the place
    the full record lives — one GET if the agent wants the reasoning, never a
    search.
    """
    lines = []
    for item in detail or []:
        if not isinstance(item, dict):
            continue
        lines.append("- **%s** `%s:%s` — %s\n  Verifier evidence: %s"
                     % (_brief_line(item.get("id"), 20), _brief_line(item.get("file"), 200),
                        item.get("line"), _brief_line(item.get("claim")),
                        _brief_line(item.get("evidence"))))
    if not lines:
        # Older check output, or a detail list that did not parse: the ids are
        # still better than nothing, and the issue pointer below still works.
        lines = ["- %s" % b for b in blocking]
    where = ("the verify issue `%s`" % verify_identifier if verify_identifier
             else "the verify issue")
    return ("\n**Confirmed blocking findings from verify (fix these, round %d):**\n%s\n\n"
            "That list is complete: id, file, line, the claim and the verifier's evidence. "
            "The full record is %s — its `verdicts` document and the review `findings` "
            "document it judged — but you do not need to go and read them to know what to "
            "fix.\n" % (round_no, "\n".join(lines), where))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="factory.py",
                               description="Deterministic factory stage checks (agents/factory/CONTRACT.md)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("lint-spec")
    s.add_argument("--spec", required=True)
    s.set_defaults(fn=cmd_lint_spec)

    s = sub.add_parser("check-red")
    s.add_argument("--repo", required=True)
    s.add_argument("--base", required=True)
    s.add_argument("--spec", required=True)
    # GUL-2930: every unique check runs this many times; red passes only when all
    # runs report FAIL, so one flaky FAIL cannot pass red.
    s.add_argument("--repeats", type=int, default=2)
    s.set_defaults(fn=cmd_check_red)

    s = sub.add_parser("check-green")
    s.add_argument("--repo", required=True)
    s.add_argument("--red", required=True)
    s.add_argument("--spec", required=True)
    s.set_defaults(fn=cmd_check_green)

    s = sub.add_parser("check-baseline")
    s.add_argument("--repo", required=True)
    s.add_argument("--spec", required=True)
    s.set_defaults(fn=cmd_check_baseline)

    s = sub.add_parser("check-findings")
    s.add_argument("--repo", required=True)
    s.add_argument("--base", required=True)
    s.add_argument("--findings", required=True)
    s.set_defaults(fn=cmd_check_findings)

    s = sub.add_parser("check-verdicts")
    s.add_argument("--findings", required=True)
    s.add_argument("--verdicts", required=True)
    s.set_defaults(fn=cmd_check_verdicts)

    s = sub.add_parser("check-gate")
    s.add_argument("--pr", required=True, help="OWNER/REPO#N")
    s.add_argument("--spec", required=True)
    s.add_argument("--split-safety", action="store_true",
                   help="report never paths under `safety` instead of failing the gate")
    s.add_argument("--never-paths",
                   help="the never-path list inside the repo (default %s)" % NEVER_PATHS_REL)
    s.add_argument("--never-paths-ref",
                   help="read the never-path list from this commit (the PR's base)")
    s.set_defaults(fn=cmd_check_gate)

    s = sub.add_parser("commit")
    s.add_argument("--repo", required=True)
    s.add_argument("--stage", required=True, choices=["red", "green"])
    s.add_argument("--issue", required=True)
    s.add_argument("--spec", help="spec file; its builderTestPaths may change in green (GUL-2204)")
    s.set_defaults(fn=cmd_commit)

    s = sub.add_parser("push")
    s.add_argument("--repo", required=True)
    s.add_argument("--issue", required=True)
    s.set_defaults(fn=cmd_push)

    s = sub.add_parser("open-pr")
    s.add_argument("--repo", required=True)
    s.add_argument("--issue", required=True)
    s.add_argument("--title", required=True)
    # GUL-1801: draft by default; the gate marks it ready when it passes.
    s.add_argument("--ready", action="store_true")
    s.set_defaults(fn=cmd_open_pr)
    return p


def main(argv: list) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except SetupError as e:
        name = getattr(args, "command", "?")
        emit(False, name, ["setup error: %s" % e])
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))